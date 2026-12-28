from collections.abc import Mapping

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field
from drf_spectacular.types import OpenApiTypes
from .models import *
from .input_validation import (
    LICENSE_NUMBER_ERROR,
    NATIONAL_ID_ERROR,
    PERSONAL_NAME_ERROR,
    POSTAL_CODE_ERROR,
    digits_ok,
    national_id_ok,
    normalize_digits,
    personal_name_ok,
    postal_code_ok,
)
from .services import dossier_locked, driver_market_enabled, owner_block_message, versioned_file_url
from .places import TEHRAN_ZONES, haversine, lookup
from .vehicle_matching import (
    CAPACITY_PRECISION_ERROR, CAPACITY_STEP, DISCONTINUED_TRAILERS, TRACTOR_ALIASES, TRACTOR_KINDS, TRAILER_ALIASES,
    TRAILER_LABELS, TRAILER_VARIANTS, resolve,
)


class LocalizedInputSerializer(serializers.ModelSerializer):
    digit_fields = ()
    personal_name_fields = ()

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            data = data.copy()
            for name in self.digit_fields:
                if isinstance(data.get(name), str):
                    data[name] = normalize_digits(data[name])
        values = super().to_internal_value(data)
        invalid_names = {
            field: [PERSONAL_NAME_ERROR]
            for field in self.personal_name_fields
            if values.get(field)
            and values[field] != getattr(self.instance, field, None)
            and not personal_name_ok(values[field])
        }
        if invalid_names:
            raise serializers.ValidationError(invalid_names)
        return values


class UserSerializer(LocalizedInputSerializer):
    digit_fields = ("phone", "national_id", "postal_code")
    personal_name_fields = ("first_name", "last_name")
    name = serializers.CharField(source="get_full_name", read_only=True)
    vehicle = serializers.SerializerMethodField()
    driver_market_enabled = serializers.SerializerMethodField()
    avatar_url = serializers.SerializerMethodField()
    kyc_status = serializers.SerializerMethodField()
    owner_shipment_block = serializers.SerializerMethodField()
    driver_onboarding_status = serializers.SerializerMethodField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if getattr(self.instance, "role", None) in (User.Role.OWNER, User.Role.DRIVER):
            self.fields["phone"].read_only = True

    def get_owner_shipment_block(self, obj) -> str:
        return owner_block_message(obj)

    def get_kyc_status(self, obj) -> str:
        try:
            return obj.owner_identity.status
        except OwnerIdentity.DoesNotExist:
            return "missing"

    def get_driver_onboarding_status(self, obj) -> str:
        profile = getattr(obj, "driver_profile", None) if obj.role == "driver" else None
        return profile.status if profile else ""

    def get_driver_market_enabled(self, obj) -> bool:
        return driver_market_enabled(obj)

    def get_avatar_url(self, obj) -> str:
        if obj.avatar:
            return "/api/auth/avatar/"
        profile = getattr(obj, "driver_profile", None)
        if profile and profile.avatar:
            return profile.avatar.url
        return ""

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_vehicle(self, obj):
        if obj.role != "driver" or not hasattr(obj, "vehicle"):
            return None
        vehicle = obj.vehicle
        return {
            "kind": vehicle.kind,
            "plate": vehicle.plate,
            "capacity": str(vehicle.capacity),
            "available": vehicle.available,
            "license_number": vehicle.license_number,
            "tractor_type": vehicle.tractor_type,
            "trailer_type": vehicle.trailer_type,
            "smart_card_number": vehicle.smart_card_number,
            "specs": vehicle.specs or {},
        }

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "name",
            "first_name",
            "last_name",
            "phone",
            "email",
            "company",
            "national_id",
            "postal_code",
            "role",
            "verified",
            "driver_market_enabled",
            "avatar_url",
            "capabilities",
            "vehicle",
            "kyc_status",
            "owner_shipment_block",
            "driver_onboarding_status",
        ]
        read_only_fields = ["id", "username", "role", "verified", "capabilities"]

    def validate_national_id(self, value):
        if value == getattr(self.instance, "national_id", None):
            return value
        if value and not national_id_ok(value):
            raise serializers.ValidationError(NATIONAL_ID_ERROR)
        if (
            value
            and User.objects.exclude(pk=getattr(self.instance, "pk", None))
            .filter(national_id=value)
            .exists()
        ):
            raise serializers.ValidationError("این کد ملی قبلاً ثبت شده است.")
        return value

    def validate_postal_code(self, value):
        if value and value != getattr(self.instance, "postal_code", None) and not postal_code_ok(value):
            raise serializers.ValidationError(POSTAL_CODE_ERROR)
        return value


