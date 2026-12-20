"""Driver accept, waybill, proof of delivery, chat, search and phone login."""

import hashlib
from math import ceil
import secrets
from uuid import uuid4
from urllib.parse import urlsplit
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.signing import Signer, BadSignature
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, Throttled, ValidationError

from .realtime import enqueue, notify_one, notify_many
from .input_validation import (
    MOBILE_ERROR, SMS_CODE_LENGTH, digits_ok, mobile_ok, normalize_digits, normalize_phone,
)
from .models import (
    DeliveryPhoto,
    DeliveryProof,
    DriverPass,
    DriverProfile,
    Notification,
    AdminPhoneLoginCode,
    AdminPhoneLoginLimit,
    PhoneLoginCode,
    PhoneLoginLimit,
    Shipment,
    ShipmentMessage,
    SmsOutbox,
    User,
    Vehicle,
    Waybill,
)
from .places import CITIES, CITY_PAIRS, DRIVER_CITIES, PROVINCE_CITIES, city_key, haversine, lookup, route_city_key
from .vehicle_matching import matching_shipments, vehicle_matches
from .services import (
    invalidate_offer,
    ACTIVE_TRIP,
    GPS_STATUSES,
    audit,
    driver_market_enabled,
    event,
)

ONE_ACTIVE = "شما هم‌اکنون یک بار فعال دارید. تا پایان یا لغو آن مأموریت نمی‌توانید بار دیگری را قبول کنید."
DOCS_REQUIRED = "برای قبول بار، ابتدا «پرونده و مدارک من» را تکمیل کنید و منتظر تأیید مدارک بمانید."


def _hash(code):
    return hashlib.sha256(f"{settings.SECRET_KEY}:{code}".encode()).hexdigest()


def _sign(code):
    return Signer().sign(code)


def reveal_code(signed):
    if not signed:
        return ""
    try:
        return Signer().unsign(signed)
    except BadSignature:
        return ""


def _codes_match(signed, provided):
    expected = reveal_code(signed)
    code = normalize_digits(str(provided or ""))
    return bool(expected) and digits_ok(code, SMS_CODE_LENGTH) and secrets.compare_digest(expected, code)


def queue_sms(phone, body):
    SmsOutbox.objects.create(phone=phone, body=body[:500])


def notify_matching_drivers(shipment):
    drivers = User.objects.filter(
        role="driver",
        is_active=True,
        verified=True,
        vehicle__capacity__gte=shipment.weight,
        vehicle__available=True,
    ).select_related("vehicle")
    if shipment.tractor_type:
        drivers = drivers.exclude(vehicle__tractor_type="")
    else:
        drivers = drivers.filter(vehicle__kind=shipment.vehicle_type)
    rows = []
    for driver in drivers:
        if not vehicle_matches(shipment, driver.vehicle) or not driver_market_enabled(driver):
            continue
        rows.append(
            Notification(
                user=driver,
                shipment=shipment,
                kind="offer",
                title=f"پیشنهاد مأموریت {shipment.code}",
                body=f"{shipment.origin} به {shipment.destination}",
            )
        )
    if rows:
        notify_many(rows)


def _active_exists(driver, except_id=None):
    qs = Shipment.objects.filter(driver=driver, status__in=ACTIVE_TRIP)
    if except_id:
        qs = qs.exclude(pk=except_id)
    return qs.exists()


def _lock_market(shipment_id):
    shipment = Shipment.objects.select_for_update().get(pk=shipment_id)
    return shipment


