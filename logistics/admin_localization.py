import re
from datetime import datetime

from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.db import models

from .vehicle_matching import TRACTOR_ALIASES, TRAILER_ALIASES, TRAILER_LABELS, capacity_tenths, registered_specs, resolve

TRACTOR_LABELS = {
    "khavar": "خاور/۹۱۱", "single_truck": "کامیون تک", "tandem_truck": "کامیون جفت", "trailer": "تریلی",
}
SPEC_FIELDS = {
    "weight": ("وزن قابل بارگیری", "تن"),
    "length": ("طول اتاق", "متر"),
    "width": ("عرض اتاق", "متر"),
    "roomHeight": ("ارتفاع اتاق", "متر"),
    "edgeHeight": ("ارتفاع لبهٔ اتاق", "سانتی‌متر"),
    "groundHeight": ("ارتفاع از زمین", "متر"),
    "floor": ("کف اتاق", ""),
    "feature": ("ویژگی اتاق", ""),
}
DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
SPEC_VALUES = {"wood": "چوبی", "metal": "فلزی", "wooden": "چوبی", "steel": "فولادی"}
VEHICLE_LABELS = {"truck": "کامیون", "pickup": "وانت", "refrigerated": "یخچال‌دار"}
UNITS = {
    "m": "متر", "meter": "متر", "meters": "متر", "metre": "متر", "metres": "متر",
    "cm": "سانتی‌متر", "mm": "میلی‌متر", "km": "کیلومتر",
    "kg": "کیلوگرم", "kilogram": "کیلوگرم", "kilograms": "کیلوگرم",
    "g": "گرم", "t": "تن", "ton": "تن", "tonnes": "تن", "ft": "فوت",
    "متر": "متر", "سانتی‌متر": "سانتی‌متر", "کیلوگرم": "کیلوگرم", "تن": "تن", "فوت": "فوت",
}
QUANTITY = re.compile(
    r"(?:(above|over|more than|below|under|less than)\s+)?(\d+(?:[.٫]\d+)?)"
    r"(?:\s*[-–]\s*(\d+(?:[.٫]\d+)?))?\s*(\+)?\s*([a-z\u0600-\u06ff\u200c]+)?",
    re.IGNORECASE,
)


def tractor_label(value):
    return TRACTOR_LABELS.get(resolve(value, TRACTOR_ALIASES), value or "—")


def trailer_label(value):
    return TRAILER_LABELS.get(resolve(value, TRAILER_ALIASES), value or "—")


def vehicle_label(value):
    return VEHICLE_LABELS.get(str(value).strip().lower()) or tractor_label(value)


def quantity_label(value, unit=""):
    value = str(value).strip()
    match = QUANTITY.fullmatch(value)
    if not match:
        return value
    direction, first, last, plus, suffix = match.groups()
    if suffix and suffix.lower() not in UNITS:
        return value
    unit = UNITS.get((suffix or "").lower(), unit)
    number = first.translate(DIGITS)
    if last:
        number += " تا " + last.translate(DIGITS)
    if plus or (direction and direction.lower() in {"above", "over", "more than"}):
        number = "بیش از " + number
    if direction and direction.lower() in {"below", "under", "less than"}:
        number = "کمتر از " + number
    return f"{number} {unit}".strip()


def vehicle_specs(value):
    for key, raw in registered_specs(value).items():
        if raw is None or raw == "":
            continue
        label, unit = SPEC_FIELDS.get(key, (key, ""))
        localized = SPEC_VALUES.get(str(raw).lower()) or quantity_label(raw, unit)
        yield label, localized


def vehicle_capacity_label(value):
    if value is None or value == "":
        return "—"
    return quantity_label(capacity_tenths(value), "تن").replace(".", "٫")


def admin_time(value):
    if not value:
        return "—"
    if isinstance(value, datetime) and timezone.is_aware(value):
        value = timezone.localtime(value)
    return format_html('<time data-jalali datetime="{}">—</time>', value.isoformat())


def shipment_status_label(shipment):
    label = shipment.get_status_display()
    return f"تأیید شده · {label}" if shipment.status == "approved" else label


def detail_table(rows):
    return format_html(
        '<table class="alamut-details"><tbody>{}</tbody></table>',
        format_html_join("", '<tr><th scope="row">{}</th><td>{}</td></tr>', rows),
    )


LOCALIZED_ADMIN_FIELDS = {
    "tractor_type": tractor_label,
    "trailer_type": trailer_label,
    "trailer_variants": lambda values: "، ".join(map(trailer_label, values or [])) or "—",
    "specs": lambda value: detail_table(vehicle_specs(value)) if value else "—",
    "actual_vehicle": vehicle_label,
    "vehicle_type": vehicle_label,
    "weight": lambda value: quantity_label(value, "تن"),
    "capacity": vehicle_capacity_label,
    **{field: (lambda value: quantity_label(value, "متر")) for field in ("length_m", "width_m", "height_m")},
    **{field: (lambda value: quantity_label(value, "کیلوگرم")) for field in ("weight_empty", "weight_full", "weight_net")},
    "accuracy": lambda value: quantity_label(value, "متر"),
    "distance_km": lambda value: quantity_label(value, "کیلومتر"),
    "eta_minutes": lambda value: quantity_label(value, "دقیقه"),
}


def field_formatter(model, name):
    field = next((field for field in model._meta.fields if field.name == name), None)
    if isinstance(field, models.DateField):
        return admin_time
    if model._meta.model_name == "vehicle" and name == "kind":
        return vehicle_label
    formatter = LOCALIZED_ADMIN_FIELDS.get(name) if field else None
    if formatter:
        return lambda value: "—" if value is None or value == "" else formatter(value)


class LocalizedAdminColumns:
    def get_list_display(self, request):
        columns = []
        for name in super().get_list_display(request):
            formatter = field_formatter(self.model, name)
            if not formatter:
                columns.append(name)
                continue

            def column(obj, name=name, formatter=formatter):
                return formatter(getattr(obj, name))

            column.__name__ = name
            column.short_description = self.model._meta.get_field(name).verbose_name
            column.admin_order_field = name
            columns.append(column)
        return tuple(columns)
