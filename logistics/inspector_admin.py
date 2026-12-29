import json

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_http_methods, require_safe
from rest_framework.exceptions import ValidationError

from .input_validation import normalize_phone
from .inspector_flow import create_inspector, update_inspector
from .models import User
from .name_forms import FullNameField, combine_posted_name, name_parts


def can_manage_inspector_dossiers(user):
    return user.is_active and user.is_staff and (
        user.is_superuser
        or (user.role == User.Role.OPERATOR and "dispatch" in user.capabilities)
    )


class InspectorPhoneForm(forms.Form):
    phone = forms.CharField(
        label="شمارهٔ همراه",
        max_length=32,
        widget=forms.TextInput(attrs={"dir": "ltr", "inputmode": "tel"}),
        help_text="متصدی با همین شماره در پنل خودش کد ورود می‌گیرد.",
    )


class InspectorDossierForm(forms.Form):
    full_name = FullNameField()
    notes = forms.CharField(
        label="یادداشت", max_length=500, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )

    def __init__(self, data=None, *args, inspector=None, **kwargs):
        super().__init__(combine_posted_name(data, user=inspector), *args, **kwargs)
        self.inspector = inspector

    def clean_full_name(self):
        return name_parts(self.cleaned_data["full_name"], self.inspector)


class InspectorDossierCreateForm(InspectorDossierForm, InspectorPhoneForm):
    field_order = ("full_name", "phone", "notes")


RELOAD_DOSSIER = "پرونده تغییر کرده است. صفحه را دوباره بارگذاری کنید و تغییرات خود را ثبت کنید."


class InspectorDossierEditForm(InspectorDossierForm):
    version = forms.CharField(widget=forms.HiddenInput, error_messages={"required": RELOAD_DOSSIER})

    def clean_version(self):
        if self.cleaned_data["version"] != self.initial["version"]:
            raise forms.ValidationError(RELOAD_DOSSIER)
        return self.cleaned_data["version"]


@require_safe
def inspector_dossiers(request, site):
    if not can_manage_inspector_dossiers(request.user):
        raise PermissionDenied
    people = User.objects.filter(
        role=User.Role.INSPECTOR, is_staff=False, is_superuser=False
    ).order_by("first_name", "last_name", "pk")
    search = request.GET.get("q", "").strip()
    if search:
        phone = normalize_phone(search)
        names = Q()
        for term in search.split():
            names &= Q(first_name__icontains=term) | Q(last_name__icontains=term)
        if phone:
            names |= Q(phone__icontains=phone)
        people = people.filter(names)
    return TemplateResponse(request, "admin/alamut_inspector_dossiers.html", {
        **site.each_context(request),
        "title": "پرونده‌های متصدی",
        "page": Paginator(people, 50).get_page(request.GET.get("page")),
        "search": search,
    })


@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def inspector_dossier(request, site, inspector_id=None):
    if not can_manage_inspector_dossiers(request.user):
        raise PermissionDenied

    data = request.POST if request.method == "POST" else None
    inspector = None
    phone_form = None
    changing_phone = False
    if inspector_id is None:
        form = InspectorDossierCreateForm(data)
    else:
        # Serialize the version check with the write, using the same parent lock as update_inspector.
        people = User.objects.select_for_update() if data is not None else User.objects.select_related("inspector_account")
        inspector = get_object_or_404(
            people,
            pk=inspector_id,
            role=User.Role.INSPECTOR,
            is_staff=False,
            is_superuser=False,
        )
        status = data.get("account_status") if data is not None else None
        if status in ("activate", "deactivate"):
            update_inspector(request.user, inspector.pk, {"is_active": status == "activate"})
            messages.success(request, "وضعیت حساب متصدی ذخیره شد.")
            return redirect("admin:alamut_inspector_dossiers")

        changing_phone = data is not None and data.get("change_phone") == "1"
        phone_form = InspectorPhoneForm(
            data if changing_phone else None, initial={"phone": inspector.phone}
        )
        account = getattr(inspector, "inspector_account", None)
        initial = {
            "full_name": inspector.get_full_name(),
            "notes": account.notes if account else "",
        }
        initial["version"] = salted_hmac(
            "inspector-dossier", json.dumps([inspector.pk, initial], sort_keys=True)
        ).hexdigest()
        form = InspectorDossierEditForm(None if changing_phone else data, initial=initial, inspector=inspector)

    submitted_form = phone_form if changing_phone else form
    if submitted_form.is_valid():
        try:
            if inspector is None:
                values = submitted_form.cleaned_data.copy()
                create_inspector(request.user, {**values.pop("full_name"), **values})
            elif submitted_form.has_changed():
                changes = {
                    field: submitted_form.cleaned_data[field]
                    for field in submitted_form.changed_data
                }
                changes.update(changes.pop("full_name", {}))
                update_inspector(request.user, inspector.pk, changes)
        except ValidationError as error:
            for detail in error.detail:
                submitted_form.add_error("phone" if changing_phone else None, str(detail))
        except IntegrityError:
            phone = normalize_phone(submitted_form.cleaned_data.get("phone"))
            if not phone or not User.objects.filter(phone=phone).exclude(pk=inspector_id).exists():
                raise
            submitted_form.add_error("phone", "این شماره قبلاً ثبت شده است.")
        else:
            message = "شمارهٔ ورود متصدی ذخیره شد." if changing_phone else "پروندهٔ متصدی ذخیره شد."
            messages.success(request, message)
            return redirect("admin:alamut_inspector_dossiers")

    return TemplateResponse(request, "admin/alamut_inspector_dossiers.html", {
        **site.each_context(request),
        "title": "ویرایش پروندهٔ متصدی" if inspector else "افزودن متصدی",
        "form": form,
        "phone_form": phone_form,
        "inspector": inspector,
    })