@transaction.atomic
def accept_shipment(user, shipment_id):
    if user.role != "driver":
        raise PermissionDenied()
    driver = User.objects.select_for_update().get(pk=user.pk)
    if not driver_market_enabled(driver):
        raise PermissionDenied(DOCS_REQUIRED, code="driver_documents_required")
    shipment = _lock_market(shipment_id)
    if shipment.status != "approved" or shipment.driver_id:
        raise ValidationError("این بار دیگر قابل قبول نیست.")
    if shipment.offer_expires_at and shipment.offer_expires_at <= timezone.now():
        raise ValidationError("مهلت قبول این پیشنهاد تمام شده است.")
    if DriverPass.objects.filter(shipment=shipment, driver=driver).exists():
        raise ValidationError("این پیشنهاد را رد کرده‌اید.")
    if _active_exists(driver):
        raise ValidationError(ONE_ACTIVE)
    vehicle = Vehicle.objects.filter(driver=driver).first()
    if not vehicle or not vehicle.available:
        raise ValidationError("ناوگان شما آماده دریافت بار نیست.")
    if not vehicle_matches(shipment, vehicle):
        raise ValidationError("نوع، ظرفیت یا ابعاد خودرو با این بار مطابقت ندارد.")
    shipment.driver = driver
    shipment.status = "assigned"
    shipment.save(update_fields=["driver", "status", "updated_at"])
    event(shipment, driver, "راننده مأموریت را قبول کرد.")
    audit(driver, "shipment.accept", shipment)
    invalidate_offer(shipment)
    return shipment


@transaction.atomic
def decline_shipment(user, shipment_id):
    if user.role != "driver":
        raise PermissionDenied()
    shipment = Shipment.objects.select_for_update().get(pk=shipment_id)
    if shipment.status != "approved" or shipment.driver_id:
        raise ValidationError("فقط پیشنهاد باز را می‌توان رد کرد.")
    DriverPass.objects.get_or_create(shipment=shipment, driver=user)
    audit(user, "shipment.decline", shipment)
    return shipment


def _driver_shipment(user, shipment_id):
    shipment = Shipment.objects.select_for_update().get(pk=shipment_id)
    if user.role != "driver" or shipment.driver_id != user.pk:
        raise PermissionDenied("این سفر به شما تخصیص ندارد.")
    return shipment


@transaction.atomic
def issue_waybill(user, shipment_id):
    if user.role != "operator":
        raise PermissionDenied()
    shipment = Shipment.objects.select_for_update().get(pk=shipment_id)
    if shipment.status not in ["arrived_pickup", "loading", "waybill"]:
        raise ValidationError("بارنامه بعد از رسیدن راننده به بارگیری صادر می‌شود.")
    if not shipment.driver_id:
        raise ValidationError("ابتدا راننده را تخصیص دهید.")
    latest = shipment.current_inspections.filter(stage="loading").first()
    if not latest or not latest.passed:
        raise ValidationError("ابتدا بازرسی بارگیری باید تأیید شود.")
    code = f"{secrets.randbelow(10000):04d}"
    waybill, _ = Waybill.objects.get_or_create(shipment=shipment)
    if waybill.verified_at:
        raise ValidationError("راننده کد بارنامه را تأیید کرده است.")
    waybill.code_signed = _sign(code)
    waybill.sms_sent_at = timezone.now()
    waybill.verified_at = None
    waybill.save()
    shipment.waybill_code = code
    shipment.waybill_sent_at = waybill.sms_sent_at
    shipment.waybill_verified_at = None
    update_fields = ["waybill_code", "waybill_sent_at", "waybill_verified_at", "updated_at"]
    if shipment.status != "waybill":
        shipment.status = "waybill"
        update_fields.append("status")
    shipment.save(update_fields=update_fields)
    event(shipment, user, "کد بارنامه برای راننده ارسال شد.")
    if shipment.driver_id:
        queue_sms(shipment.driver.phone, f"کد بارنامه {shipment.code}: {code}")
        notify_one(
            user=shipment.driver,
            shipment=shipment,
            kind="info",
            title="کد بارنامه پیامک شد",
            body="کد چهار رقمی را در صفحه سفر وارد کنید.",
        )
    audit(user, "waybill.issue", shipment)
    return code


@transaction.atomic
def verify_waybill(user, shipment_id, code):
    shipment = _driver_shipment(user, shipment_id)
    waybill = Waybill.objects.filter(shipment=shipment).first()
    if not waybill or not waybill.sms_sent_at:
        raise ValidationError("هنوز کد بارنامه صادر نشده است.")
    if not _codes_match(waybill.code_signed, code):
        raise ValidationError("کد بارنامه نادرست است.")
    if waybill.verified_at:
        return shipment
    waybill.verified_at = timezone.now()
    waybill.save(update_fields=["verified_at"])
    shipment.waybill_verified_at = waybill.verified_at
    shipment.save(update_fields=["waybill_verified_at", "updated_at"])
    event(shipment, user, "راننده کد بارنامه را تأیید کرد.")
    return shipment


