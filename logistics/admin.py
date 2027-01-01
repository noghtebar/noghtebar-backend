from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import DateTimeField, F, Value
from django.db.models.functions import Coalesce, Concat, NullIf, Trim
from django.http import FileResponse, Http404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.views.decorators.http import require_safe
from django.utils import timezone
from django.utils.html import format_html
from .admin_localization import (
    LocalizedAdminColumns, SPEC_FIELDS, admin_time, quantity_label, shipment_status_label,
    vehicle_capacity_label, vehicle_specs,
)
from .admin_vehicle import EDITABLE_SPECS, VehicleAdminForm, localize_vehicle_fields
from .admin_site import OPERATION_MODELS, call_api, operation_url, review_payload
from .dossier_admin import DossierCorrectionForm
from .input_validation import normalize_digits
from .vehicle_matching import VEHICLE_REGISTRATION, VEHICLE_STANDARDS, registered_specs, vehicle_standard
from rest_framework.exceptions import ValidationError as ReviewValidationError
from .operations import IDENTITY_PAIRS, required_credentials, driver_position, review_single_credential
from .services import audit, mark_dossier_seen
from .user_admin import AlamutUserAdmin
from .verification_order import DRIVER_CASE_TIME, dossier_order
from .models import *


class CapabilityAdmin(LocalizedAdminColumns, admin.ModelAdmin):
    capability = None

    def get_ordering(self, request):
        ordering = super().get_ordering(request)
        if ordering:
            return ordering
        dated_fields = {
            field.name for field in self.model._meta.fields if isinstance(field, DateTimeField)
        }
        for field in ("observed_at", "uploaded_at", "created_at", "updated_at"):
            if field in dated_fields:
                return F(field).desc(nulls_last=True), "-pk"
        return ordering

    def allowed(self, request):
        return request.user.is_superuser or (
            request.user.is_staff
            and request.user.role == "operator"
            and self.capability in request.user.capabilities
        )

    def has_module_permission(self, request):
        return self.allowed(request)

    def has_view_permission(self, request, obj=None):
        return self.allowed(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        return [
            field.name
            for field in self.model._meta.fields
            if not field.auto_created and field.name not in (self.exclude or ())
        ]

    def render_change_form(self, request, context, **kwargs):
        record = context.get("original")
        if record and request.user.role == "operator" and self.model._meta.model_name in OPERATION_MODELS:
            context["operation_url"] = operation_url(self.model._meta.model_name, record.pk)
        return super().render_change_form(request, context, **kwargs)


class DossierAdmin(CapabilityAdmin):
    capability = "verification"
    list_display = ("person_name", "status", "case_time")
    list_filter = ("status",)
    list_select_related = ("user",)
    list_per_page = 50
    sortable_by = ()
    pending_status = OwnerIdentity.Status.PENDING
    case_time_expression = DRIVER_CASE_TIME

    def get_ordering(self, request):
        return dossier_order(self.pending_status, self.case_time_expression)

    @admin.display(description="نام و نام خانوادگی")
    def person_name(self, case):
        return str(case.user)

    def submission_time(self, case):
        return case.submitted_at or case.updated_at

    @admin.display(description="زمان پرونده")
    def case_time(self, case):
        return admin_time(self.submission_time(case))

    @property
    def photo_url_name(self):
        return f"{self.model._meta.app_label}_{self.model._meta.model_name}_photo"

    @property
    def correction_url_name(self):
        return f"{self.model._meta.app_label}_{self.model._meta.model_name}_correct"

    def correction_url(self, case):
        return reverse(f"admin:{self.correction_url_name}", args=[case.pk])

    def get_urls(self):
        return [
            path("<int:object_id>/correct/", self.admin_site.admin_view(self.correct), name=self.correction_url_name),
            path("<int:object_id>/profile-photo/", self.admin_site.admin_view(require_safe(self.profile_photo)), name=self.photo_url_name),
        ] + super().get_urls()

    def correct(self, request, object_id):
        if not self.has_view_permission(request):
            raise PermissionDenied
        case = self.get_object(request, str(object_id))
        if case is None:
            raise Http404
        case = mark_dossier_seen(request.user, case)
        change_url = reverse(
            f"admin:{self.model._meta.app_label}_{self.model._meta.model_name}_change",
            args=[case.pk],
        )
        form = DossierCorrectionForm(
            case, request.POST if request.method == "POST" else None, request.FILES,
        )
        field = request.GET.get("field")
        if request.method == "GET" and field in form.fields and not form.fields[field].widget.is_hidden:
            form.fields[field].widget.attrs["autofocus"] = True
        if request.method == "POST" and form.is_valid():
            try:
                form.save(request.user)
            except ValidationError as error:
                form.add_error(None, error)
            else:
                messages.success(request, "اصلاح پرونده با ارجاع به مکاتبهٔ پشتیبانی ثبت شد.")
                return redirect(change_url)
        return TemplateResponse(request, "admin/alamut_dossier_correction.html", {
            **self.admin_site.each_context(request),
            "title": f"اصلاح پروندهٔ {case.user}",
            "change_url": change_url,
            "opts": self.model._meta,
            "form": form,
            "support_threads": [
                (ticket, operation_url("ticket", ticket.pk))
                for ticket in form.fields["ticket"].queryset[:10]
            ],
        })

    def profile_photo_url(self, case):
        return reverse(f"admin:{self.photo_url_name}", args=[case.pk]) if case.user.profile_photo else ""

    def profile_photo(self, request, object_id):
        if not self.has_view_permission(request):
            raise PermissionDenied
        case = self.get_object(request, str(object_id))
        if case:
            case = mark_dossier_seen(request.user, case)
        photo = case.user.profile_photo if case else None
        if not photo:
            raise Http404
        mime_type = {
            "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
        }.get(photo.name.rsplit(".", 1)[-1].lower())
        try:
            return FileResponse(
                photo.open("rb"),
                as_attachment=not mime_type or request.GET.get("download") == "1",
                content_type=mime_type or "application/octet-stream",
            )
        except FileNotFoundError as error:
            raise Http404 from error


@admin.register(DriverProfile)
class DriverProfileAdmin(DossierAdmin):
    list_select_related = ("user", "reviewed_by")
    pending_status = "submitted"
    case_time_expression = DRIVER_CASE_TIME
    search_fields = (
        "user__first_name",
        "user__last_name",
        "user__phone",
        "user__username",
        "national_id",
    )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        profile = self.get_object(request, object_id)
        if profile is None:
            return super().change_view(request, object_id, form_url, extra_context)
        if not self.has_view_permission(request, profile):
            raise PermissionDenied
        if request.method == "GET":
            profile = mark_dossier_seen(request.user, profile)

        form = request.POST
        if request.method == "POST":
            result = call_api(
                request.user,
                f"/api/drivers/{profile.user_id}/review/",
                {**review_payload(form), "submission": form.get("submission", "")},
            )
            if result.status_code < 400:
                messages.success(
                    request, "نتیجهٔ بررسی پرونده ثبت شد و به راننده اطلاع داده شد."
                )
                return redirect("admin:logistics_driverprofile_change", profile.pk)
            errors = (
                result.data
                if isinstance(result.data, list)
                else [result.data.get("detail")]
            )
            for error in filter(None, errors):
                messages.error(request, error)
            if not any(errors):
                messages.error(
                    request,
                    "نتیجهٔ بررسی ثبت نشد. صفحه را تازه و پرونده را دوباره بررسی کنید.",
                )
            profile.refresh_from_db()
            if profile.submitted_at and form.get("submission") != profile.submitted_at.isoformat():
                form = {}

        driver = profile.user
        vehicle = getattr(driver, "vehicle", None)
        uploaded = {document.kind: document for document in driver.credentials.all()}
        required = required_credentials(profile)
        identity_kinds = set().union(*IDENTITY_PAIRS)
        document_groups = (
            {"id": "identity", "title": "مدارک احراز هویت", "items": []},
            {"id": "driving", "title": "مدارک رانندگی و خودرو", "items": []},
        )
        for kind, label in DriverCredential.KINDS:
            document = uploaded.get(kind)
            if not document and kind not in required:
                continue
            group = document_groups[0 if kind in identity_kinds else 1]
            group["items"].append({
                "kind": kind,
                "label": label,
                "required": kind in required,
                "file": document,
                "decision": form.get(f"document_{document.pk}") if document else "",
                "reason": form.get(f"reason_{document.pk}", "") if document else "",
            })
        return TemplateResponse(
            request,
            "admin/alamut_driver_review.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "title": str(profile),
                "profile": profile,
                "driver": driver,
                "vehicle": vehicle,
                "vehicle_standard": vehicle_standard(vehicle.tractor_type, vehicle.trailer_type) if vehicle else None,
                "vehicle_specs": list(vehicle_specs(vehicle.specs)) if vehicle else [],
                "document_groups": document_groups,
                "profile_photo_url": self.profile_photo_url(profile),
                "correction_url": self.correction_url(profile),
                "can_review": profile.status == "submitted",
                "submission": profile.submitted_at.isoformat() if profile.submitted_at else "",
                "decision": form.get("status", ""),
                "note": form.get("note", ""),
                **(extra_context or {}),
            },
        )