class VehicleSerializer(LocalizedInputSerializer):
    digit_fields = ("license_number", "smart_card_number", "plate")

    def validate_trailer_change(self, data):
        request = self.context.get("request")
        if not request or request.user.role != "driver":
            return data
        old_tractor = getattr(self.instance, "tractor_type", "")
        old_trailer = getattr(self.instance, "trailer_type", "")
        tractor = resolve(data.get("tractor_type", old_tractor), TRACTOR_ALIASES)
        trailer = resolve(data.get("trailer_type", old_trailer), TRAILER_ALIASES)
        changed = (tractor, trailer) != (
            resolve(old_tractor, TRACTOR_ALIASES), resolve(old_trailer, TRAILER_ALIASES)
        )
        if changed and trailer in DISCONTINUED_TRAILERS:
            raise serializers.ValidationError({"trailer_type": "این نوع گاری دیگر قابل انتخاب نیست."})
        if changed and trailer not in TRAILER_VARIANTS.get(tractor, ()):
            raise serializers.ValidationError({"trailer_type": "این نوع گاری با کشندهٔ انتخاب‌شده سازگار نیست."})
        return data

    def validate_capacity(self, value):
        if value != getattr(self.instance, "capacity", None) and value != value.quantize(CAPACITY_STEP):
            raise serializers.ValidationError(CAPACITY_PRECISION_ERROR)
        return value

    def validate_license_number(self, value):
        tractor = getattr(self.instance, "tractor_type", "")
        trailer = getattr(self.instance, "trailer_type", "")
        # Fully classified legacy vehicles can keep their existing document reference.
        keeps_legacy_reference = (
            tractor and trailer and value == getattr(self.instance, "license_number", None)
        )
        if (
            (self.initial_data.get("tractor_type") or tractor)
            and not keeps_legacy_reference
            and not digits_ok(value, 10)
        ):
            raise serializers.ValidationError(LICENSE_NUMBER_ERROR)
        return value

    def validate(self, data):
        if not self.partial:
            labels = {
                "tractor_type": "نوع کشنده را انتخاب کنید.",
                "trailer_type": "نوع گاری را انتخاب کنید.",
            }
            missing = {
                field: message
                for field, message in labels.items()
                if not data.get(field, getattr(self.instance, field, "")).strip()
            }
            if missing:
                raise serializers.ValidationError(missing)
        return self.validate_trailer_change(data)

    class Meta:
        model = Vehicle
        exclude = ["driver"]
        read_only_fields = ["id"]


class EventSerializer(serializers.ModelSerializer):
    actor_name = serializers.CharField(source="actor.get_full_name", read_only=True)

    class Meta:
        model = ShipmentEvent
        fields = ["id", "status", "note", "created_at", "actor_name"]


class OfferSerializer(serializers.ModelSerializer):
    driver_name = serializers.CharField(source="driver.get_full_name", read_only=True)

    class Meta:
        model = Offer
        fields = ["id", "driver", "driver_name", "amount", "note", "created_at"]
        read_only_fields = ["id", "driver", "created_at"]


def delivery_photo_data(photo):
    return {
        "id": photo.pk,
        "name": photo.file.name.rsplit("/", 1)[-1],
        "url": versioned_file_url(f"/api/delivery-photos/{photo.pk}/", photo.file),
    }