@transaction.atomic
def save_waybill_photo(user, shipment_id, uploaded):
    if user.role != "operator":
        raise PermissionDenied()
    from .operations import validate_upload

    shipment = Shipment.objects.select_for_update().get(pk=shipment_id)
    waybill = Waybill.objects.filter(shipment=shipment).first()
    if not waybill or not waybill.verified_at:
        raise ValidationError("ابتدا راننده باید کد بارنامه را تأیید کند.")
    uploaded = validate_upload(uploaded)
    waybill.photo = uploaded
    waybill.photo_name = uploaded.name[:180]
    waybill.save()
    if waybill.photo:
        waybill.photo.open("rb")
        shipment.waybill_photo.save(waybill.photo_name, waybill.photo.file, save=False)
        waybill.photo.close()
        shipment.save(update_fields=["waybill_photo", "updated_at"])
    event(shipment, user, "عکس بارنامه بارگذاری شد.")
    if shipment.driver_id:
        notify_one(
            user=shipment.driver,
            shipment=shipment,
            title="عکس بارنامه آماده است",
            body="پس از دیدن عکس می‌توانید حرکت را شروع کنید.",
        )
    return waybill


@transaction.atomic
def request_delivery_code(user, shipment_id):
    shipment = _driver_shipment(user, shipment_id)
    if shipment.status != "near_destination":
        raise ValidationError("کد تحویل پس از رسیدن به مقصد صادر می‌شود.")
    code = f"{secrets.randbelow(10000):04d}"
    proof, _ = DeliveryProof.objects.get_or_create(shipment=shipment)
    proof.code_signed = _sign(code)
    proof.otp_sent_at = timezone.now()
    proof.verified = False
    proof.save()
    shipment.delivery_otp = code
    shipment.delivery_otp_verified_at = None
    shipment.save(update_fields=["delivery_otp", "delivery_otp_verified_at", "updated_at"])
    queue_sms(shipment.recipient_phone, f"کد تحویل بار {shipment.code}: {code}")
    notify_one(
        user=shipment.owner,
        shipment=shipment,
        title="کد تحویل برای گیرنده ارسال شد",
        body="گیرنده کد را به راننده اعلام می‌کند.",
    )
    audit(user, "delivery.otp", shipment)
    return shipment


@transaction.atomic
def add_delivery_photo(user, shipment_id, uploaded, photo_id=None):
    shipment = _driver_shipment(user, shipment_id)
    if shipment.status != "near_destination":
        raise ValidationError("عکس تحویل فقط نزدیک مقصد ثبت می‌شود.")
    from .operations import validate_upload

    uploaded = validate_upload(uploaded)
    if photo_id is not None:
        photo = get_object_or_404(shipment.delivery_photos, pk=photo_id, uploaded_by=user)
        previous = photo.file
        photo.file = uploaded
        photo.created_at = timezone.now()
        photo.save(update_fields=["file", "created_at"])
        transaction.on_commit(lambda: previous.delete(save=False))
        return photo
    if shipment.delivery_photos.count() >= 5:
        raise ValidationError("حداکثر ۵ عکس تحویل ثبت می‌شود.")
    return DeliveryPhoto.objects.create(
        shipment=shipment, uploaded_by=user, file=uploaded
    )


