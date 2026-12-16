from django import forms

from .admin_localization import (
    QUANTITY, SPEC_FIELDS, SPEC_VALUES, TRACTOR_LABELS, TRAILER_LABELS,
    tractor_label, trailer_label, vehicle_specs,
)
from .vehicle_matching import registered_specs


class PersianVehicleSpecs(forms.JSONField):
    def __init__(self, value, **kwargs):
        super().__init__(**kwargs)
        self.original = registered_specs(value)

    def prepare_value(self, value):
        if isinstance(value, dict):
            value = dict(vehicle_specs(value))
        return super().prepare_value(value)

    def to_python(self, value):
        result = super().to_python(value)
        if result is None:
            return None
        if not isinstance(result, dict):
            raise forms.ValidationError("مشخصات خودرو را به‌صورت جفت عنوان و مقدار وارد کنید.")
        keys = {label: key for key, (label, _) in SPEC_FIELDS.items()}
        spec_values = {label: code for code, label in SPEC_VALUES.items()}
        spec_values["چوبی"] = "wood"
        original_localized = dict(vehicle_specs(self.original))
        specs = {}
        for label, raw in result.items():
            key = keys.get(label, label)
            if label in original_localized and raw == original_localized[label]:
                specs[key] = self.original[key]
            elif isinstance(raw, str) and raw in spec_values:
                specs[key] = spec_values[raw]
            elif key in SPEC_FIELDS and isinstance(raw, str):
                specs[key] = self.parse_quantity(raw)
            else:
                specs[key] = raw
        return specs

    @staticmethod
    def parse_quantity(raw):
        value = raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٫", "0123456789."))
        for label, code in (("بیش از ", "above "), ("کمتر از ", "below "), (" تا ", "-")):
            value = value.replace(label, code)
        match = QUANTITY.fullmatch(value)
        if not match:
            return raw
        direction, first, last, plus, unit = match.groups()
        if direction == "below":
            return value
        if last:
            return f"{first}-{last}"
        if plus or direction == "above":
            return first + "+"
        if unit in {"ft", "فوت"}:
            return first + "ft"
        return first if unit in {"متر", "سانتی‌متر", "تن", "کیلوگرم"} else value

    def has_changed(self, initial, data):
        try:
            return registered_specs(initial) != (self.to_python(data) or {})
        except forms.ValidationError:
            return True


def localize_vehicle_fields(fields, vehicle, prefix=""):
    for name, labels, display in (
        ("tractor_type", TRACTOR_LABELS, tractor_label),
        ("trailer_type", TRAILER_LABELS, trailer_label),
    ):
        field = fields.get(prefix + name)
        if not field:
            continue
        old = getattr(vehicle, name, "")
        choices = [("", "—"), *labels.items()]
        if old and old not in labels:
            choices.append((old, display(old)))
        field.widget = forms.Select(choices=choices)
    if prefix + "specs" in fields:
        original = fields[prefix + "specs"]
        fields[prefix + "specs"] = PersianVehicleSpecs(
            getattr(vehicle, "specs", {}), label=original.label, required=original.required,
            widget=forms.Textarea(attrs={"rows": 8, "dir": "rtl"}),
        )
