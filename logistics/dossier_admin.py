from django import forms
from django.core.files.base import ContentFile
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError as SerializerError
from .draft_photos import draft_photo_records
from .admin_vehicle import localize_vehicle_fields

from .models import DriverCredential, DriverProfile, OwnerIdentity, OwnerKycFile, Ticket, User, Vehicle
from .name_forms import FullNameField, combine_posted_name, name_parts
from .operations import (
    IDENTITY_PAIRS, ProfileSerializer, required_credentials, validate_driver_dossier_details,
    validate_driver_national_id_claim,
)
from .serializers import UserSerializer, VehicleSerializer
from .services import audit, owner_identity_fields_complete
from .vehicle_matching import capacity_tenths
from .uploads import IMAGE_UPLOAD_ACCEPT, IMAGE_UPLOAD_MAX_BYTES, validate_image_upload


USER_FIELDS = ("email", "postal_code", "company")
DRIVER_FIELDS = (
    "national_id", "birth_date", "license_number", "license_expiry",
    "insurance_expiry", "emergency_name", "emergency_phone", "address",
)
VEHICLE_FIELDS = (
    "kind", "plate", "capacity", "tractor_type", "trailer_type", "smart_card_number", "specs",
)


class SupportTicketField(forms.ModelChoiceField):
    def label_from_instance(self, ticket):
        return f"#{ticket.pk} · {ticket.subject}"