@transaction.atomic
def complete_delivery(user, shipment_id, code="", reason=""):
    shipment = _driver_shipment(user, shipment_id)
    if shipment.status != "near_destination":
        raise ValidationError("تحویل فقط پس از رسیدن به مقصد ثبت می‌شود.")
    if shipment.delivery_photos.count() < 3:
        raise ValidationError("حداقل ۳ عکس از پلمب و بار الزامی است.")
    proof = DeliveryProof.objects.filter(shipment=shipment).first()
    reason = (reason or "").strip()
    if code:
        if not proof or not proof.otp_sent_at or not _codes_match(proof.code_signed, code):
            raise ValidationError("کد تحویل نادرست است.")
        proof.verified = True
        proof.save(update_fields=["verified"])
        shipment.delivery_otp_verified_at = timezone.now()
        note = "کد تحویل تأیید شد و تخلیه ثبت شد."
    else:
        if len(reason) < 5:
            raise ValidationError("ذکر دلیل تحویل بدون کد الزامی است.")
        if proof is None:
            proof = DeliveryProof.objects.create(shipment=shipment)
        proof.exception_reason = reason[:500]
        proof.save(update_fields=["exception_reason"])
        note = "تحویل بدون کد، با دلیل: " + reason[:180]
        if shipment.inspector_id:
            notify_one(
                user_id=shipment.inspector_id,
                shipment=shipment,
                title="تحویل بدون کد ثبت شد",
                body=reason[:180],
            )
        notify_one(
            user=shipment.owner,
            shipment=shipment,
            title="تحویل بدون کد ثبت شد",
            body=reason[:180],
        )
    shipment.status = "delivered"
    shipment.save(update_fields=["status", "delivery_otp_verified_at", "updated_at"])
    event(shipment, user, note)
    return shipment


def _chat_allowed(user, shipment):
    if user.role == "operator":
        return True
    return user.role == "driver" and shipment.driver_id == user.pk


def list_messages(user, shipment):
    if not _chat_allowed(user, shipment):
        raise PermissionDenied()
    return conversation_messages(shipment, "driver_operator")



def conversation_messages(shipment, channel):
    messages = shipment.messages.filter(channel=channel).select_related("author")
    if channel == "driver_operator":
        if shipment.driver_chat_started_after_id is not None:
            return messages.filter(pk__gt=shipment.driver_chat_started_after_id)
        if shipment.driver_chat_started_at:
            return messages.filter(created_at__gt=shipment.driver_chat_started_at)
    return messages


@transaction.atomic
def post_message(user, shipment_id, body):
    shipment = Shipment.objects.select_for_update().get(pk=shipment_id)
    if not _chat_allowed(user, shipment) or not shipment.driver_id:
        raise PermissionDenied()
    body = (body or "").strip()
    if not body or len(body) > 1000:
        raise ValidationError("متن پیام باید بین ۱ تا ۱۰۰۰ نویسه باشد.")
    message = ShipmentMessage.objects.create(
        shipment=shipment, author=user, body=body, channel="driver_operator"
    )
    target_id = shipment.driver_id if user.role == "operator" else None
    if user.role == "driver":
        operators = User.objects.filter(role="operator", is_active=True)[:5]
        notify_many(
            [
                Notification(
                    user=operator,
                    shipment=shipment,
                    title=f"پیام راننده در {shipment.code}",
                    body=body[:180],
                )
                for operator in operators
            ]
        )
    elif target_id:
        notify_one(
            user_id=target_id,
            shipment=shipment,
            title=f"پیام اپراتور در {shipment.code}",
            body=body[:180],
        )
    enqueue("shipment.messages.changed", resource_id=shipment.pk, channel="driver_operator")
    return message


def shipment_origin(shipment, *, city_only=False):
    if not city_only and shipment.origin_lat is not None and shipment.origin_lng is not None:
        return float(shipment.origin_lat), float(shipment.origin_lng)
    city = lookup(shipment.origin, shipment.origin_province, shipment.origin_city_id)
    if not city or city["lat"] is None or city["lng"] is None:
        return None
    return city["lat"], city["lng"]


def route_estimate(shipment, *, city_centers=False):
    from .road_routing import road_route

    def center(name, province, city_id):
        city = lookup(name, province, city_id)
        if city and city["lat"] is not None and city["lng"] is not None:
            return city["lat"], city["lng"]

    origin = (
        center(shipment.origin, shipment.origin_province, shipment.origin_city_id)
        if city_centers else shipment_origin(shipment)
    )
    if not city_centers and shipment.destination_lat is not None and shipment.destination_lng is not None:
        dest = (float(shipment.destination_lat), float(shipment.destination_lng))
    else:
        dest = center(shipment.destination, shipment.destination_province, shipment.destination_city_id)
    if not origin or not dest:
        return None, None
    return road_route(origin, dest)


