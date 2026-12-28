"""Field inspector missions, checklist photos, and operator decisions."""

from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.db import transaction
from django.forms.models import model_to_dict
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from .driver_flow import expire_phone_codes
from .input_validation import MOBILE_ERROR, PERSONAL_NAME_ERROR, mobile_ok, normalize_phone, personal_name_ok
from .realtime import notify_one
from .models import AuditLog, Inspection, InspectionPhoto, InspectorAccount, Shipment, User
from .services import audit, event

CHECKLIST = [
    {"key": "vehicle_present", "label": "خودرو در محل بارگیری حاضر است"},
    {"key": "vehicle_match", "label": "خودرو با مأموریت می‌خواند"},
    {"key": "cargo_identity", "label": "هویت محموله با درخواست یکی است"},
    {"key": "cargo_info", "label": "اطلاعات ثبت‌شده بار درست است"},
    {"key": "seal", "label": "پلمب سالم است"},
    {"key": "lashing", "label": "مهار بار درست است"},
]
PHOTO_KINDS = {
    "seal",
    "lashing",
    "weighbridge_empty",
    "weighbridge_full",
    "cargo",
    "other",
}
OPEN_STATUSES = [
    "assigned",
    "en_route_pickup",
    "arrived_pickup",
    "loading",
    "waybill",
    "in_transit",
    "near_destination",
    "on_hold",
    "delivered",
]
CLOSED = {"completed", "cancelled"}
DETAIL_FIELDS = (
    ("seal_number", "شماره پلمب"),
    ("notes", "یادداشت متصدی"),
    ("actual_cargo_type", "نوع واقعی کالا"),
    ("actual_vehicle", "خودروی واقعی"),
    ("weight_empty", "وزن خالی"),
    ("weight_full", "وزن پر"),
    ("weight_net", "وزن خالص"),
    ("recorded_cargo_value", "ارزش ثبت‌شده کالا"),
    ("packaging_ok", "سلامت بسته‌بندی"),
    ("weight_ok", "تطبیق وزن و کالا"),
    ("vehicle_ok", "آمادگی و سلامت خودرو"),
    ("discrepancies", "مغایرت‌ها"),
)
INSPECTION_STATUSES = {
    "loading": {"loading", "arrived_pickup", "waybill", "on_hold"},
    "delivery": {"near_destination", "delivered", "on_hold"},
}


def merge_checklist(saved):
    saved = {item.get("key"): item for item in (saved or []) if isinstance(item, dict)}
    rows = []
    for item in CHECKLIST:
        current = saved.get(item["key"], {})
        rows.append(
            {
                "key": item["key"],
                "label": item["label"],
                "checked": bool(current.get("checked")),
                "note": str(current.get("note") or "")[:300],
            }
        )
    return rows


def inspection_review_rows(report):
    rows = []
    for field, label in DETAIL_FIELDS:
        value = getattr(report, field)
        if value is not None and value != "" and value != []:
            rows.append({
                "key": f"field_{field}", "label": label, "value": value,
                "is_check": isinstance(value, bool),
            })
    for item in merge_checklist(report.checklist) if report.checklist else ():
        rows.append({
            "key": f"check_{item['key']}", "label": item["label"],
            "value": item["checked"], "note": item.get("note", ""), "is_check": True,
        })
    for photo in report.photos.all():
        rows.append({
            "key": f"photo_{photo.pk}", "label": photo.get_kind_display(), "photo": photo,
            "preview": photo.file.name.lower().endswith((".png", ".jpg", ".jpeg")),
        })
    for row in rows:
        row["decision"] = report.item_reviews.get(row["key"], "")
        row["group"] = (
            "تصاویر" if row.get("photo") else
            "چک‌لیست میدانی" if row["key"].startswith("check_") else
            "اطلاعات و مغایرت‌ها"
        )
    return rows


def inspection_status(shipment):
    if shipment.status == "on_hold" and shipment.hold_resume:
        return shipment.hold_resume
    return shipment.status