@admin.register(DriverCredential)
class DriverCredentialAdmin(CapabilityAdmin):
    capability = "verification"
    list_display = ("kind", "driver", "status", "uploaded_at")
    list_filter = ("kind", "status")
    list_select_related = ("driver",)
    search_fields = ("driver__first_name", "driver__last_name", "driver__phone")

    def has_module_permission(self, request):
        return False

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        return redirect("admin:logistics_driverprofile_changelist")

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        credential = self.get_object(request, object_id)
        if credential is None:
            return super().change_view(request, object_id, form_url, extra_context)
        profile = getattr(credential.driver, "driver_profile", None)
        note = ""
        if request.method == "POST":
            note = request.POST.get("note", "")
            try:
                review_single_credential(
                    request.user, credential, request.POST.get("status"), note,
                    request.POST.get("submission", ""),
                )
            except ReviewValidationError as error:
                for detail in error.detail:
                    messages.error(request, detail)
                if profile:
                    profile.refresh_from_db()
                credential.refresh_from_db()
            else:
                messages.success(request, "نتیجهٔ بررسی مدرک ثبت شد.")
                return redirect("admin:logistics_drivercredential_change", credential.pk)
        return TemplateResponse(
            request, "admin/alamut_credential_review.html", {
                **self.admin_site.each_context(request),
                "title": credential.get_kind_display(),
                "opts": self.model._meta,
                "credential": credential,
                "profile": profile,
                "can_review": bool(profile and profile.status == "submitted"),
                "submission": profile.submitted_at.isoformat() if profile and profile.submitted_at else "",
                "note": note if request.method == "POST" else credential.note,
                **(extra_context or {}),
            }
        )