class InspectionSerializer(serializers.ModelSerializer):
    inspector_name = serializers.CharField(
        source="inspector.get_full_name", read_only=True
    )
    photos = serializers.SerializerMethodField()
    review_status = serializers.SerializerMethodField()

    def get_review_status(self, obj) -> str:
        from .inspector_flow import inspection_display_status

        return inspection_display_status(obj)

    def get_photos(self, obj):
        return [
            {
                "id": photo.id,
                "kind": photo.kind,
                "url": f"/api/inspection-photos/{photo.id}/download/",
                "preview_url": versioned_file_url(f"/api/inspection-photos/{photo.id}/download/", photo.file) + "&preview=1",
            }
            for photo in obj.photos.all()
        ]

    class Meta:
        model = Inspection
        fields = [
            "id",
            "stage",
            "packaging_ok",
            "weight_ok",
            "vehicle_ok",
            "seal_number",
            "notes",
            "passed",
            "decision",
            "decision_note",
            "review_status",
            "checklist",
            "weight_empty",
            "weight_full",
            "weight_net",
            "recorded_cargo_value",
            "actual_cargo_type",
            "actual_vehicle",
            "discrepancies",
            "created_at",
            "inspector_name",
            "photos",
        ]
        read_only_fields = [
            "id",
            "passed",
            "decision",
            "decision_note",
            "created_at",
            "photos",
        ]


class DocumentSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()
    is_image = serializers.BooleanField(read_only=True)

    def get_url(self, obj) -> str:
        return versioned_file_url(f"/api/documents/{obj.id}/download/", obj.file)

    class Meta:
        model = Document
        fields = ["id", "name", "url", "created_at", "uploaded_by", "is_image"]


class LocationSerializer(serializers.ModelSerializer):
    def validate_observed_at(self, value):
        from datetime import timedelta

        now = timezone.now()
        if value > now + timedelta(minutes=2) or value < now - timedelta(days=7):
            raise serializers.ValidationError("زمان اندازه‌گیری موقعیت معتبر نیست.")
        return value

    class Meta:
        model = LocationPing
        fields = [
            "id",
            "latitude",
            "longitude",
            "accuracy",
            "speed",
            "heading",
            "observed_at",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]