def available_market_shipments(user):
    return (
        Shipment.objects.filter(
            matching_shipments(getattr(user, "vehicle", None)),
            status="approved",
            driver__isnull=True,
        )
        .exclude(passes__driver=user)
        .exclude(offer_expires_at__lte=timezone.now())
    )


def search_market(user, origin="", destination="", *, origin_province="", destination_province=""):
    if user.role != "driver":
        raise PermissionDenied("بازار بار برای رانندگان است.")
    qs = available_market_shipments(user)
    city_filters = []
    for field, query, selected_province in (
        ("origin", origin, origin_province), ("destination", destination, destination_province)
    ):
        query = query.strip()
        if not query:
            continue
        if selected_province:
            name = city_key(query)
            province_key = city_key(selected_province)
            if (name, province_key) not in CITY_PAIRS:
                return []
            unambiguous = sum(city_name == name for city_name, _ in CITY_PAIRS) == 1
            province_field = f"{field}_province"
            qs = qs.filter(**{f"{province_field}__in": [selected_province, ""] if unambiguous else [selected_province]})
            city_filters.append((field, name, province_key))
            continue
        province = query.removeprefix("استان ").strip()
        cities = PROVINCE_CITIES.get(province)
        city = lookup(query)
        if cities and (query != province or not city or city["name"] != query):
            names = {province}
            for entry in cities:
                name = entry["name"]
                names.update((name, name.replace("\u200c", ""), name.replace("\u200c", " ")))
            qs = qs.filter(
                Q(**{f"{field}_province": province})
                | Q(**{f"{field}_province": "", f"{field}__in": names})
                | Q(**{f"{field}_province": "", f"{field}__icontains": "استان " + province})
            )
        else:
            qs = qs.filter(**{f"{field}__icontains": query})
    qs = qs.order_by("-created_at")
    if not city_filters:
        return qs[:30]
    matches = []
    for shipment in qs.iterator():
        if all(
            route_city_key(getattr(shipment, field), province_key) == name
            for field, name, province_key in city_filters
        ):
            matches.append(shipment)
            if len(matches) == 30:
                break
    return matches


def nearby_market(user, lat, lng, dest_province="", band=50):
    if user.role != "driver":
        raise PermissionDenied("بازار بار برای رانندگان است.")
    try:
        lat = float(lat)
        lng = float(lng)
        band = int(band)
    except (TypeError, ValueError):
        raise ValidationError("مختصات و شعاع معتبر نیست.")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValidationError("مختصات معتبر نیست.")
    if band not in (50, 100, 200, 500):
        band = 50
    province = lookup(dest_province) if dest_province not in PROVINCE_CITIES else None
    province_name = province["province"] if province else dest_province
    rows = []
    city_only = not driver_market_enabled(user)
    for shipment in available_market_shipments(user)[:200]:
        origin = shipment_origin(shipment, city_only=city_only)
        if not origin:
            continue
        distance = haversine(lat, lng, origin[0], origin[1])
        if distance > band:
            continue
        if dest_province:
            dest_city = lookup(shipment.destination, shipment.destination_province, shipment.destination_city_id)
            actual_province = shipment.destination_province or (dest_city or {}).get("province", "")
            if province_name != actual_province and (
                shipment.destination_province or province_name not in shipment.destination
            ):
                continue
        rows.append((distance, shipment))
    rows.sort(key=lambda item: item[0])
    return [{"distance_km": round(distance, 1), "shipment": shipment} for distance, shipment in rows]


PUBLIC_PHONE_ROLES = (User.Role.OWNER, User.Role.DRIVER)
STAFF_PHONE_ROLES = (User.Role.INSPECTOR, User.Role.OPERATOR)
PHONE_CODE_LIFETIME = 120
PHONE_LOCK_MINUTES = (15, 30, 60, 120)
LOCAL_PHONE_CODE = "1234"


class PhoneCodeExpired(APIException):
    status_code = 400
    default_detail = "کد منقضی یا نامعتبر است."
    default_code = "otp_expired"