@admin.register(OperationalAlert)
class OperationalAlertAdmin(CapabilityAdmin):
    capability = "monitoring"
    list_display = ("kind", "severity", "shipment", "is_resolved", "created_at")
    list_select_related = ("shipment",)
    search_fields = ("message", "shipment__code")


@admin.register(LocationPing)
class LocationPingAdmin(CapabilityAdmin):
    capability = "monitoring"
    list_display = ("driver", "shipment", "observed_at", "accuracy")
    list_select_related = ("driver", "shipment")
    search_fields = ("driver__first_name", "driver__last_name", "shipment__code")
    change_list_template = "admin/alamut_location_list.html"
    change_form_template = "admin/alamut_location_detail.html"

    def render_change_form(self, request, context, **kwargs):
        context["map_points"] = [driver_position(context["original"])]
        return super().render_change_form(request, context, **kwargs)


@admin.register(Document)
class ShipmentDocumentAdmin(CapabilityAdmin):
    capability = "dispatch"
    list_display = ("name", "shipment", "uploaded_by", "created_at")
    list_select_related = ("shipment", "uploaded_by")
    search_fields = ("name", "shipment__code")
    exclude = ("file",)

    def get_readonly_fields(self, request, obj=None):
        return [*super().get_readonly_fields(request, obj), "download"]

    @admin.display(description="فایل سند")
    def download(self, obj):
        return format_html(
            '<a href="{}">دانلود فایل سند</a>',
            reverse("shipment-document-download", args=[obj.pk]),
        )


admin.site.register(User, AlamutUserAdmin)


