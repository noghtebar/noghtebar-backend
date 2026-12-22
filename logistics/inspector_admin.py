from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_http_methods, require_safe
from rest_framework.exceptions import ValidationError

from .input_validation import normalize_phone
from .inspector_flow import create_inspector, update_inspector
from .models import User


def can_manage_inspector_dossiers(user):
    return user.is_active and user.is_staff and (
        user.is_superuser
        or (user.role == User.Role.OPERATOR and "dispatch" in user.capabilities)
    )


class InspectorDossierForm(forms.Form):
    first_name = forms.CharField(label="نام", max_length=150)
    last_name = forms.CharField(label="نام خانوادگی", max_length=150)
    phone = forms.CharField(
        label="شمارهٔ همراه",
        max_length=32,
        widget=forms.TextInput(attrs={"dir": "ltr", "inputmode": "tel"}),
        help_text="متصدی با همین شماره در پنل خودش کد ورود می‌گیرد.",
    )
    notes = forms.CharField(
        label="یادداشت", max_length=500, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )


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
def inspector_dossier(request, site, inspector_id=None):
    if not can_manage_inspector_dossiers(request.user):
        raise PermissionDenied

    inspector = None
    initial = {}
    if inspector_id is not None:
        inspector = get_object_or_404(
            User.objects.select_related("inspector_account"),
            pk=inspector_id,
            role=User.Role.INSPECTOR,
            is_staff=False,
            is_superuser=False,
        )
        status = request.POST.get("account_status")
        if request.method == "POST" and status in ("activate", "deactivate"):
            update_inspector(request.user, inspector.pk, {"is_active": status == "activate"})
            messages.success(request, "وضعیت حساب متصدی ذخیره شد.")
            return redirect("admin:alamut_inspector_dossiers")

        initial = {
            field: getattr(inspector, field)
            for field in ("first_name", "last_name", "phone")
        }
        account = getattr(inspector, "inspector_account", None)
        initial["notes"] = account.notes if account else ""
    form = InspectorDossierForm(request.POST if request.method == "POST" else None, initial=initial)
    if form.is_valid():
        try:
            if inspector is None:
                create_inspector(request.user, form.cleaned_data)
            elif form.has_changed():
                changes = {field: form.cleaned_data[field] for field in form.changed_data}
                update_inspector(request.user, inspector.pk, changes)
        except ValidationError as error:
            for detail in error.detail:
                form.add_error(None, str(detail))
        except IntegrityError:
            phone = normalize_phone(form.cleaned_data["phone"])
            if not User.objects.filter(phone=phone).exclude(pk=inspector_id).exists():
                raise
            form.add_error("phone", "این شماره قبلاً ثبت شده است.")
        else:
            messages.success(request, "پروندهٔ متصدی ذخیره شد.")
            return redirect("admin:alamut_inspector_dossiers")

    return TemplateResponse(request, "admin/alamut_inspector_dossiers.html", {
        **site.each_context(request),
        "title": "ویرایش پروندهٔ متصدی" if inspector else "افزودن متصدی",
        "form": form,
        "inspector": inspector,
    })
