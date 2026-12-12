from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import UserChangeForm
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Case, CharField, Q, Value, When
from django.http import Http404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters

from .driver_flow import normalize_phone
from .inspector_flow import unassign_open_inspections
from .models import (
    AdminPhoneLoginCode,
    DriverProfile,
    InspectorAccount,
    OwnerIdentity,
    PhoneLoginCode,
    Shipment,
    User,
)
from .services import audit, national_id_ok

DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
REVIEW_LABELS = {
    "approved": "تأیید شده",
    "pending": "در انتظار بررسی",
    "rejected": "نیازمند اصلاح",
    "incomplete": "تکمیل نشده",
}
ACCOUNT_OPERATIONS = {
    "phone": "تغییر شمارهٔ موبایل",
    "role": "تغییر نقش",
    "is_active": "تغییر وضعیت حساب",
}
REVIEW_REQUIRED = "اطلاعات حساب توسط مدیر اصلاح شد. پرونده نیازمند بررسی مجدد است."


class VerificationFilter(admin.SimpleListFilter):
    title = "وضعیت احراز"
    parameter_name = "verification"

    def lookups(self, request, model_admin):
        return REVIEW_LABELS.items()

    def queryset(self, request, queryset):
        if self.value() in REVIEW_LABELS:
            return queryset.filter(review_state=self.value())
        return queryset


class ProfileForm(UserChangeForm):
    capabilities = forms.JSONField(label="سطوح دسترسی", required=False)

    def clean_national_id(self):
        value = self.cleaned_data["national_id"].translate(DIGITS)
        if "national_id" in self.changed_data and value:
            if not national_id_ok(value):
                raise ValidationError("کد ملی معتبر وارد کنید.")
            if (
                User.objects.filter(national_id=value)
                .exclude(pk=self.instance.pk)
                .exists()
            ):
                raise ValidationError("این کد ملی قبلاً ثبت شده است.")
        return value

    def clean_postal_code(self):
        value = self.cleaned_data["postal_code"].translate(DIGITS)
        if (
            "postal_code" in self.changed_data
            and value
            and not (len(value) == 10 and value.isascii() and value.isdigit())
        ):
            raise ValidationError("کد پستی ۱۰ رقمی وارد کنید.")
        return value

    def clean_capabilities(self):
        return self.cleaned_data["capabilities"] or []

    def clean(self):
        data = super().clean()
        actor = self.actor
        if self.instance.pk == actor.pk:
            for field in ("is_staff", "is_superuser"):
                if field in data and not data[field]:
                    self.add_error(
                        field, "دسترسی مدیریت حساب خودتان را نمی‌توانید بردارید."
                    )
        return data


class AccountOperationForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    reason = forms.CharField(
        label="دلیل تغییر", max_length=500, widget=forms.Textarea(attrs={"rows": 3})
    )
    confirm = forms.BooleanField(label="ثبت این تغییر را تأیید می‌کنم.")

    def __init__(self, *args, target, operation, **kwargs):
        self.target = target
        self.operation = operation
        value = getattr(target, operation)
        super().__init__(
            *args,
            initial={"revision": target.session_revision, "value": value},
            **kwargs,
        )
        if operation == "phone":
            field = forms.CharField(
                label="شمارهٔ موبایل جدید",
                max_length=32,
                widget=forms.TextInput(attrs={"inputmode": "tel", "dir": "ltr"}),
            )
        elif operation == "role":
            field = forms.ChoiceField(label="نقش جدید", choices=User.Role.choices)
        else:
            field = forms.TypedChoiceField(
                label="وضعیت جدید",
                choices=[("True", "فعال"), ("False", "غیرفعال")],
                coerce=lambda value: value == "True",
            )
        self.fields["value"] = field
        self.order_fields(["revision", "value", "reason", "confirm"])

    def clean_value(self):
        value = self.cleaned_data["value"]
        if self.operation == "phone":
            value = value.translate(DIGITS)
            if any(
                char not in "+-().0123456789" and not char.isspace() for char in value
            ):
                raise ValidationError("شمارهٔ موبایل معتبر وارد کنید.")
            value = normalize_phone(value)
            User._meta.get_field("phone").clean(value, self.target)
            if User.objects.filter(phone=value).exclude(pk=self.target.pk).exists():
                raise ValidationError("این شمارهٔ موبایل قبلاً ثبت شده است.")
        if value == getattr(self.target, self.operation):
            raise ValidationError("مقدار جدید باید با مقدار فعلی متفاوت باشد.")
        return value

    def clean(self):
        data = super().clean()
        if "revision" in data and data["revision"] != self.target.session_revision:
            raise ValidationError(
                "حساب در این فاصله تغییر کرده است. صفحه را دوباره باز کنید."
            )
        return data