def can_review_inspection(report, shipment, operator_decided):
    return (
        shipment.includes_inspection(report)
        and inspection_status(shipment) in INSPECTION_STATUSES.get(report.stage, ())
        and (report.decision == "pending" or not operator_decided)
    )


def _inspector_shipment(user, shipment_id):
    shipment = Shipment.objects.select_for_update().get(pk=shipment_id)
    if user.role != "inspector" or shipment.inspector_id != user.id:
        raise PermissionDenied("این مأموریت به شما تخصیص ندارد.")
    return shipment


def can_assign_inspector(shipment):
    return (
        shipment.driver_id is not None
        and shipment.inspector_id is None
        and shipment.status in OPEN_STATUSES
    )


@transaction.atomic
def assign_inspector(user, shipment_id, inspector_id):
    if user.role != User.Role.OPERATOR:
        raise PermissionDenied()
    # Inspector deactivation locks the account before updating its shipments.
    inspector = User.objects.select_for_update().filter(
        pk=inspector_id, role=User.Role.INSPECTOR, is_active=True,
    ).first()
    if inspector is None:
        raise ValidationError("متصدی فعال انتخاب کنید.")
    shipment = Shipment.objects.select_for_update().get(pk=shipment_id)
    if shipment.inspector_id == inspector.pk and shipment.status in OPEN_STATUSES:
        return shipment
    if not can_assign_inspector(shipment):
        raise ValidationError("تخصیص متصدی برای این محموله امکان‌پذیر نیست.")
    shipment.inspector = inspector
    shipment.save(update_fields=["inspector", "updated_at"])
    audit(user, "shipment.assign_inspector", shipment, {"inspector": inspector.pk})
    notify_one(
        user=inspector,
        shipment=shipment,
        title=f"مأموریت بازرسی {shipment.code}",
        body=f"{shipment.origin} به {shipment.destination}",
    )
    return shipment


def _open_inspection(shipment, user, stage):
    report = (
        shipment.current_inspections.filter(stage=stage, decision="pending").order_by("-id").first()
    )
    if report:
        return report
    return Inspection.objects.create(
        shipment=shipment,
        inspector=user,
        stage=stage,
        packaging_ok=False,
        weight_ok=False,
        vehicle_ok=False,
        seal_number="",
        passed=False,
        decision="pending",
        checklist=merge_checklist([]),
    )


def inspection_was_submitted(report):
    return AuditLog.objects.filter(
        action="inspection.report", object_id=str(report.pk), detail__finalize=True,
    ).exists()


def inspection_display_status(report):
    if report.passed:
        return "approved"
    if report.decision == "stopped":
        return "rejected"
    return "submitted" if inspection_was_submitted(report) else "draft"


@transaction.atomic
def save_inspection_photo(user, shipment_id, uploaded, kind, photo_id=None):
    shipment = _inspector_shipment(user, shipment_id)
    if kind not in PHOTO_KINDS:
        raise ValidationError("نوع عکس بازرسی معتبر نیست.")
    from .operations import validate_upload

    uploaded = validate_upload(uploaded)
    if uploaded.size > 5 * 1024 * 1024:
        raise ValidationError("حجم عکس بازرسی بیشتر از ۵ مگابایت است.")
    status = inspection_status(shipment)
    stage = "delivery" if status in ("near_destination", "delivered") else "loading"
    if status not in INSPECTION_STATUSES[stage]:
        raise ValidationError("وضعیت بار با مرحله بازرسی مطابقت ندارد.")
    latest = shipment.current_inspections.filter(stage=stage).order_by("-id").first()
    if latest and latest.passed:
        raise ValidationError("این گزارش قبلاً تأیید شده است.")
    report = _open_inspection(shipment, user, stage)
    if inspection_was_submitted(report):
        raise ValidationError("گزارش برای تصمیم اپراتور ارسال شده است.")
    if photo_id is None:
        photo = InspectionPhoto.objects.create(inspection=report, kind=kind, file=uploaded)
    else:
        photo = get_object_or_404(report.photos, pk=photo_id, kind=kind)
        previous = photo.file
        photo.file = uploaded
        photo.save(update_fields=["file"])
        transaction.on_commit(lambda: previous.delete(save=False))
    audit(user, "inspection.photo", photo, {"kind": kind})
    return report


