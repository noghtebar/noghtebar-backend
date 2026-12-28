from django import forms

from .admin_localization import (
    QUANTITY, SPEC_FIELDS, SPEC_VALUES, TRACTOR_LABELS, TRAILER_LABELS,
    quantity_label, tractor_label, trailer_label, vehicle_specs,
)
from .input_validation import LICENSE_NUMBER_ERROR, digits_ok, normalize_digits
from .models import Vehicle
from .vehicle_matching import (
    CAPACITY_PRECISION_ERROR, CAPACITY_STEP, TRACTOR_ALIASES, TRACTOR_KINDS,
    TRAILER_ALIASES, VEHICLE_REGISTRATION, capacity_tenths, max_meters, registered_specs, resolve, vehicle_standard,
)


EDITABLE_SPECS = ("length", "width", "roomHeight", "edgeHeight", "weight", "floor", "feature")


class VehicleChoice(forms.Select):
    hide_empty = True

    def create_option(self, name, value, label, selected, index, **kwargs):
        option = super().create_option(name, value, label, selected, index, **kwargs)
        if value == "" and self.hide_empty:
            option["attrs"]["hidden"] = True
            option["attrs"]["disabled"] = True
        return option


def spec_field(key):
    return forms.ChoiceField(
        label=SPEC_FIELDS[key][0], required=False,
        widget=VehicleChoice(attrs={"data-vehicle-spec": key}),
    )


def choice_pairs(choices):
    return [(choice["value"], choice["label"]) for choice in choices]