@admin.register(Vehicle)
class VehicleAdmin(CapabilityAdmin):
    capability = "dispatch"
    form = VehicleAdminForm
    change_form_template = "admin/alamut_vehicle_change.html"
    list_per_page = 50
    list_display = ("plate", "driver", "tractor_type", "trailer_type", "registered_capacity", "available")
    list_select_related = ("driver",)
    readonly_fields = ("standard_vehicle_limits", "legacy_ground_height")
    fieldsets = (
        ("راننده و شناسه‌های خودرو", {"fields": ("driver", "plate", "license_number", "smart_card_number", "available")}),
        ("کشنده، گاری و ظرفیت", {"fields": ("tractor_type", "trailer_type", "capacity", "standard_vehicle_limits")}),
        ("مشخصات اتاق و بارگیر", {"fields": (
            "spec_length", "spec_width", "spec_roomHeight", "spec_edgeHeight",
            "spec_weight", "spec_floor", "spec_feature", "legacy_ground_height",
        ), "classes": ("alamut-vehicle-specs",)}),
    )

    @admin.display(description="ظرفیت ثبت‌شده", ordering="capacity")
    def registered_capacity(self, vehicle):
        return vehicle_capacity_label(vehicle.capacity)

    @admin.display(description="حدهای استاندارد این ترکیب")
    def standard_vehicle_limits(self, vehicle):
        standard = vehicle_standard(vehicle.tractor_type, vehicle.trailer_type) or {}
        limits = []
        if standard:
            limits.append("تا " + quantity_label(standard["capacityTons"], "تن"))
        for key, label in (("lengthCm", "طول"), ("widthCm", "عرض"), ("heightCm", "ارتفاع")):
            if standard.get(key) is not None:
                limits.append(label + " تا " + quantity_label(standard[key] / 100, "متر"))
        return format_html('<span data-vehicle-standard>{}</span>', "، ".join(limits) or "—")

    @admin.display(description="ارتفاع ثبت‌شده از کف زمین")
    def legacy_ground_height(self, vehicle):
        value = registered_specs(vehicle.specs).get("groundHeight")
        if value is None or value == "":
            return "—"
        unit = "سانتی‌متر" if vehicle.trailer_type == "lowboy" else "متر"
        return quantity_label(value, unit)

    def has_change_permission(self, request, obj=None):
        return self.allowed(request)

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields

    def render_change_form(self, request, context, **kwargs):
        form = context["adminform"].form
        spec_labels = dict(vehicle_specs(form.original_specs))
        context["vehicle_editor"] = {
            "registration": VEHICLE_REGISTRATION,
            "standards": VEHICLE_STANDARDS,
            "tractor": form.initial.get("tractor_type", ""),
            "trailer": form.initial.get("trailer_type", ""),
            "legacySpecs": {
                key: {"value": str(value), "label": spec_labels.get(SPEC_FIELDS[key][0], str(value))}
                for key, value in form.original_specs.items()
                if key in EDITABLE_SPECS
                and value not in (None, "")
            },
        }
        return super().render_change_form(request, context, **kwargs)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if form.changed_data:
            fields = {
                "specs" if field.startswith("spec_") else field
                for field in form.changed_data
            }
            if obj.specs != form.original_specs:
                fields.add("specs")
            audit(request.user, "vehicle.update", obj, {"fields": sorted(fields)})


@admin.register(Inspection)
class InspectionAdmin(CapabilityAdmin):
    capability = "dispatch"
    list_display = ("shipment", "inspector", "created_at", "decision")
    list_select_related = ("shipment", "inspector")
    search_fields = ("shipment__code", "shipment__title")
    list_filter = ("decision",)
    change_form_template = "admin/alamut_record_detail.html"

    def get_queryset(self, request):
        return super().get_queryset(request).filter(stage="loading")

    def render_change_form(self, request, context, **kwargs):
        report = context.get("original")
        if report and request.user.role == "operator":
            context["operation_url"] = operation_url("shipment", report.shipment_id)
        return super().render_change_form(request, context, **kwargs)