@transaction.atomic
def save_inspection_report(user, shipment_id, payload):
    shipment = _inspector_shipment(user, shipment_id)
    status = inspection_status(shipment)
    stage = payload.get("stage") or (
        "delivery" if status in ("near_destination", "delivered") else "loading"
    )
    if stage not in ("loading", "delivery"):
        raise ValidationError("مرحله بازرسی معتبر نیست.")
    if status not in INSPECTION_STATUSES[stage]:
        raise ValidationError("وضعیت بار با مرحله بازرسی مطابقت ندارد.")
    finalize = payload.get("finalize") in [True, "true", "1", 1]
    latest = shipment.current_inspections.filter(stage=stage).order_by("-id").first()
    if latest and latest.passed:
        if finalize:
            return latest
        raise ValidationError("این گزارش قبلاً تأیید شده است.")
    report = _open_inspection(shipment, user, stage)
    submitted = inspection_was_submitted(report)
    original = model_to_dict(report) if submitted else None
    previous_rows = {
        row["key"]: (row.get("value"), row.get("note"))
        for row in inspection_review_rows(report)
    } if report.item_reviews else {}
    checklist = merge_checklist(payload.get("checklist"))
    report.checklist = checklist
    report.notes = str(payload.get("notes") or "")[:2000]
    report.seal_number = str(payload.get("seal_number") or report.seal_number or "")[:60]
    report.actual_cargo_type = str(payload.get("actual_cargo_type") or "")[:80]
    report.actual_vehicle = str(payload.get("actual_vehicle") or "")[:80]
    for key in ("weight_empty", "weight_full", "recorded_cargo_value"):
        raw = payload.get(key)
        if raw in (None, ""):
            continue
        try:
            setattr(
                report,
                key,
                int(raw) if key == "recorded_cargo_value" else Decimal(str(raw)),
            )
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError("مقدار وزن یا ارزش معتبر نیست.")
    if report.weight_empty is not None and report.weight_full is not None:
        report.weight_net = report.weight_full - report.weight_empty
    checked = {item["key"]: item["checked"] for item in checklist}
    report.packaging_ok = bool(checked.get("cargo_info") and checked.get("cargo_identity"))
    report.weight_ok = report.weight_net is not None or bool(checked.get("seal"))
    report.vehicle_ok = bool(checked.get("vehicle_present") and checked.get("vehicle_match"))
    report.discrepancies = [
        item["label"] for item in checklist if not item["checked"]
    ]
    manual = str(payload.get("discrepancy_note") or "").strip()
    if manual:
        report.discrepancies.append(manual[:300])
    if previous_rows:
        report.item_reviews = {
            row["key"]: row["decision"]
            for row in inspection_review_rows(report)
            if row["decision"] and previous_rows.get(row["key"]) == (row.get("value"), row.get("note"))
        }
    if submitted:
        if finalize and model_to_dict(report) == original:
            return report
        raise ValidationError("گزارش برای تصمیم اپراتور ارسال شده است. وضعیت آن را در همین صفحه بررسی کنید.")
    if finalize:
        if report.photos.count() < 1:
            raise ValidationError("حداقل یک عکس بازرسی لازم است.")
        report.decision = "pending"
        report.passed = False
        event(shipment, user, "گزارش بازرسی برای مرکز عملیات ارسال شد.")
        for operator in User.objects.filter(role="operator", is_active=True)[:10]:
            notify_one(
                user=operator,
                shipment=shipment,
                title=f"گزارش بازرسی {shipment.code}",
                body="گزارش متصدی منتظر تأیید یا توقف است.",
            )
    report.save()
    audit(user, "inspection.report", report, {"finalize": finalize})
    return report