class VehicleAdminForm(forms.ModelForm):
    tractor_type = forms.ChoiceField(label="نوع کشنده", widget=VehicleChoice)
    trailer_type = forms.ChoiceField(label="نوع گاری", widget=VehicleChoice)
    spec_length = spec_field("length")
    spec_width = spec_field("width")
    spec_roomHeight = spec_field("roomHeight")
    spec_edgeHeight = spec_field("edgeHeight")
    spec_weight = spec_field("weight")
    spec_floor = spec_field("floor")
    spec_feature = spec_field("feature")

    class Meta:
        model = Vehicle
        fields = (
            "driver", "plate", "license_number", "smart_card_number", "available",
            "tractor_type", "trailer_type", "capacity",
        )
        widgets = {
            "capacity": forms.NumberInput(attrs={"step": "0.1", "min": "0.1", "inputmode": "decimal"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        vehicle = self.instance
        self.original_specs = registered_specs(vehicle.specs)
        self.original_configuration = (
            resolve(vehicle.tractor_type, TRACTOR_ALIASES), resolve(vehicle.trailer_type, TRAILER_ALIASES),
        )
        original_tractor, original_trailer = self.original_configuration
        for field, raw, canonical in (
            ("tractor_type", vehicle.tractor_type, original_tractor),
            ("trailer_type", vehicle.trailer_type, original_trailer),
        ):
            self.initial[field] = canonical or raw
        self.fields["tractor_type"].choices = [("", "انتخاب کشنده"), *choice_pairs(VEHICLE_REGISTRATION["tractors"])]
        if vehicle.tractor_type and not original_tractor:
            self.fields["tractor_type"].choices.append((vehicle.tractor_type, vehicle.tractor_type))
        tractor = self.data.get(self.add_prefix("tractor_type"), "") if self.is_bound else self.initial["tractor_type"]
        trailer = self.data.get(self.add_prefix("trailer_type"), "") if self.is_bound else self.initial["trailer_type"]
        self.configuration_changed = (tractor, trailer) != (
            self.initial["tractor_type"], self.initial["trailer_type"],
        )
        for field in ("tractor_type", "trailer_type"):
            self.fields[field].required = bool(tractor or trailer or any(self.original_configuration))
        trailers = VEHICLE_REGISTRATION["trailers"].get(tractor, [])
        current_trailer = self.initial["trailer_type"]
        choices = [
            item for item in trailers
            if item["value"] not in VEHICLE_REGISTRATION["discontinuedTrailers"]
            or (tractor == self.initial["tractor_type"] and current_trailer == item["value"])
        ]
        self.fields["trailer_type"].choices = [("", "انتخاب گاری"), *choice_pairs(choices)]
        if current_trailer and tractor == self.initial["tractor_type"] and current_trailer not in dict(self.fields["trailer_type"].choices):
            self.fields["trailer_type"].choices.append((current_trailer, trailer_label(current_trailer)))

        self.configuration = VEHICLE_REGISTRATION["configurations"].get(tractor, {}).get(trailer, [])
        by_key = {field["key"]: field for field in self.configuration}
        for key in EDITABLE_SPECS:
            name = f"spec_{key}"
            field = self.fields[name]
            config = by_key.get(key)
            field.widget.attrs["data-vehicle-label"] = field.label
            if not config:
                # The browser enables this control if the operator switches configuration.
                field.disabled = True
                continue
            field.label = config["title"]
            field.required = self.configuration_changed
            field.widget.hide_empty = field.required
            field.choices = [("", "انتخاب کنید" if field.required else "ثبت نشده"), *choice_pairs(config["options"])]
            current = self.original_specs.get(key)
            if current is not None and current != "":
                current = str(current)
                if current not in dict(field.choices) and not self.configuration_changed:
                    old_label = dict(vehicle_specs(self.original_specs)).get(SPEC_FIELDS[key][0], current)
                    field.choices.append((current, old_label))
                if current in dict(field.choices):
                    self.initial[name] = current

        if vehicle.pk and vehicle.capacity is not None:
            self.initial["capacity"] = capacity_tenths(vehicle.capacity)
        self.fields["capacity"].help_text = "ظرفیت ثبت‌شدهٔ همین خودرو، به تن و با حداکثر یک رقم اعشار."
        self.fields["plate"].help_text = "نمونه: ۱۲ ب ۳۴۵ ایران ۶۷"

    def clean_capacity(self):
        value = self.cleaned_data["capacity"]
        if value != value.quantize(CAPACITY_STEP):
            raise forms.ValidationError(CAPACITY_PRECISION_ERROR)
        if self.instance.pk and "capacity" not in self.changed_data:
            return self.instance.capacity
        return value

    def clean_plate(self):
        return normalize_digits(self.cleaned_data["plate"])

    def clean_smart_card_number(self):
        value = normalize_digits(self.cleaned_data["smart_card_number"])
        field = Vehicle._meta.get_field("smart_card_number")
        field.run_validators(value)
        return value

    def clean_license_number(self):
        value = normalize_digits(self.cleaned_data["license_number"])
        if value != self.instance.license_number and not digits_ok(value, 10):
            raise forms.ValidationError(LICENSE_NUMBER_ERROR)
        return value

    def clean(self):
        data = super().clean()
        tractor, trailer = data.get("tractor_type"), data.get("trailer_type")
        driver, license_number = data.get("driver"), data.get("license_number")
        if driver and license_number and ({"driver", "license_number"} & set(self.changed_data)):
            profile_license = getattr(getattr(driver, "driver_profile", None), "license_number", "")
            if profile_license and license_number != profile_license:
                self.add_error("license_number", "شماره باید با گواهینامهٔ ثبت‌شده در پروندهٔ راننده یکسان باشد.")

        specs = self.original_specs.copy()
        active = {field["key"] for field in self.configuration}
        if self.configuration_changed:
            for key in EDITABLE_SPECS:
                if key not in active:
                    specs.pop(key, None)
            ground = next((field for field in self.configuration if field["key"] == "groundHeight"), None)
            if not ground or str(specs.get("groundHeight")) not in dict(choice_pairs(ground["options"])):
                specs.pop("groundHeight", None)
        for key in active.intersection(EDITABLE_SPECS):
            name = f"spec_{key}"
            if name not in data or (name not in self.changed_data and not self.configuration_changed):
                continue
            if data[name]:
                specs[key] = data[name]
            else:
                specs.pop(key, None)

        standard = vehicle_standard(tractor, trailer) or {}
        limit = standard.get("capacityTons")
        if tractor == "khavar" and limit is not None:
            limit = min(limit, max_meters(specs.get("weight")) or limit)
        capacity = data.get("capacity")
        capacity_changed = self.configuration_changed or "capacity" in self.changed_data or "spec_weight" in self.changed_data
        if capacity is not None and limit is not None and capacity > limit and capacity_changed:
            self.add_error("capacity", f"ظرفیت این ترکیب حداکثر {quantity_label(limit, 'تن')} است.")
        if tractor in TRACTOR_KINDS:
            self.instance.kind = "refrigerated" if trailer == "refrigerated" else TRACTOR_KINDS[tractor]
        self.instance.specs = specs
        return data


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
