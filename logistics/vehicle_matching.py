import json
import re
from decimal import Decimal
from pathlib import Path

from django.db.models import Q


TRACTOR_KINDS = {"khavar": "truck", "single_truck": "truck", "tandem_truck": "truck", "trailer": "trailer"}
TRAILER_LABELS = {
    "open": "روباز", "side_open": "بغل بازشو", "covered": "مسقف",
    "covered_big": "مسقف اتاق بزرگ", "dump": "کمپرسی", "refrigerated": "یخچال‌دار",
    "flatbed": "کفی", "half_edge": "نیم‌لبه", "edged": "لبه‌دار",
    "transit_tent": "ترانزیت چادری", "blade_container": "تیغه (کانتینربر)",
    "container": "کانتینر", "lowboy": "کمرشکن", "bogie": "بوژی",
}
TRUCK_VARIANTS = {"open", "side_open", "covered", "dump", "refrigerated"}
TRAILER_VARIANTS = {
    "khavar": TRUCK_VARIANTS | {"covered_big"},
    "single_truck": TRUCK_VARIANTS,
    "tandem_truck": TRUCK_VARIANTS,
    "trailer": set(TRAILER_LABELS) - (TRUCK_VARIANTS - {"dump", "refrigerated"}) - {"covered_big"},
}
DISCONTINUED_TRAILERS = {"refrigerated", "lowboy", "bogie"}
HEIGHT_EXEMPT = {"open", "dump", "half_edge", "edged", "side_open"}
with Path(__file__).with_name("vehicle_standards.json").open(encoding="utf-8") as catalog:
    VEHICLE_STANDARDS = json.load(catalog)["tractors"]

STANDARD_CAPACITY = {tractor: values["capacityTons"] for tractor, values in VEHICLE_STANDARDS.items()}


def fold(value):
    letters = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩يىك٫", "01234567890123456789ییک.")
    return re.sub(r"[\s\u200c]+", "", str(value or "").translate(letters)).lower()


def resolve(value, groups):
    token = fold(value)
    if not token:
        return ""
    for key, aliases in groups.items():
        if token in {fold(alias) for alias in aliases}:
            return key
    for key, aliases in groups.items():
        if any(len(part) >= 3 and part in token for part in map(fold, aliases)):
            return key
    return ""


TRACTOR_ALIASES = {
    "khavar": ("khavar", "خاور", "خاور/911", "911"),
    "single_truck": ("single_truck", "کامیون تک"),
    "tandem_truck": ("tandem_truck", "کامیون جفت"),
    "trailer": ("trailer", "تریلی"),
}
TRAILER_ALIASES = {key: (key, label) for key, label in TRAILER_LABELS.items()}
TRAILER_ALIASES["blade_container"] += ("کانتینربر",)
TRAILER_ALIASES["half_edge"] += ("نیم لبه",)
TRAILER_ALIASES["side_open"] += ("بغل‌بازشو", "بغربازشو")


def max_meters(raw):
    text = re.sub(r"متر|m", "", fold(raw)).replace(",", ".")
    if text.endswith("+"):
        return None
    upper = text.rsplit("-", 1)[-1]
    return Decimal(upper) if re.fullmatch(r"\d+(?:\.\d+)?", upper) else None


def registered_specs(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def vehicle_standard(tractor_type, trailer_type):
    tractor = resolve(tractor_type, TRACTOR_ALIASES)
    trailer = resolve(trailer_type, TRAILER_ALIASES)
    standard = VEHICLE_STANDARDS.get(tractor)
    if standard is None:
        return None
    return {"capacityTons": standard["capacityTons"], **standard["trailers"].get(trailer, {})}


def matching_shipments(vehicle):
    if not vehicle or not vehicle.available:
        return Q(pk__in=[])
    tractor = resolve(vehicle.tractor_type, TRACTOR_ALIASES)
    trailer = resolve(vehicle.trailer_type, TRAILER_ALIASES)
    # Legacy shipments may omit the body type. A stated body type must match.
    legacy_labels = {""}
    for label in TRAILER_ALIASES.get(trailer, ()):
        words = re.split(r"[\s\u200c]+", label)
        legacy_labels.update((label, "".join(words), " ".join(words), "\u200c".join(words)))
    legacy = Q(tractor_type="", vehicle_type=vehicle.kind, trailer_type__in=legacy_labels)
    exact = Q(pk__in=[])
    if tractor and trailer:
        # Match the entire JSON string token on both SQLite and PostgreSQL.
        exact = Q(tractor_type=tractor, trailer_variants__icontains=f'"{trailer}"')
    specs = registered_specs(vehicle.specs)
    capacity = min(vehicle.capacity, STANDARD_CAPACITY.get(tractor, vehicle.capacity))
    if tractor == "khavar":
        selected_capacity = max_meters(specs.get("weight"))
        if selected_capacity is not None:
            capacity = min(capacity, selected_capacity)
    query = Q(weight__lte=capacity) & (legacy | exact)
    standard = vehicle_standard(tractor, trailer) or {}
    for field, spec, dimension in (
        ("length_m", "length", "lengthCm"),
        ("width_m", "width", "widthCm"),
        ("height_m", "roomHeight", "heightCm"),
    ):
        if field == "height_m" and trailer in HEIGHT_EXEMPT:
            continue
        limits = [max_meters(specs.get(spec))]
        if standard.get(dimension) is not None:
            limits.append(Decimal(standard[dimension]) / 100)
        limits = [limit for limit in limits if limit is not None]
        if limits:
            query &= Q(**{f"{field}__isnull": True}) | Q(**{f"{field}__lte": min(limits)})
    return query


def vehicle_matches(shipment, vehicle):
    return type(shipment).objects.filter(matching_shipments(vehicle), pk=shipment.pk).exists()