def reopen_identity_review(user, fields):
    if (
        user.role == User.Role.OWNER
        and {"first_name", "last_name", "national_id", "postal_code", "company"}
        & fields
    ):
        identity = getattr(user, "owner_identity", None)
        if identity and identity.status in (
            OwnerIdentity.Status.PENDING,
            OwnerIdentity.Status.APPROVED,
        ):
            identity.status = OwnerIdentity.Status.REJECTED
            identity.note = REVIEW_REQUIRED
            identity.save(update_fields=["status", "note", "updated_at"])
            return True
    if (
        user.role == User.Role.DRIVER
        and {"first_name", "last_name", "national_id"} & fields
    ):
        profile = getattr(user, "driver_profile", None)
        if profile and profile.status in ("submitted", "approved"):
            profile.status = "rejected"
            profile.review_note = REVIEW_REQUIRED
            profile.reviewed_by = None
            profile.save(
                update_fields=["status", "review_note", "reviewed_by", "updated_at"]
            )
            return True
    return False


class AlamutUserAdmin(UserAdmin):
    form = ProfileForm
    change_form_template = "admin/alamut_user_profile.html"
    list_display = (
        "display_name",
        "username",
        "phone",
        "role",
        "company",
        "verification_status",
        "is_active",
        "date_joined",
        "last_login",
    )
    list_display_links = ("display_name", "username")
    list_filter = ("role", "is_active", VerificationFilter)
    search_fields = ("first_name", "last_name", "username", "phone", "email", "company")
    search_help_text = "نام، نام کاربری، موبایل، ایمیل یا شرکت"
    list_per_page = 50
    ordering = ("-date_joined", "-pk")
    actions = None

    add_fieldsets = UserAdmin.add_fieldsets + (
        (
            "مشخصات همکاری",
            {
                "fields": (
                    "phone",
                    "first_name",
                    "last_name",
                    "role",
                    "company",
                    "verified",
                )
            },
        ),
    )
    profile_fieldsets = (
        (
            "مشخصات کاربر",
            {"fields": ("username", ("first_name", "last_name"), "email", "company")},
        ),
        (
            "وضعیت حساب",
            {
                "fields": (
                    "role",
                    "phone",
                    "is_active",
                    "verification_status",
                    "date_joined",
                    "last_login",
                )
            },
        ),
    )
    fieldsets = profile_fieldsets + (
        ("اطلاعات هویتی", {"fields": ("national_id", "postal_code")}),
        (
            "ورود و سطوح دسترسی",
            {
                "classes": ("collapse",),
                "description": "برای دسترسی فقط‌خواندنی اپراتور، مجوز مشاهدهٔ کاربر را مستقیم یا از طریق گروه بدهید.",
                "fields": (
                    "password",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                    "capabilities",
                ),
            },
        ),
    )
    readonly_fields = (
        "role",
        "phone",
        "is_active",
        "verification_status",
        "date_joined",
        "last_login",
    )

    def has_module_permission(self, request):
        return self.has_view_permission(request)

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser or (
            request.user.is_staff
            and request.user.role == User.Role.OPERATOR
            and request.user.has_perm("logistics.view_user")
        )

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        form.actor = request.user
        return form

    def get_fieldsets(self, request, obj=None):
        if obj is not None and not self.has_change_permission(request, obj):
            return self.profile_fieldsets
        return super().get_fieldsets(request, obj)

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields if obj else ()

    def lookup_allowed(self, lookup, value, request=None):
        if (
            request is not None
            and not request.user.is_superuser
            and lookup
            not in {
                "role__exact",
                "is_active__exact",
                "verification",
            }
        ):
            return False
        return super().lookup_allowed(lookup, value, request)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        route_name = getattr(request.resolver_match, "url_name", None)
        if route_name == "logistics_user_change" and request.method == "POST":
            return queryset.select_for_update()
        if route_name != "logistics_user_changelist":
            return queryset
        owner = Q(role=User.Role.OWNER)
        driver = Q(role=User.Role.DRIVER)
        return queryset.annotate(
            review_state=Case(
                When(
                    owner & Q(owner_identity__status=OwnerIdentity.Status.APPROVED)
                    | driver & Q(driver_profile__status="approved", verified=True)
                    | Q(
                        role__in=(User.Role.INSPECTOR, User.Role.OPERATOR),
                        verified=True,
                    ),
                    then=Value("approved"),
                ),
                When(
                    owner & Q(owner_identity__status=OwnerIdentity.Status.PENDING)
                    | driver & Q(driver_profile__status="submitted"),
                    then=Value("pending"),
                ),
                When(
                    owner & Q(owner_identity__status=OwnerIdentity.Status.REJECTED)
                    | driver & Q(driver_profile__status="rejected"),
                    then=Value("rejected"),
                ),
                default=Value("incomplete"),
                output_field=CharField(),
            )
        )

    def get_search_results(self, request, queryset, search_term):
        term = search_term.translate(DIGITS).strip()
        results, distinct = super().get_search_results(request, queryset, term)
        if term and all(char in "+-() .0123456789" or char.isspace() for char in term):
            phone = normalize_phone(term)
            if len(phone) == 11 and phone.startswith("09"):
                results |= queryset.filter(phone=phone)
        return results, distinct

    @admin.display(description="نام", ordering="first_name")
    def display_name(self, user):
        return user.get_full_name() or "—"

    @admin.display(description="وضعیت احراز")
    def verification_status(self, user):
        state = getattr(user, "review_state", None)
        if state is not None:
            return REVIEW_LABELS[state]
        if user.role == User.Role.OWNER:
            identity = getattr(user, "owner_identity", None)
            return (
                identity.get_status_display()
                if identity
                else REVIEW_LABELS["incomplete"]
            )
        if user.role == User.Role.DRIVER:
            profile = getattr(user, "driver_profile", None)
            if profile and (profile.status != "approved" or user.verified):
                return profile.get_status_display()
            return REVIEW_LABELS["incomplete"]
        return REVIEW_LABELS["approved" if user.verified else "incomplete"]

    def render_change_form(self, request, context, **kwargs):
        user = context.get("original")
        if user is not None:
            context["dossier_link"] = self.dossier_link(request, user)
            if self.has_change_permission(request, user):
                context["account_operations"] = [
                    (
                        label,
                        reverse(
                            "admin:logistics_user_account_operation",
                            args=[user.pk, field],
                        ),
                    )
                    for field, label in ACCOUNT_OPERATIONS.items()
                    if self.can_operate(request, user, field)
                ]
        return super().render_change_form(request, context, **kwargs)

    def dossier_link(self, request, user):
        if user.role == User.Role.OWNER:
            identity = getattr(user, "owner_identity", None)
            if identity and (
                request.user.is_superuser or "verification" in request.user.capabilities
            ):
                return (
                    "پروندهٔ احراز صاحب بار",
                    reverse("admin:logistics_owneridentity_change", args=[identity.pk]),
                )
        if user.role == User.Role.DRIVER:
            profile = getattr(user, "driver_profile", None)
            if profile and (
                request.user.is_superuser or "verification" in request.user.capabilities
            ):
                return (
                    "پرونده و مدارک راننده",
                    reverse("admin:logistics_driverprofile_change", args=[profile.pk]),
                )
        if user.role == User.Role.INSPECTOR and (
            request.user.is_superuser or "dispatch" in request.user.capabilities
        ):
            return (
                "سوابق بازرسی متصدی",
                reverse(
                    "admin:logistics_inspection_changelist",
                    query={"inspector__id__exact": user.pk},
                ),
            )
        return None

    def save_model(self, request, obj, form, change):
        if not change:
            super().save_model(request, obj, form, change)
            if obj.role == User.Role.DRIVER:
                DriverProfile.objects.get_or_create(user=obj)
            if obj.role == User.Role.INSPECTOR:
                InspectorAccount.objects.get_or_create(user=obj)
            audit(request.user, "user.admin.create", obj)
            return
        fields = set(form.changed_data)
        if not fields:
            return
        if reopen_identity_review(obj, fields):
            obj.verified = False
            fields.add("verified")
            messages.warning(request, REVIEW_REQUIRED)
        update_fields = fields & {field.name for field in obj._meta.concrete_fields}
        if update_fields:
            obj.save(update_fields=sorted(update_fields))
        audit(request.user, "user.admin.profile", obj, {"fields": sorted(fields)})

    def get_urls(self):
        return [
            path(
                "<int:object_id>/account/<str:operation>/",
                self.admin_site.admin_view(self.account_operation),
                name="logistics_user_account_operation",
            ),
        ] + super().get_urls()

    def can_operate(self, request, user, operation):
        if operation == "phone":
            return True
        if operation == "role":
            return not (user.is_staff or user.is_superuser)
        return user.pk != request.user.pk and not user.is_superuser

    @method_decorator(sensitive_post_parameters("value", "reason"))
    def account_operation(self, request, object_id, operation):
        if not self.has_change_permission(request):
            raise PermissionDenied
        if operation not in ACCOUNT_OPERATIONS:
            raise Http404
        with transaction.atomic():
            users = (
                User.objects.select_for_update()
                if request.method == "POST"
                else User.objects
            )
            user = users.filter(pk=object_id).first()
            if user is None:
                raise Http404
            if not self.can_operate(request, user, operation):
                raise PermissionDenied
            form = AccountOperationForm(
                request.POST if request.method == "POST" else None,
                target=user,
                operation=operation,
            )
            if form.is_valid():
                try:
                    self.apply_account_operation(
                        request, user, operation, form.cleaned_data
                    )
                except ValidationError as error:
                    form.add_error("value", error)
                except IntegrityError:
                    if (
                        operation != "phone"
                        or not User.objects.filter(phone=form.cleaned_data["value"])
                        .exclude(pk=user.pk)
                        .exists()
                    ):
                        raise
                    form.add_error("value", "این شمارهٔ موبایل قبلاً ثبت شده است.")
                else:
                    messages.success(request, "تغییر حساب ثبت شد.")
                    return redirect("admin:logistics_user_change", user.pk)
        request.current_app = self.admin_site.name
        return TemplateResponse(
            request,
            "admin/alamut_user_account_operation.html",
            {
                **self.admin_site.each_context(request),
                "title": ACCOUNT_OPERATIONS[operation],
                "target": user,
                "opts": self.opts,
                "form": form,
            },
        )

    @transaction.atomic
    def apply_account_operation(self, request, user, operation, data):
        value = data["value"]
        previous = getattr(user, operation)
        update_fields = [operation, "session_revision"]
        if operation == "role":
            has_open_work = (
                Shipment.objects.filter(
                    Q(owner=user) | Q(driver=user) | Q(inspector=user)
                )
                .exclude(
                    status__in=(Shipment.Status.COMPLETED, Shipment.Status.CANCELLED)
                )
                .exists()
            )
            if has_open_work:
                raise ValidationError(
                    "پیش از تغییر نقش، محموله‌های باز این حساب را تعیین تکلیف کنید."
                )
            user.capabilities = []
            user.verified = False
            update_fields += ["capabilities", "verified"]
        user.session_revision += 1
        setattr(user, operation, value)
        user.save(update_fields=update_fields)

        now = timezone.now()
        phones = (previous, value) if operation == "phone" else (user.phone,)
        for records in (PhoneLoginCode, AdminPhoneLoginCode):
            records.objects.filter(phone__in=phones, expires_at__gt=now).update(
                expires_at=now
            )
        if operation == "role":
            user.groups.clear()
            user.user_permissions.clear()
            if user.role == User.Role.DRIVER:
                DriverProfile.objects.get_or_create(user=user)
            if user.role == User.Role.INSPECTOR:
                InspectorAccount.objects.get_or_create(user=user)
            reopen_identity_review(user, {"first_name"})
        elif (
            operation == "is_active" and not value and user.role == User.Role.INSPECTOR
        ):
            unassign_open_inspections(user)

        self.log_change(
            request, user, f"{ACCOUNT_OPERATIONS[operation]} · دلیل: {data['reason']}"
        )
        audit(
            request.user,
            "user.admin.account",
            user,
            {
                "fields": [
                    field for field in update_fields if field != "session_revision"
                ],
            },
        )