class DossierCorrectionForm(forms.Form):
    ticket = SupportTicketField(queryset=Ticket.objects.none(), label="مکاتبهٔ پشتیبانی")
    reason = forms.CharField(label="دلیل اصلاح", min_length=5, max_length=500, widget=forms.Textarea(attrs={"rows": 2}))
    version = forms.CharField(widget=forms.HiddenInput)
    reopen = forms.BooleanField(label="ارسال پرونده برای بررسی دوباره", required=False)

    def __init__(self, case, data=None, *args, **kwargs):
        self.case = case
        self.driver = isinstance(case, DriverProfile)
        self.vehicle = getattr(case.user, "vehicle", None) if self.driver else None
        groups = [("user", case.user, USER_FIELDS + (() if self.driver else ("national_id",)))]
        if self.driver:
            groups.append(("profile", case, DRIVER_FIELDS))
        if self.vehicle:
            groups.append(("vehicle", self.vehicle, VEHICLE_FIELDS))
        self.groups = groups
        super().__init__(combine_posted_name(data, "user_", case.user), *args, **kwargs)
        self.fields["ticket"].queryset = case.user.tickets.filter(messages__isnull=False).distinct()
        self.initial["version"] = case.updated_at.isoformat()
        if case.status not in ("approved", "rejected"):
            del self.fields["reopen"]
        self.fields["user_full_name"] = FullNameField(required=False)
        self.initial["user_full_name"] = case.user.get_full_name()
        for prefix, instance, names in groups:
            for name, field in forms.fields_for_model(type(instance), fields=names).items():
                key = f"{prefix}_{name}"
                self.fields[key] = field
                self.initial[key] = getattr(instance, name)
                if isinstance(field, forms.DateField):
                    field.widget = forms.DateInput(format="%Y-%m-%d", attrs={"class": "vDateField"})
        if self.vehicle:
            localize_vehicle_fields(self.fields, self.vehicle, "vehicle_")
            self.fields["vehicle_capacity"].widget.attrs["step"] = "0.1"
            self.initial["vehicle_capacity"] = capacity_tenths(self.vehicle.capacity)
        if self.driver:
            kinds = required_credentials(case) | set(case.user.credentials.values_list("kind", flat=True))
            if not case.license_number:
                kinds |= set().union(*IDENTITY_PAIRS)
            self.uploads = {kind: label for kind, label in DriverCredential.KINDS if kind in kinds}
        else:
            self.fields["id_type"] = forms.ChoiceField(choices=OwnerIdentity.Kind.choices, label="نوع مدرک")
            self.initial["id_type"] = case.id_type
            self.uploads = dict(OwnerKycFile.Slot.choices)
        for kind, label in self.uploads.items():
            token_field = f"upload_{kind}"
            self.fields[token_field] = forms.UUIDField(required=False, widget=forms.HiddenInput)
            self.fields[f"file_{kind}"] = forms.FileField(
                label=f"جایگزینی تصویر {label}", required=False,
                widget=forms.ClearableFileInput(attrs={
                    "accept": IMAGE_UPLOAD_ACCEPT, "data-draft-photo": token_field,
                    "data-max-bytes": IMAGE_UPLOAD_MAX_BYTES,
                }),
            )

    def correction_values(self, prefix, names):
        return {
            name: self.cleaned_data[f"{prefix}_{name}"]
            for name in names
            if f"{prefix}_{name}" in self.changed_data
        }

    @transaction.atomic
    def save(self, reviewer):
        user = User.objects.select_for_update().get(pk=self.case.user_id)
        case = get_object_or_404(type(self.case), pk=self.case.pk, user=user)
        if case.updated_at.isoformat() != self.cleaned_data["version"]:
            raise forms.ValidationError("نسخهٔ پرونده تغییر کرده است. صفحه را تازه و دوباره بررسی کنید.")
        ticket = self.cleaned_data["ticket"]
        if not user.tickets.filter(pk=ticket.pk, messages__isnull=False).exists():
            raise forms.ValidationError("مکاتبهٔ پشتیبانی باید متعلق به همین کاربر باشد.")

        payloads = {prefix: self.correction_values(prefix, names) for prefix, _, names in self.groups}
        if "user_full_name" in self.changed_data:
            payloads["user"].update(name_parts(self.cleaned_data["user_full_name"], user, required=False))
        uploads = {kind: self.cleaned_data[f"file_{kind}"] for kind in self.uploads if self.cleaned_data[f"file_{kind}"]}
        tokens = {kind: self.cleaned_data[f"upload_{kind}"] for kind in self.uploads if self.cleaned_data[f"upload_{kind}"]}
        draft_records = draft_photo_records(reviewer, "dossier").filter(pk__in=tokens.values()).in_bulk() if tokens else {}
        if len(draft_records) != len(tokens):
            raise forms.ValidationError("مهلت یکی از تصاویر پایان یافته است. تصویر را دوباره انتخاب کنید.")
        for kind, token in tokens.items():
            photo = draft_records[token]
            uploads[kind] = ContentFile(bytes(photo.content), name=photo.name)
        id_type_changed = not self.driver and case.id_type != self.cleaned_data["id_type"]
        if id_type_changed and set(uploads) != set(self.uploads):
            raise forms.ValidationError("برای تغییر نوع مدرک، تصویر مدرک و سلفی جدید را بارگذاری کنید.")
        if not any(payloads.values()) and not self.cleaned_data.get("reopen") and not uploads:
            raise forms.ValidationError("برای ثبت اصلاح، دست‌کم یک تغییر وارد کنید.")

        identity_changed = "national_id" in payloads["user"] or bool(
            {"national_id", "license_number"} & payloads.get("profile", {}).keys()
        )
        reopen = bool(
            self.cleaned_data.get("reopen")
            or ((uploads or identity_changed) and case.status in ("approved", "rejected"))
        )
        try:
            uploads = {kind: validate_image_upload(file) for kind, file in uploads.items()}
            if payloads["user"]:
                serializer = UserSerializer(user, data=payloads["user"], partial=True)
                serializer.is_valid(raise_exception=True)
                serializer.save()
            if self.driver:
                self.save_driver(case, user, payloads)
                if reopen or case.status == "approved":
                    validate_driver_dossier_details(user, case)
                    validate_driver_national_id_claim(case)
            elif case.status in ("pending", "approved") and not owner_identity_fields_complete(user):
                raise forms.ValidationError("نام، کد ملی و کد پستی پرونده باید کامل باشند.")
        except SerializerError as error:
            errors = error.detail
            raise forms.ValidationError(list(errors.values()) if isinstance(errors, dict) else errors) from error

        if reopen and not self.driver and (
            (set(case.files.values_list("slot", flat=True)) | uploads.keys()) != set(self.uploads)
            or not owner_identity_fields_complete(user)
        ):
            raise forms.ValidationError("اطلاعات هویتی و هر دو تصویر باید تکمیل شده باشند.")
        if uploads:
            self.replace_documents(case, user, uploads)
        if draft_records:
            draft_photo_records(reviewer, "dossier").filter(pk__in=draft_records).delete()
        if id_type_changed:
            case.id_type = self.cleaned_data["id_type"]
        if reopen:
            if isinstance(case, OwnerIdentity):
                case.status = "pending"
                case.submitted_at = timezone.now()
                case.note = ""
            else:
                case.status = "submitted"
                case.review_note = ""
                case.reviewed_by = None
                user.verified = False
                user.save(update_fields=["verified"])
            case.first_seen_at = case.first_seen_at or timezone.now()
        elif not self.driver and case.status == "missing" and case.files.count() == 2 and owner_identity_fields_complete(user):
            case.status = "pending"
            case.submitted_at = timezone.now()
        if self.driver and case.status == "submitted":
            case.submitted_at = timezone.now()
        case.save()
        audit(reviewer, "dossier.correct", case, {
            "role": user.role, "ticket": ticket.pk, "reason": self.cleaned_data["reason"],
            "fields": [f"{group}.{field}" for group, values in payloads.items() for field in values]
            + (["id_type"] if id_type_changed else []),
            "replaced_documents": list(uploads),
            "reopened": reopen,
        })

    def replace_documents(self, case, user, uploads):
        for kind, file in uploads.items():
            if self.driver:
                documents = DriverCredential.objects
                lookup = {"driver": user, "kind": kind}
                defaults = {"file": file, "original_name": file.name[:180], "status": "pending", "note": ""}
            else:
                documents = OwnerKycFile.objects
                lookup = {"identity": case, "slot": kind}
                defaults = {"file": file}
            old = documents.filter(**lookup).first()
            doc, _ = documents.update_or_create(**lookup, defaults=defaults)
            if old and old.file.name != doc.file.name:
                transaction.on_commit(lambda file=old.file: file.delete(save=False))

    def save_driver(self, case, user, payloads):
        profile_changes = payloads["profile"]
        if profile_changes:
            serializer = ProfileSerializer(case, data=profile_changes, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            if "national_id" in profile_changes and case.status == "submitted":
                validate_driver_national_id_claim(case)
        vehicle = getattr(user, "vehicle", None)
        if vehicle:
            values = payloads["vehicle"]
            if "license_number" in profile_changes and case.license_number:
                values["license_number"] = case.license_number
            if values:
                serializer = VehicleSerializer(vehicle, data=values, partial=True)
                serializer.is_valid(raise_exception=True)
                serializer.save()