def loopback_development():
    return settings.DEBUG and urlsplit(settings.SITE_PUBLIC_URL).hostname in {
        "127.0.0.1", "localhost", "::1",
    }


def local_login_codes_enabled():
    return loopback_development() and settings.LOCAL_LOGIN_CODES


def phone_login_limit(phone, now, *, admin):
    limits = AdminPhoneLoginLimit if admin else PhoneLoginLimit
    limit, _ = limits.objects.select_for_update().get_or_create(phone=phone)
    if limit.locked_until and limit.locked_until > now:
        raise Throttled(
            wait=(limit.locked_until - now).total_seconds(),
            detail="ورود با این شماره موقتاً محدود شده است.",
            code="otp_locked",
        )
    return limit


def normalize_login_phone(phone):
    phone = normalize_phone(phone)
    if not mobile_ok(phone):
        raise ValidationError(MOBILE_ERROR)
    return phone


def expire_phone_codes(phones):
    now = timezone.now()
    for records in (PhoneLoginCode, AdminPhoneLoginCode):
        records.objects.filter(phone__in=phones, expires_at__gt=now).update(expires_at=now)


def check_public_phone_role(user, role):
    if (
        user
        and user.is_active
        and user.role in PUBLIC_PHONE_ROLES
        and role in PUBLIC_PHONE_ROLES
        and role != user.role
    ):
        panel = user.get_role_display()
        raise PermissionDenied(
            f"این شماره در پنل {panel} ثبت شده است. برای ورود، پنل {panel} را انتخاب کنید.",
            code="phone_panel_mismatch",
        )


def request_phone_code(phone, role=None, *, admin=False, recipients=None, web_otp_template=None):
    phone = normalize_login_phone(phone)
    user = User.objects.filter(phone=phone).only("role", "is_active").first()
    role = role or (user.role if user else None)
    check_public_phone_role(user, role)
    local = local_login_codes_enabled()
    if local and role in STAFF_PHONE_ROLES and (
        not user or not user.is_active or role != user.role
    ):
        raise PermissionDenied(
            f"این شماره برای پنل {User.Role(role).label} حساب فعال ندارد. شمارهٔ یک حساب ثبت‌شدهٔ همین پنل را وارد کنید.",
            code="local_staff_account_required",
        )
    if user:
        if not user.is_active or role != user.role:
            return None
    elif role not in PUBLIC_PHONE_ROLES:
        return None

    demo = settings.DEMO_ENABLED and loopback_development()
    code = LOCAL_PHONE_CODE if local else f"{secrets.randbelow(10000):04d}"
    records = AdminPhoneLoginCode if admin else PhoneLoginCode
    with transaction.atomic():
        now = timezone.now()
        phone_login_limit(phone, now, admin=admin)
        codes = records.objects.filter(phone=phone).order_by("-created_at", "-pk")
        latest = codes.first()
        if latest and latest.expires_at > now:
            return LOCAL_PHONE_CODE if local else None, ceil((latest.expires_at - now).total_seconds())
        recent = list(codes.filter(created_at__gte=now - timedelta(minutes=10))[:5])
        if len(recent) == 5:
            raise Throttled(wait=(recent[-1].created_at + timedelta(minutes=10) - now).total_seconds())
        record = records.objects.create(
            phone=phone,
            code_hash=phone_code_hash(role, code, admin=admin),
            expires_at=now + timedelta(seconds=PHONE_CODE_LIFETIME),
        )

    if not local and not demo:
        from .sms import send_pattern_sms

        sms_options = {"template_id": web_otp_template} if web_otp_template else {}
        outcomes = [send_pattern_sms(recipient, code, **sms_options) for recipient in (recipients or (phone,))]
        if not all(outcome.get("sent") for outcome in outcomes):
            records.objects.filter(pk=record.pk).update(expires_at=timezone.now())
            raise ValidationError("ارسال پیامک انجام نشد. کمی بعد دوباره تلاش کنید.")
    if admin:
        records.objects.filter(pk=record.pk).update(delivered=True)
    return (code if local or demo else None), max(0, ceil((record.expires_at - timezone.now()).total_seconds()))


def phone_code_hash(role, code, *, admin):
    value = f"{role}:{code}"
    return _hash(f"django-admin:{value}" if admin else value)