def _release(shipment, user, note):
    if shipment.status == "on_hold":
        shipment.status = shipment.hold_resume or "loading"
        shipment.hold_resume = ""
        shipment.save(update_fields=["status", "hold_resume", "updated_at"])
    event(shipment, user, note)
    if shipment.driver_id:
        notify_one(
            user_id=shipment.driver_id,
            shipment=shipment,
            title="بازرسی تأیید شد",
            body=note[:180],
        )
    if shipment.owner_id:
        notify_one(
            user_id=shipment.owner_id,
            shipment=shipment,
            title="بازرسی تأیید شد",
            body=note[:180],
        )


def _stop(shipment, user, note):
    if shipment.status != "on_hold":
        shipment.hold_resume = shipment.status
        shipment.status = "on_hold"
        shipment.save(update_fields=["status", "hold_resume", "updated_at"])
    event(shipment, user, "توقف به‌خاطر مغایرت: " + note[:180])
    for person_id in (shipment.driver_id, shipment.owner_id):
        if person_id:
            notify_one(
                user_id=person_id,
                shipment=shipment,
                title="مأموریت موقتاً متوقف شد",
                body=note[:180],
            )


@transaction.atomic
def decide_inspection(user, inspection_id, decision, note, item_reviews=None):
    if user.role != "operator":
        raise PermissionDenied()
    shipment_id = get_object_or_404(Inspection, pk=inspection_id).shipment_id
    shipment = Shipment.objects.select_for_update().get(pk=shipment_id)
    report = get_object_or_404(Inspection.objects.select_for_update(), pk=inspection_id)
    decided = AuditLog.objects.filter(action="inspection.decision", object_id=str(report.pk)).exists()
    if (
        not can_review_inspection(report, shipment, decided)
        or (report.decision == "pending" and not inspection_was_submitted(report))
        or shipment.current_inspections.filter(stage=report.stage, pk__gt=report.pk).exists()
    ):
        raise ValidationError("این گزارش دیگر در مرحلهٔ بررسی اپراتور نیست.")
    if item_reviews is not None:
        valid_keys = {row["key"] for row in inspection_review_rows(report)}
        if not isinstance(item_reviews, dict) or any(
            key not in valid_keys or value not in ("approved", "rejected", "")
            for key, value in item_reviews.items()
        ):
            raise ValidationError("تصمیم موردی با اطلاعات این گزارش مطابقت ندارد.")
        report.item_reviews = {
            key: value for key, value in {**report.item_reviews, **item_reviews}.items() if value
        }
    if not decision and item_reviews is not None:
        if item_reviews:
            report.save(update_fields=["item_reviews"])
            audit(user, "inspection.item_review", report, {"items": item_reviews})
        return shipment
    if decision not in ("approved", "corrected", "stopped"):
        raise ValidationError("تصمیم بازرسی معتبر نیست.")
    if decision == "approved" and "rejected" in report.item_reviews.values():
        raise ValidationError("برای گزارش دارای موارد ردشده، تأیید با اصلاح یا رد گزارش را انتخاب کنید.")
    note = str(note or "").strip()
    if len(note) < 3:
        raise ValidationError("یادداشت تصمیم حداقل ۳ نویسه است.")
    report.decision = decision
    report.decision_note = note[:500]
    report.passed = decision in ("approved", "corrected")
    report.save(update_fields=["decision", "decision_note", "passed", "item_reviews"])
    if decision == "stopped":
        _stop(shipment, user, note)
    else:
        _release(shipment, user, "بازرسی تأیید شد." if decision == "approved" else "بازرسی با اصلاح تأیید شد.")
    audit(user, "inspection.decision", report, {"decision": decision, "items": report.item_reviews})
    return shipment


def _split_name(full_name):
    parts = [part for part in str(full_name or "").split() if part]
    if not parts:
        raise ValidationError("نام متصدی را بنویسید.")
    if not personal_name_ok(" ".join(parts)):
        raise ValidationError(PERSONAL_NAME_ERROR)
    return parts[0][:150], " ".join(parts[1:])[:150] or "متصدی"