class ShipmentSerializer(LocalizedInputSerializer):
    digit_fields = ("recipient_phone", "recipient_national_id", "recipient_postal_code")
    personal_name_fields = ("recipient_name",)
    market_preview_fields = (
        "id", "code", "title", "status", "origin", "destination", "vehicle_type",
        "origin_province", "destination_province",
        "tractor_type", "trailer_type", "trailer_variants",
        "cargo_type", "packaging", "weight", "package_count", "length_m", "width_m",
        "height_m", "price", "pickup_date", "pickup_window", "urgency", "sensitive",
        "requires_inspector", "offer_expires_at", "created_at",
    )

    owner_name = serializers.CharField(source="owner.get_full_name", read_only=True)
    driver_name = serializers.CharField(
        source="driver.get_full_name", read_only=True, default=""
    )
    inspector_name = serializers.CharField(
        source="inspector.get_full_name", read_only=True, default=""
    )
    events = EventSerializer(many=True, read_only=True)
    offers = serializers.SerializerMethodField()
    inspections = serializers.SerializerMethodField()
    documents = DocumentSerializer(many=True, read_only=True)
    locations = serializers.SerializerMethodField()
    recipient_is_self = serializers.BooleanField(required=False, allow_null=True)
    trailer_variants = serializers.ListField(
        child=serializers.ChoiceField(choices=list(TRAILER_LABELS)),
        required=False,
    )

    @extend_schema_field(InspectionSerializer(many=True))
    def get_inspections(self, obj):
        # Preserve the prefetched collection on list responses.
        reports = [report for report in obj.inspections.all() if obj.includes_inspection(report)]
        return InspectionSerializer(reports, many=True, context=self.context).data

    @extend_schema_field(LocationSerializer(many=True))
    def get_locations(self, obj):
        return LocationSerializer(obj.locations.all()[:50], many=True).data

    @extend_schema_field(OfferSerializer(many=True))
    def get_offers(self, obj):
        offers = obj.offers.all()
        if self.context["request"].user.role == "driver":
            offers = offers.filter(driver=self.context["request"].user)
        return OfferSerializer(offers, many=True).data

    def to_representation(self, obj):
        from django.core.exceptions import ObjectDoesNotExist
        from .driver_flow import reveal_code, route_estimate

        def one_to_one(name):
            try:
                return getattr(obj, name)
            except ObjectDoesNotExist:
                return None

        data = super().to_representation(obj)
        user = self.context["request"].user
        if user.role == "driver" and obj.driver_id != user.id and not driver_market_enabled(user):
            return {
                **{field: data[field] for field in self.market_preview_fields},
                "destination_locked": True,
            }
        waybill = one_to_one("waybill")
        proof = one_to_one("delivery_proof")
        data["waybill"] = (
            {
                "sms_sent": bool(waybill and waybill.sms_sent_at),
                "code_verified": bool(waybill and waybill.verified_at),
                "photo_url": f"/api/waybills/{obj.pk}/photo/" if waybill and waybill.photo else "",
                "code": reveal_code(waybill.code_signed) if user.role == "operator" and waybill else "",
            }
            if waybill
            else None
        )
        data["pod"] = {
            "photo_count": obj.delivery_photos.count(),
            "otp_sent": bool(proof and proof.otp_sent_at),
            "verified": bool(proof and proof.verified),
            "exception_reason": (proof.exception_reason if proof else ""),
        }
        if user.role == "driver" and user.id == obj.driver_id and getattr(self.context.get("view"), "action", None) == "retrieve":
            data["pod"]["photos"] = [delivery_photo_data(photo) for photo in obj.delivery_photos.order_by("pk")]
        data["destination_locked"] = False
        if user.role == "driver" and obj.driver_id != user.id:
            for key in [
                "origin_address",
                "destination_address",
                "recipient_name",
                "recipient_is_self",
                "recipient_phone",
                "owner_name",
                "events",
                "documents",
                "inspections",
                "locations",
                "notes",
                "recipient_national_id",
                "recipient_postal_code",
                "origin_lat",
                "origin_lng",
                "destination_lat",
                "destination_lng",
            ]:
                data.pop(key, None)
            data["destination_locked"] = True
            if data.get("waybill"):
                data["waybill"].pop("code", None)
        elif user.role == "driver" and not (
            (waybill and waybill.photo) or obj.waybill_photo
        ):
            for key in ("destination_address", "destination_lat", "destination_lng"):
                data.pop(key, None)
            data["destination_locked"] = True
        if user.role == "driver":
            if getattr(self.context.get("view"), "action", None) == "retrieve":
                km, minutes = route_estimate(obj, city_centers=data["destination_locked"])
                data["route_km"] = km
                data["eta_minutes"] = minutes
                data["eta_hours"] = round(minutes / 60, 2) if minutes is not None else None
            data.pop("recipient_national_id", None)
            data.pop("waybill_code", None)
            data.pop("delivery_otp", None)
        data["waybill_sent"] = bool(obj.waybill_sent_at or (waybill and waybill.sms_sent_at))
        data["waybill_verified"] = bool(
            obj.waybill_verified_at or (waybill and waybill.verified_at)
        )
        if user.role != "operator" and data.get("waybill"):
            data["waybill"].pop("code", None)
        try:
            rating = obj.rating
        except ShipmentRating.DoesNotExist:
            rating = None
        data["rating"] = (
            {
                "driver_score": rating.driver_score,
                "inspector_score": rating.inspector_score,
                "comment": rating.comment,
                "created_at": rating.created_at,
            }
            if rating
            else None
        )
        return data

    def to_internal_value(self, data):
        if isinstance(data, dict):
            data = data.copy()
            for key in (
                "package_count",
                "length_m",
                "width_m",
                "height_m",
                "origin_lat",
                "origin_lng",
                "destination_lat",
                "destination_lng",
                "operator_price",
            ):
                if data.get(key) == "":
                    data[key] = None
        return super().to_internal_value(data)

    def _handling(self, value, label):
        if value not in {"", "forklift", "crane", "manual", "ramp", "other"}:
            raise serializers.ValidationError(label + " معتبر نیست.")
        return value

    def validate_loading_method(self, value):
        return self._handling(value, "روش بارگیری")

    def validate_unloading_method(self, value):
        return self._handling(value, "روش تخلیه")

    def validate_pickup_window(self, value):
        allowed = {"08-12", "12-16", "16-20", "20-24"}
        parts = [part for part in value.split(",") if part]
        if any(part not in allowed for part in parts):
            raise serializers.ValidationError("بازه بارگیری معتبر نیست.")
        return ",".join(dict.fromkeys(parts))

    def validate_cargo_note(self, value):
        return value.strip()

    def validate_pickup_date(self, value):
        if value < timezone.localdate():
            raise serializers.ValidationError("تاریخ بارگیری نمی‌تواند در گذشته باشد.")
        return value

    def validate(self, data):
        def value(field):
            return data.get(field, getattr(self.instance, field, None))

        schedule_changed = self.instance is None or any(
            key in data and data[key] != getattr(self.instance, key)
            for key in ("pickup_date", "pickup_window")
        )
        if schedule_changed:
            now = timezone.localtime()
            pickup_day = value("pickup_date")
            if pickup_day is not None and pickup_day < now.date():
                raise serializers.ValidationError({"pickup_date": "تاریخ بارگیری گذشته است."})
            if pickup_day == now.date() and any(
                int(part.split("-", 1)[1]) <= now.hour
                for part in (value("pickup_window") or "").split(",")
                if part in {"08-12", "12-16", "16-20", "20-24"}
            ):
                raise serializers.ValidationError({
                    "pickup_window": "یکی از بازه‌های بارگیری پایان یافته است."
                })

        tractor = value("tractor_type")
        if not tractor and (value("origin"), value("origin_province")) == (
            value("destination"), value("destination_province")
        ):
            raise serializers.ValidationError("مبدأ و مقصد باید متفاوت باشند.")

        for field in ("length_m", "width_m", "height_m"):
            if data.get(field) is not None and data[field] > 20:
                raise serializers.ValidationError({field: "ابعاد بار باید حداکثر ۲۰ متر باشد."})

        self_recipient = data.pop("recipient_is_self", None)
        if not self_recipient and (self.instance is None or not self.partial):
            missing = {
                field: "این فیلد الزامی است."
                for field in ("recipient_name", "recipient_phone")
                if not data.get(field)
            }
            if missing:
                raise serializers.ValidationError(missing)
        if self_recipient:
            owner = self.context["request"].user
            recipient_name = owner.get_full_name() or owner.phone
            max_length = self.fields["recipient_name"].max_length
            if len(recipient_name) > max_length:
                raise serializers.ValidationError({
                    "recipient_name": (
                        f"نام ثبت‌شده در حساب شما بیش از {max_length} کاراکتر است. "
                        "برای اصلاح نام حساب با پشتیبانی تماس بگیرید."
                    ),
                })
            data.update(
                recipient_name=recipient_name,
                recipient_phone=owner.phone,
                recipient_national_id=owner.national_id or "",
                recipient_postal_code=owner.postal_code or "",
            )
        else:
            for field, validator, message in (
                ("recipient_national_id", national_id_ok, NATIONAL_ID_ERROR),
                ("recipient_postal_code", postal_code_ok, POSTAL_CODE_ERROR),
            ):
                entered = data.get(field)
                if entered and entered != getattr(self.instance, field, None) and not validator(entered):
                    raise serializers.ValidationError({field: message})
        if self_recipient is not None:
            data["recipient_is_self"] = self_recipient
        elif self.instance and any(
            field in data and data[field] != getattr(self.instance, field)
            for field in ("recipient_name", "recipient_phone", "recipient_national_id")
        ):
            data["recipient_is_self"] = None
        if not tractor:
            if data.get("trailer_variants"):
                raise serializers.ValidationError({"tractor_type": "نوع کشنده را انتخاب کنید."})
            return data

        variants = value("trailer_variants") or []
        if tractor not in TRACTOR_KINDS or not variants or not set(variants) <= TRAILER_VARIANTS[tractor]:
            raise serializers.ValidationError({"trailer_variants": "نوع گاری با کشندهٔ انتخاب‌شده سازگار نیست."})
        legacy = self.instance.trailer_variants if self.instance and self.instance.tractor_type == tractor else []
        if (set(variants) - set(legacy or [])) & DISCONTINUED_TRAILERS:
            raise serializers.ValidationError({"trailer_variants": "این نوع گاری دیگر قابل انتخاب نیست."})
        if "vehicle_type" in data or "tractor_type" in data:
            data["vehicle_type"] = TRACTOR_KINDS[tractor]
        if "tractor_type" in data or "trailer_variants" in data:
            data["trailer_variants"] = list(dict.fromkeys(variants))
            data["trailer_type"] = TRAILER_LABELS[data["trailer_variants"][0]]
        if value("cargo_type") == "سایر" and not 2 <= len(value("cargo_note") or "") <= 150:
            raise serializers.ValidationError({"cargo_note": "برای سایر، توضیح ۲ تا ۱۵۰ نویسه‌ای وارد کنید."})
        if data.get("weight", 0) > 40:
            raise serializers.ValidationError({"weight": "وزن بار حداکثر ۴۰ تن است."})
        if len((value("recipient_name") or "").strip()) < 2:
            raise serializers.ValidationError({"recipient_name": "نام گیرنده را کامل وارد کنید."})
        for side, label in (("origin", "مبدأ"), ("destination", "مقصد")):
            fields = (side, f"{side}_province", f"{side}_zone", f"{side}_lat", f"{side}_lng", f"{side}_city_id")
            if self.instance and not any(field in data for field in fields):
                continue
            city, province, zone, lat, lng, city_id = (value(field) for field in fields)
            center = lookup(city, province, city_id) if province else None
            if not center:
                raise serializers.ValidationError({side: f"شهر {label} را از فهرست انتخاب کنید."})
            if city == "تهران" and zone not in TEHRAN_ZONES:
                raise serializers.ValidationError({f"{side}_zone": f"محدودهٔ {label} تهران را انتخاب کنید."})
            if side == "destination" and lat is None and lng is None:
                continue
            if lat is None or lng is None or abs(lat) > 90 or abs(lng) > 180:
                raise serializers.ValidationError({f"{side}_lat": f"موقعیت {label} را روی نقشه مشخص کنید."})
            if center["lat"] is not None and center["lng"] is not None and haversine(
                float(lat), float(lng), center["lat"], center["lng"]
            ) > 60:
                raise serializers.ValidationError({f"{side}_lat": f"موقعیت {label} با شهر «{city}» هم‌خوان نیست."})
        return data

    class Meta:
        model = Shipment
        fields = "__all__"
        extra_kwargs = {
            "recipient_name": {"required": False},
            "recipient_phone": {"required": False},
            "price": {"required": False, "allow_null": False},
        }
        read_only_fields = [
            "id",
            "code",
            "owner",
            "driver",
            "inspector",
            "status",
            "created_at",
            "updated_at",
            "cancel_reason",
            "operator_price",
            "price_status",
            "hold_resume",
            "waybill_code",
            "waybill_sent_at",
            "waybill_verified_at",
            "waybill_photo",
            "delivery_otp",
            "delivery_otp_verified_at",
            "penalty_amount",
            "delay_minutes",
            "force_majeure",
            "force_majeure_reason",
        ]