def verify_phone_code(phone, code, role=None, *, allow_create=False, admin=False):
    phone = normalize_login_phone(phone)
    code = normalize_digits(str(code or ""))
    lock_minutes = None
    records = AdminPhoneLoginCode if admin else PhoneLoginCode
    with transaction.atomic():
        now = timezone.now()
        limit = phone_login_limit(phone, now, admin=admin)
        user = User.objects.filter(phone=phone).first()
        role = role or (user.role if user else None)
        check_public_phone_role(user, role)
        record = (
            records.objects.select_for_update()
            .filter(phone=phone)
            .order_by("-created_at", "-pk")
            .first()
        )
        if not record or record.expires_at <= now or record.attempts >= 5 or (admin and not record.delivered):
            raise PhoneCodeExpired()
        if digits_ok(code, SMS_CODE_LENGTH) and secrets.compare_digest(
            record.code_hash, phone_code_hash(role, code, admin=admin),
        ):
            if user is None and allow_create and role in PUBLIC_PHONE_ROLES:
                user, created = User.objects.get_or_create(
                    phone=phone,
                    defaults={
                        "username": "u" + uuid4().hex,
                        "role": role,
                        "password": make_password(None),
                    },
                )
                if created and role == User.Role.DRIVER:
                    DriverProfile.objects.create(user=user)
            if user is None or not user.is_active or role != user.role:
                raise PermissionDenied("این حساب به پنل انتخاب‌شده دسترسی ندارد.")
            # Keep the latest record to prevent replay and preserve the request limit.
            record.expires_at = now
            record.save(update_fields=["expires_at"])
            limit.failed_attempts = 0
            limit.lock_level = 0
            limit.locked_until = None
            limit.save(update_fields=["failed_attempts", "lock_level", "locked_until"])
            return user

        record.attempts += 1
        limit.failed_attempts += 1
        if limit.failed_attempts >= 5:
            lock_minutes = PHONE_LOCK_MINUTES[limit.lock_level]
            limit.lock_level = min(limit.lock_level + 1, len(PHONE_LOCK_MINUTES) - 1)
            limit.failed_attempts = 0
            limit.locked_until = now + timedelta(minutes=lock_minutes)
            record.expires_at = now
        record.save(update_fields=["attempts", "expires_at"])
        limit.save(update_fields=["failed_attempts", "lock_level", "locked_until"])
    if lock_minutes is not None:
        raise Throttled(wait=lock_minutes * 60, detail="ورود با این شماره موقتاً محدود شده است.", code="otp_locked")
    raise ValidationError("کد واردشده اشتباه است.")


def driver_summary(user):
    if user.role != "driver":
        return None
    trips = Shipment.objects.filter(driver=user)
    scores = [
        trip.rating.driver_score
        for trip in trips.filter(rating__isnull=False).select_related("rating")
    ]
    rejected = []
    profile = getattr(user, "driver_profile", None)
    if profile:
        for doc in user.credentials.filter(status="rejected"):
            rejected.append(
                {"label": doc.get_kind_display(), "note": doc.note, "kind": doc.kind}
            )
    return {
        "offered": available_market_shipments(user).count(),
        "active": trips.filter(status__in=ACTIVE_TRIP).exclude(status="delivered").count(),
        "completed": trips.filter(status__in=["delivered", "completed"]).count(),
        "history": trips.filter(status__in=["delivered", "completed", "cancelled"]).count(),
        "rating": round(sum(scores) / len(scores), 1) if scores else None,
        "mission_count": trips.exclude(status="cancelled").count(),
        "joined": user.date_joined,
        "rejected_documents": rejected,
        "support_phone": getattr(settings, "SUPPORT_PHONE", "09915051383"),
    }


def places_payload(query="", *, driver_catalog=False):
    query = (query or "").strip()
    cities = DRIVER_CITIES if driver_catalog else CITIES
    if query:
        cities = [
            city
            for city in cities
            if city_key(query) in city_key(city["name"]) or city_key(query) in city_key(city["province"])
        ]
    return {"provinces": sorted(PROVINCE_CITIES), "cities": cities}