@admin.register(Shipment)
class ShipmentAdmin(CapabilityAdmin):
    capability = "dispatch"
    change_form_template = "admin/alamut_record_detail.html"
    list_display = (
        "title", "code", "registered_at", "shipment_status", "owner_name",
        "origin", "destination", "loading_date",
    )
    list_display_links = ("title", "code")
    list_filter = ("status", "created_at", "pickup_date", "urgency", "vehicle_type", "requires_inspector")
    list_select_related = ("owner",)
    list_per_page = 50
    ordering = ("-created_at", "-pk")
    search_fields = (
        "title", "code", "owner__first_name", "owner__last_name", "owner__phone",
        "owner__username", "origin", "destination",
    )
    search_help_text = "عنوان بار، کد رهگیری، نام یا شمارهٔ صاحب بار، مبدأ یا مقصد"

    @admin.display(description="زمان ثبت", ordering="created_at")
    def registered_at(self, shipment):
        return admin_time(shipment.created_at)

    @admin.display(description="تاریخ بارگیری", ordering="pickup_date")
    def loading_date(self, shipment):
        return admin_time(shipment.pickup_date)

    @admin.display(description="وضعیت بار", ordering="status")
    def shipment_status(self, shipment):
        return format_html(
            '<span class="alamut-status" data-status="{}">{}</span>',
            shipment.status, shipment_status_label(shipment),
        )

    @admin.display(
        description="صاحب بار",
        ordering=Coalesce(
            NullIf(Trim(Concat("owner__first_name", Value(" "), "owner__last_name")), Value("")),
            "owner__username",
        ),
    )
    def owner_name(self, shipment):
        return str(shipment.owner)

    def get_search_results(self, request, queryset, search_term):
        results, distinct = super().get_search_results(request, queryset, search_term)
        normalized_term = normalize_digits(search_term)
        if normalized_term != search_term:
            normalized, normalized_distinct = super().get_search_results(request, queryset, normalized_term)
            return results | normalized, distinct or normalized_distinct
        return results, distinct


for capability, models in {
    "dispatch": [
        Offer,
        ShipmentEvent,
        Incident,
    ],
    "finance": [Invoice, PaymentRecord],
    "monitoring": [Notification, AuditLog],
    "crm": [ContactRequest, CRMActivity],
}.items():
    for model in models:
        admin.site.register(
            model,
            type(
                model.__name__ + "ReadOnlyAdmin",
                (CapabilityAdmin,),
                {
                    "capability": capability,
                    "list_per_page": 50,
                    **({"change_form_template": "admin/alamut_record_detail.html"} if model._meta.model_name in OPERATION_MODELS else {}),
                },
            ),
        )

for model in [
    Ticket,
    TicketMessage,
    Complaint,
    ComplaintMessage,
    ComplaintPhoto,
    ShipmentRating,
    ShipmentMessage,
]:
    admin.site.register(
        model,
        type(
            model.__name__ + "ReadOnlyAdmin",
            (CapabilityAdmin,),
            {
                **({"change_form_template": "admin/alamut_record_detail.html"} if model is Ticket else {}),
                "allowed": lambda self, request: (
                    request.user.is_staff and request.user.role == "operator"
                )
            },
        ),
    )
admin.site.site_header = "مدیریت نقطه بار"
admin.site.site_title = "نقطه بار"


class EditableCapabilityAdmin(CapabilityAdmin):
    serializer_class = None

    def has_add_permission(self, request):
        return self.allowed(request)

    def has_change_permission(self, request, obj=None):
        return self.allowed(request)

    def get_readonly_fields(self, request, obj=None):
        return [
            field.name
            for field in self.model._meta.fields
            if not field.auto_created
            and (not field.editable or field.name in {"created_by", "completed_at"})
        ]

    def get_form(self, request, obj=None, **kwargs):
        base = super().get_form(request, obj, **kwargs)
        serializer_class = self.serializer_class

        class ValidatedForm(base):
            def clean(self):
                cleaned = super().clean()
                payload = {
                    key: value.pk if hasattr(value, "pk") else value
                    for key, value in cleaned.items()
                }
                serializer = serializer_class(
                    obj, data=payload, partial=bool(obj), context={"request": request}
                )
                if not serializer.is_valid():
                    raise ValidationError(str(serializer.errors))
                return cleaned

        return ValidatedForm

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        if (
            isinstance(obj, Article)
            and obj.status == "published"
            and not obj.published_at
        ):
            obj.published_at = timezone.now()
        if isinstance(obj, FollowUp):
            obj.completed_at = timezone.now() if obj.done else None
        super().save_model(request, obj, form, change)
        audit(
            request.user,
            self.model._meta.model_name + (".update" if change else ".create"),
            obj,
        )


from .operations import LeadSerializer, FollowUpSerializer
from .editorial import ArticleSerializer


@admin.register(Lead)
class LeadAdmin(EditableCapabilityAdmin):
    capability = "crm"
    change_form_template = "admin/alamut_record_detail.html"
    serializer_class = LeadSerializer
    list_display = ["name", "phone", "stage", "assigned_to", "updated_at"]
    list_filter = ["stage"]
    search_fields = ["name", "phone", "company"]


@admin.register(FollowUp)
class FollowUpAdmin(EditableCapabilityAdmin):
    capability = "crm"
    serializer_class = FollowUpSerializer
    list_display = ["title", "assigned_to", "due_at", "done"]
    list_filter = ["done"]