class InvoiceSerializer(serializers.ModelSerializer):
    paid_total = serializers.SerializerMethodField()
    balance = serializers.SerializerMethodField()
    payments = serializers.SerializerMethodField()

    def get_paid_total(self, obj) -> int:
        from django.db.models import Sum

        return obj.payments.aggregate(n=Sum("amount"))["n"] or (
            obj.amount if obj.status == "paid" else 0
        )

    def get_balance(self, obj) -> int:
        return obj.amount - self.get_paid_total(obj)

    @extend_schema_field(OpenApiTypes.OBJECT)
    def get_payments(self, obj):
        return list(obj.payments.values("id", "amount", "reference", "created_at"))

    code = serializers.CharField(source="shipment.code", read_only=True)
    route = serializers.SerializerMethodField()

    def get_route(self, obj) -> str:
        return obj.shipment.origin + " ← " + obj.shipment.destination

    class Meta:
        model = Invoice
        fields = [
            "id",
            "shipment",
            "code",
            "route",
            "amount",
            "status",
            "reference",
            "paid_at",
            "created_at",
            "paid_total",
            "balance",
            "payments",
        ]


class MessageSerializer(serializers.ModelSerializer):
    author_name = serializers.CharField(source="author.get_full_name", read_only=True)
    role = serializers.CharField(source="author.role", read_only=True)

    class Meta:
        model = TicketMessage
        fields = ["id", "author_name", "role", "body", "created_at"]