def inspector_name_parts(payload, inspector=None):
    if not any(field in payload for field in ("first_name", "last_name")):
        return _split_name(payload.get("full_name"))
    parts = tuple(" ".join(str(payload.get(field) or "").split()) for field in ("first_name", "last_name"))
    if any(not value or len(value) > 150 for value in parts):
        raise ValidationError("نام و نام خانوادگی متصدی را کامل وارد کنید.")
    invalid = {
        field: PERSONAL_NAME_ERROR
        for field, value in zip(("first_name", "last_name"), parts)
        if value != getattr(inspector, field, None) and not personal_name_ok(value)
    }
    if invalid:
        raise ValidationError(invalid)
    return parts


@transaction.atomic
def create_inspector(user, payload):
    if user.role != "operator" and not user.is_superuser:
        raise PermissionDenied()
    phone = normalize_phone(payload.get("phone"))
    if not mobile_ok(phone):
        raise ValidationError(MOBILE_ERROR)
    if User.objects.filter(phone=phone).exists():
        raise ValidationError("این شماره قبلاً ثبت شده است.")
    first, last = inspector_name_parts(payload)
    created = User(
        username="inspector" + uuid4().hex,
        phone=phone,
        first_name=first,
        last_name=last,
        role="inspector",
        verified=True,
        is_active=True,
        capabilities=[],
    )
    created.set_unusable_password()
    created.save()
    account = InspectorAccount.objects.create(user=created, notes=str(payload.get("notes") or "")[:500])
    audit(user, "inspector.create", created, {})
    return account


def unassign_open_inspections(inspector):
    return Shipment.objects.filter(inspector=inspector).exclude(
        status__in=CLOSED
    ).update(inspector=None, updated_at=timezone.now())


@transaction.atomic
def update_inspector(user, inspector_id, payload):
    if user.role != "operator" and not user.is_superuser:
        raise PermissionDenied()
    inspector = get_object_or_404(
        User.objects.select_for_update(), pk=inspector_id, role=User.Role.INSPECTOR,
        is_staff=False, is_superuser=False,
    )
    previous_phone = inspector.phone
    was_active = inspector.is_active
    account, _ = InspectorAccount.objects.get_or_create(user=inspector)
    if {"first_name", "last_name"} & payload.keys():
        first, last = inspector_name_parts({
            "first_name": payload.get("first_name", inspector.first_name),
            "last_name": payload.get("last_name", inspector.last_name),
        }, inspector)
        inspector.first_name = first
        inspector.last_name = last
    elif "full_name" in payload:
        first, last = _split_name(payload.get("full_name"))
        inspector.first_name = first
        inspector.last_name = last
    if "phone" in payload:
        phone = normalize_phone(payload["phone"])
        if not mobile_ok(phone):
            raise ValidationError(MOBILE_ERROR)
        if User.objects.exclude(pk=inspector.pk).filter(phone=phone).exists():
            raise ValidationError("این شماره قبلاً ثبت شده است.")
        inspector.phone = phone
    if "notes" in payload:
        account.notes = str(payload.get("notes") or "")[:500]
    unassigned = 0
    if "is_active" in payload:
        active = payload.get("is_active") in [True, "true", "1", 1]
        inspector.is_active = active
        if not active:
            unassigned = unassign_open_inspections(inspector)
    if previous_phone != inspector.phone or was_active != inspector.is_active:
        inspector.session_revision += 1
        expire_phone_codes((previous_phone, inspector.phone))
    inspector.save()
    account.save()
    audit(user, "inspector.update", inspector, {"unassigned": unassigned})
    return account, unassigned


def inspector_public(account):
    person = account.user
    return {
        "id": person.id,
        "full_name": person.get_full_name(),
        "phone": person.phone,
        "notes": account.notes,
        "is_active": person.is_active,
        "last_login": person.last_login,
    }