@admin.register(OutboundEmail)
class OutboundEmailAdmin(CapabilityAdmin):
    capability = "monitoring"
    list_display = [
        "identifier",
        "status",
        "attempts",
        "next_attempt",
        "last_error",
        "created_at",
    ]
    exclude = ["payload"]
    readonly_fields = [
        "status",
        "attempts",
        "next_attempt",
        "last_error",
        "created_at",
        "updated_at",
    ]

    def has_add_permission(self, request):
        return False

    @admin.display(description="شناسه", ordering="pk")
    def identifier(self, obj):
        return obj.pk


@admin.register(AccountSecurity)
class AccountSecurityAdmin(CapabilityAdmin):
    def allowed(self, request):
        return request.user.is_superuser

    def get_readonly_fields(self, request, obj=None):
        return ["user", "enabled", "updated_at"]

    list_display = ["user", "enabled", "updated_at"]
    exclude = ["secret", "pending_secret", "last_counter"]
    readonly_fields = ["user", "updated_at"]

    def has_add_permission(self, request):
        return False


@admin.register(Article)
class ArticleAdmin(EditableCapabilityAdmin):
    capability = "content"
    serializer_class = ArticleSerializer
    list_display = ["title", "category", "status", "on_home", "published_at"]
    list_filter = ["status", "on_home", "category"]
    search_fields = ["title", "summary"]
    prepopulated_fields = {"slug": ("title",)}


@admin.register(OwnerIdentity)
class OwnerIdentityAdmin(DossierAdmin):
    search_fields = ("user__first_name", "user__last_name", "user__phone", "user__username", "user__national_id")

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(request, {
            "title": "پروندهٔ صاحب بار را برای مشاهده انتخاب کنید",
            **(extra_context or {}),
        })

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        identity = self.get_object(request, object_id)
        if identity is None:
            return super().change_view(request, object_id, form_url, extra_context)
        if request.method == "GET":
            identity = mark_dossier_seen(request.user, identity)
        if request.method == "POST":
            payload = {key: request.POST.get(key, "") for key in ("status", "note", "submission")}
            if any(f"status_{slot}" in request.POST for slot in OwnerKycFile.Slot.values):
                payload["files"] = {
                    slot: {"status": request.POST.get(f"status_{slot}", ""), "note": request.POST.get(f"note_{slot}", "")}
                    for slot in OwnerKycFile.Slot.values
                }
            result = call_api(request.user, f"/api/owner-identity/{identity.pk}/review/", payload)
            if result.status_code < 400:
                messages.success(request, "نتیجهٔ بررسی ثبت شد و به صاحب بار اطلاع داده شد.")
                return redirect("admin:logistics_owneridentity_change", identity.pk)
            errors = result.data if isinstance(result.data, list) else result.data.values()
            for error in errors:
                messages.error(request, error)
            identity.refresh_from_db()

        from .serializers import OwnerIdentitySerializer

        files = {file.slot: file for file in identity.files.all()}
        document_label = identity.get_id_type_display()
        documents = (
            {"label": document_label, "slot": OwnerKycFile.Slot.DOCUMENT, "file": files.get(OwnerKycFile.Slot.DOCUMENT)},
            {"label": f"سلفی با {document_label}", "slot": OwnerKycFile.Slot.SELFIE, "file": files.get(OwnerKycFile.Slot.SELFIE)},
        )
        return TemplateResponse(request, "admin/alamut_owner_review.html", {
            **self.admin_site.each_context(request),
            **(extra_context or {}),
            "opts": self.model._meta,
            "title": f"پروندهٔ {identity.user}",
            "identity": identity,
            "owner": identity.user,
            "documents": documents,
            "profile_photo_url": self.profile_photo_url(identity),
            "correction_url": self.correction_url(identity),
            "can_review": identity.status == "pending" and len(files) == 2,
            "submission": OwnerIdentitySerializer(identity).data["updated_at"],
        })


@admin.register(OwnerKycFile)
class OwnerKycFileAdmin(CapabilityAdmin):
    capability = "verification"

    def has_module_permission(self, request):
        return False

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        return redirect("admin:logistics_owneridentity_changelist")

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        file = self.get_object(request, object_id)
        if file is None:
            return super().change_view(request, object_id, form_url, extra_context)
        return redirect("admin:logistics_owneridentity_change", file.identity_id)