class TicketSerializer(serializers.ModelSerializer):
    messages = MessageSerializer(many=True, read_only=True)
    user_name = serializers.CharField(source="user.get_full_name", read_only=True)
    body = serializers.CharField(write_only=True, max_length=4000)

    class Meta:
        model = Ticket
        fields = [
            "id",
            "subject",
            "priority",
            "status",
            "created_at",
            "updated_at",
            "messages",
            "user_name",
            "body",
        ]
        read_only_fields = ["id", "status", "created_at", "updated_at"]

    def create(self, data):
        body = data.pop("body")
        ticket = Ticket.objects.create(**data)
        TicketMessage.objects.create(ticket=ticket, author=data["user"], body=body)
        return ticket


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = [
            "id", "title", "body", "kind", "shipment", "read", "created_at",
            "priority", "acknowledge_by", "acknowledged_at",
        ]


class ContactSerializer(LocalizedInputSerializer):
    digit_fields = ("phone",)
    personal_name_fields = ("name",)
    class Meta:
        model = ContactRequest
        fields = ["name", "phone", "message"]


class ComplaintMessageSerializer(serializers.ModelSerializer):
    author_name = serializers.CharField(source="author.get_full_name", read_only=True)
    role = serializers.CharField(source="author.role", read_only=True)

    class Meta:
        model = ComplaintMessage
        fields = ["id", "author_name", "role", "body", "created_at"]


class ComplaintPhotoSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    def get_url(self, obj) -> str:
        return versioned_file_url(f"/api/complaint-photos/{obj.id}/download/", obj.file)

    class Meta:
        model = ComplaintPhoto
        fields = ["id", "url", "created_at"]


class ComplaintSerializer(serializers.ModelSerializer):
    messages = ComplaintMessageSerializer(many=True, read_only=True)
    photos = ComplaintPhotoSerializer(many=True, read_only=True)
    user_name = serializers.CharField(source="user.get_full_name", read_only=True)
    shipment_code = serializers.CharField(
        source="shipment.code", read_only=True, default=""
    )

    class Meta:
        model = Complaint
        fields = [
            "id",
            "type",
            "shipment",
            "shipment_code",
            "description",
            "status",
            "created_at",
            "updated_at",
            "user_name",
            "messages",
            "photos",
        ]
        read_only_fields = ["id", "status", "created_at", "updated_at"]

    def validate_description(self, value):
        value = value.strip()
        if len(value) < 10:
            raise serializers.ValidationError("شرح شکایت را کامل‌تر بنویسید.")
        return value

    def validate_shipment(self, shipment):
        user = self.context["request"].user
        if shipment and user.role != "operator" and shipment.owner_id != user.id:
            raise serializers.ValidationError("این محموله متعلق به شما نیست.")
        return shipment


class ComplaintReplySerializer(serializers.Serializer):
    body = serializers.CharField(max_length=4000)

    def validate_body(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("متن پیام را بنویسید.")
        return value


class ComplaintStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=["pending", "reviewed", "resolved", "rejected"]
    )


class ShipmentMessageSerializer(serializers.ModelSerializer):
    author_name = serializers.CharField(source="author.get_full_name", read_only=True)
    role = serializers.CharField(source="author.role", read_only=True)

    class Meta:
        model = ShipmentMessage
        fields = ["id", "author_name", "role", "body", "created_at"]


class OwnerKycFileSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    def get_url(self, obj) -> str:
        return versioned_file_url(f"/api/owner-kyc/{obj.id}/download/", obj.file)

    class Meta:
        model = OwnerKycFile
        fields = ["id", "slot", "url", "created_at", "review_status", "review_note"]


class OwnerIdentitySerializer(serializers.ModelSerializer):
    files = OwnerKycFileSerializer(many=True, read_only=True)
    user_name = serializers.CharField(source="user.get_full_name", read_only=True)
    editable = serializers.SerializerMethodField()
    replacement_ready = serializers.SerializerMethodField()

    def get_editable(self, obj) -> bool:
        return not dossier_locked(obj)

    def get_replacement_ready(self, obj) -> bool:
        return obj.status == "rejected" and not any(
            file.review_status == "rejected" for file in obj.files.all()
        ) and AuditLog.objects.filter(
            actor_id=obj.user_id, action="owner_identity.replace_photo",
            object_id=str(obj.pk), created_at__gte=obj.updated_at,
        ).exists()

    class Meta:
        model = OwnerIdentity
        fields = [
            "id",
            "id_type",
            "status",
            "note",
            "updated_at",
            "user_name",
            "editable",
            "replacement_ready",
            "files",
        ]
        read_only_fields = ["id", "status", "note", "updated_at"]
