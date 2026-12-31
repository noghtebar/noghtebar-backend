import json
from functools import partial
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import authenticate
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Min, Prefetch, Q
from django.utils import timezone
from django.utils.html import format_html
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, resolve, reverse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from rest_framework.exceptions import APIException
from rest_framework.test import APIRequestFactory, force_authenticate

from .input_validation import (
    AUTHENTICATOR_CODE_LENGTH,
    AUTHENTICATOR_INPUT_PATTERN,
    SMS_CODE_LENGTH,
    normalize_phone,
)
from .vehicle_matching import vehicle_standard
from .verification_order import DRIVER_CASE_TIME, dossier_order
from .models import (
    AuditLog,
    AccountSecurity,
    AuditLog,
    DriverProfile,
    Incident,
    Invoice,
    Lead,
    Notification,
    RealtimeEvent,
    Offer,
    Shipment,
    Ticket,
    User,
)
from .inspector_flow import can_assign_inspector, can_review_inspection, inspection_review_rows
from .inspector_admin import can_manage_inspector_dossiers, inspector_dossier, inspector_dossiers
from .realtime import notify_one
from .services import TRANSITIONS, audit


OPERATION_MODELS = {
    "shipment": (Shipment, "dispatch"),
    "incident": (Incident, "dispatch"),
    "invoice": (Invoice, "finance"),
    "lead": (Lead, "crm"),
    "ticket": (Ticket, None),
}
OPERATION_ACTIONS = {
    "shipment": {"transition", "assign", "assign_inspector", "replace", "inspection_decision", "waybill_issue", "waybill_photo", "operator_price"},
    "incident": {"resolve"},
    "invoice": {"payment"},
    "lead": {"activity"},
    "ticket": {"reply", "close"},
}


def can_log_in_to_admin(user):
    return (
        user is not None and user.is_active and user.is_staff
        and (user.role == User.Role.OPERATOR or user.is_superuser)
    )


def operation_url(model_name, pk):
    return reverse("admin:alamut_operations") + "?" + urlencode({
        "section": model_name, "record": pk,
    })


def operations_for(queryset, selected, limit=50):
    return queryset.filter(pk=selected.pk) if selected is not None else queryset[:limit]


def inspection_reports(shipment, report_id=None):
    reports = shipment.current_inspections.select_related("inspector").prefetch_related("photos")
    if report_id is not None:
        reports = reports.filter(pk=report_id)
    reports = list(reports)
    audit_entries = AuditLog.objects.filter(object_id__in=[str(report.pk) for report in reports]).filter(
        Q(action="inspection.decision") | Q(action="inspection.report", detail__finalize=True),
    ).order_by().values_list("action", "object_id").distinct()
    submitted = set()
    decided = set()
    for action, object_id in audit_entries:
        (decided if action == "inspection.decision" else submitted).add(object_id)
    return [
        (report, can_review_inspection(report, shipment, str(report.pk) in decided))
        for report in reports
        if report.decision != "pending" or str(report.pk) in submitted
    ]


class OperatorLoginForm(AdminAuthenticationForm):
    field_order = ("phone", "username", "password", "sms_code", "code", "remember")
    phone = forms.CharField(label="شماره موبایل", max_length=20,
                            widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}))
    sms_code = forms.CharField(label="کد پیامکی", max_length=SMS_CODE_LENGTH,
                               widget=forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "one-time-code"}))
    code = forms.CharField(
        label="کد ورود دومرحله‌ای", required=False, max_length=AUTHENTICATOR_CODE_LENGTH,
        widget=forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "one-time-code"}),
    )
    remember = forms.BooleanField(
        label="منو در این دستگاه به خاطر بسپار", required=False, initial=True,
    )

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if user.role != "operator" and not user.is_superuser:
            raise forms.ValidationError("حساب مدیریت وارد کنید.")
        from .driver_flow import verify_phone_code
        from .security import verify_login

        shared = user.username == settings.DJANGO_ADMIN_SHARED_SMS_USERNAME
        login_numbers = settings.DJANGO_ADMIN_SHARED_SMS_RECIPIENTS if shared else (user.phone,)
        if normalize_phone(self.cleaned_data.get("phone")) not in login_numbers:
            raise forms.ValidationError("شماره موبایل ثبت‌شدهٔ حساب را وارد کنید.")
        try:
            verify_phone_code(
                user.phone, self.cleaned_data.get("sms_code"), user.role,
                admin=shared,
            )
            verify_login(user, self.cleaned_data.get("code", ""))
        except APIException as error:
            detail = error.detail[0] if isinstance(error.detail, list) else error.detail
            raise forms.ValidationError(str(detail)) from error


def call_api(user, api_path, data=None, method="post", *, format="json"):
    """Call the same role and capability checked action after the outer CSRF check."""
    request = getattr(APIRequestFactory(), method)(api_path, data, format=format)
    force_authenticate(request, user=user)
    match = resolve(api_path)
    return match.func(request, *match.args, **match.kwargs)


def review_payload(form):
    return {
        "status": form.get("status", ""),
        "note": form.get("note", ""),
        **({"submission": form["submission"]} if "submission" in form else {}),
        "documents": [
            {"id": doc_id, "status": value, "note": form.get(f"reason_{doc_id}", "")}
            for key, value in form.items()
            if key.startswith("document_") and value != "pending"
            for doc_id in [key.removeprefix("document_")]
        ],
    }


class NotificationForm(forms.Form):
    username = forms.CharField(label="نام کاربری گیرنده", max_length=150)
    title = forms.CharField(label="عنوان", max_length=180)
    body = forms.CharField(label="متن", max_length=500, required=False, widget=forms.Textarea)
    priority = forms.ChoiceField(
        label="اولویت", choices=Notification.Priority.choices, initial=Notification.Priority.OPERATIONAL,
        required=False,
        help_text="اعلان فوری، ۳۰ دقیقه مهلت برای تأیید دریافت دارد.",
    )

    def clean_username(self):
        user = User.objects.filter(username=self.cleaned_data["username"], is_active=True).first()
        if user is None:
            raise forms.ValidationError("کاربر فعالی با این نام پیدا نشد.")
        return user


class AlamutAdminSite(admin.AdminSite):
    site_header = "مدیریت نقطه بار"
    index_title = "پیشخوان مدیریت"
    login_form = OperatorLoginForm
    login_template = "admin/alamut_login.html"

    @login_not_required
    @method_decorator(csrf_protect)
    def login(self, request, extra_context=None):
        if request.method == "POST" and request.POST.get("send_sms") == "1":
            from .driver_flow import normalize_login_phone, request_phone_code

            phone = request.POST.get("phone", "")
            username = request.POST.get("username", "").strip()
            shared_username = settings.DJANGO_ADMIN_SHARED_SMS_USERNAME
            shared_recipients = settings.DJANGO_ADMIN_SHARED_SMS_RECIPIENTS
            shared = bool(shared_username and username == shared_username)
            notice = "اگر شماره برای ورود به مدیریت مجاز باشد، کد ورود صادر می‌شود."
            code = None
            try:
                phone = normalize_login_phone(phone)
                if shared:
                    notice = "در صورت درستی اطلاعات ورود، کد به شماره‌های ثبت‌شدهٔ حساب ارسال می‌شود."
                    if phone in shared_recipients:
                        user = authenticate(request, username=username, password=request.POST.get("password", ""))
                        if can_log_in_to_admin(user):
                            result = request_phone_code(
                                user.phone, user.role, admin=True, recipients=shared_recipients,
                            )
                            if result:
                                code, _ = result
                else:
                    user = User.objects.filter(phone=phone, is_active=True, is_staff=True).first()
                    if can_log_in_to_admin(user) and user.username != shared_username:
                        result = request_phone_code(phone, user.role)
                        if result:
                            code, _ = result
            except APIException as error:
                if not shared:
                    detail = error.detail[0] if isinstance(error.detail, list) else error.detail
                    notice = str(detail)
            request.current_app = self.name
            return TemplateResponse(request, self.login_template, {
                **self.each_context(request),
                "title": "ورود به مدیریت",
                "app_path": request.get_full_path(),
                "next": request.POST.get("next") or reverse("admin:index", current_app=self.name),
                "form": self.login_form(request, initial={"phone": phone, "username": username}),
                "sms_notice": notice,
                "development_sms_code": code,
            })
        response = super().login(request, extra_context)
        if request.method == "POST" and response.status_code == 302 and self.has_permission(request):
            remember = self.login_form.base_fields["remember"].clean(request.POST.get("remember"))
            request.session.set_expiry(settings.REMEMBER_SESSION_AGE if remember else 0)
        return response

    index_template = "admin/alamut_index.html"

    def get_app_list(self, request, app_label=None):
        apps = super().get_app_list(request, app_label)
        for app in apps:
            entries = app["models"]
            for entry in entries:
                if entry["object_name"] == "OwnerIdentity":
                    entry["name"] = "مدارک صاحب بار"
            if app["app_label"] == "logistics" and can_manage_inspector_dossiers(request.user):
                position = next(
                    (i + 1 for i, entry in enumerate(entries) if entry["object_name"] == "DriverProfile"),
                    len(entries),
                )
                entries.insert(position, {
                    "name": "پرونده‌های متصدی",
                    "object_name": "InspectorDossiers",
                    "admin_url": reverse("admin:alamut_inspector_dossiers", current_app=self.name),
                    "add_url": reverse("admin:alamut_inspector_add", current_app=self.name),
                    "view_only": False,
                })
        return apps

    def each_context(self, request):
        return {
            **super().each_context(request),
            "can_manage_inspector_dossiers": can_manage_inspector_dossiers(request.user),
        }

    def get_urls(self):
        return [
            path(
                "inspectors/", self.admin_view(partial(inspector_dossiers, site=self)),
                name="alamut_inspector_dossiers",
            ),
            path(
                "inspectors/add/", self.admin_view(partial(inspector_dossier, site=self)),
                name="alamut_inspector_add",
            ),
            path(
                "inspectors/<int:inspector_id>/", self.admin_view(partial(inspector_dossier, site=self)),
                name="alamut_inspector_change",
            ),
            path(
                "send-notification/", self.admin_view(self.send_notification),
                name="alamut_send_notification",
            ),
            path("delivery/", self.admin_view(self.delivery), name="alamut_delivery"),
            path(
                "operations/",
                self.admin_view(self.operations),
                name="alamut_operations",
            ),
            path("security/", self.admin_view(self.security), name="alamut_security"),
            path("driver-map/", self.admin_view(self.driver_map), name="alamut_driver_map"),
            path("driver-map/positions/", self.admin_view(self.driver_map_positions), name="alamut_driver_map_positions"),
        ] + super().get_urls()

    def send_notification(self, request):
        self.require_monitoring(request)
        form = NotificationForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            recipient = form.cleaned_data["username"]
            with transaction.atomic():
                notice = notify_one(
                    user=recipient, title=form.cleaned_data["title"], body=form.cleaned_data["body"],
                    priority=form.cleaned_data["priority"] or Notification.Priority.OPERATIONAL,
                )
                audit(request.user, "notification.send", notice, {"recipient_id": recipient.pk})
            messages.success(request, "اعلان ثبت شد.")
            return redirect("admin:alamut_send_notification")
        request.current_app = self.name
        return TemplateResponse(request, "admin/alamut_send_notification.html", {
            **self.each_context(request), "title": "ارسال اعلان", "form": form,
        })

    def delivery(self, request):
        self.require_monitoring(request)
        now = timezone.now()
        kinds = RealtimeEvent.objects.values("kind").annotate(
            pending=Count("pk"), retrying=Count("pk", filter=Q(attempts__gt=0)),
            oldest=Min("created_at"),
        ).order_by("kind")
        awaiting = Notification.objects.filter(
            acknowledge_by__isnull=False, acknowledged_at__isnull=True,
        )
        urgent = Notification.objects.filter(acknowledge_by__isnull=False).select_related("user")
        return TemplateResponse(request, "admin/alamut_delivery.html", {
            **self.each_context(request),
            "title": "وضعیت تحویل اعلان‌ها",
            "queues": [{
                **row, "age_seconds": max(0, int((now - row["oldest"]).total_seconds())),
            } for row in kinds],
            "overdue": awaiting.filter(acknowledge_by__lte=now).count(),
            "awaiting": awaiting.order_by("-created_at", "-pk")[:50],
            "confirmed": urgent.filter(acknowledged_at__isnull=False).order_by("-acknowledged_at", "-pk")[:25],
        })

    def driver_map(self, request):
        self.require_monitoring(request)
        from .operations import active_driver_positions

        return TemplateResponse(request, "admin/alamut_driver_map.html", {
            **self.each_context(request),
            "title": "نقشهٔ رانندگان در مسیر",
            "map_points": active_driver_positions(),
        })

    def driver_map_positions(self, request):
        self.require_monitoring(request)
        from .operations import active_driver_positions

        return JsonResponse({"positions": active_driver_positions()})

    @staticmethod
    def require_monitoring(request):
        user = request.user
        if not (user.is_superuser or user.role == "operator" and "monitoring" in user.capabilities):
            raise PermissionDenied

    def security(self, request):
        setup = None
        if request.method == "POST":
            action = request.POST.get("action")
            if action not in {"setup", "enable", "disable"}:
                raise PermissionDenied()
            result = call_api(
                request.user,
                f"/api/security/mfa/{action}/",
                {
                    key: request.POST[key]
                    for key in ("password", "code")
                    if key in request.POST
                },
            )
            if result.status_code >= 400:
                messages.error(request, json.dumps(result.data, ensure_ascii=False))
            elif action == "setup":
                setup = result.data
            else:
                messages.success(request, result.data["detail"])
                return redirect("admin:alamut_security")
        security = AccountSecurity.objects.filter(user=request.user).first()
        return TemplateResponse(
            request,
            "admin/alamut_security.html",
            {
                **self.each_context(request),
                "title": "امنیت حساب مدیریت",
                "setup": setup,
                "enabled": bool(security and security.enabled),
                "pending": bool(security and security.pending_secret),
                "code_pattern": AUTHENTICATOR_INPUT_PATTERN,
            },
        )

    def operations(self, request):
        revision = AuditLog.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
        if request.user.role != "operator":
            raise PermissionDenied("برای عملیات حمل، حساب اپراتور انتخاب کنید.")
        caps = request.user.capabilities
        section = request.GET.get("section")
        selected = None
        inspection_input = None
        return_to = reverse("admin:alamut_operations")
        if section is not None:
            if section not in OPERATION_MODELS:
                raise Http404
            model, capability = OPERATION_MODELS[section]
            if capability and capability not in caps:
                raise PermissionDenied
            try:
                record_id = forms.IntegerField(min_value=1, max_value=2**63 - 1).clean(request.GET.get("record"))
            except forms.ValidationError as error:
                raise Http404 from error
            selected = get_object_or_404(model, pk=record_id)
            return_to = operation_url(section, selected.pk)
        if request.method == "POST":
            try:
                identifier = forms.IntegerField(min_value=1).clean(
                    request.POST.get("record")
                )
                action = request.POST.get("action")
                if action == "operator_price" and "dispatch" not in caps:
                    raise PermissionDenied
                payload = {
                    key: value
                    for key, value in request.POST.items()
                    if key not in {"record", "action", "csrfmiddlewaretoken"}
                }
                endpoints = {
                    "transition": f"/api/shipments/{identifier}/transition/",
                    "assign": f"/api/shipments/{identifier}/assign/",
                    "assign_inspector": f"/api/shipments/{identifier}/assign-inspector/",
                    "operator_price": f"/api/shipments/{identifier}/operator-price/",
                    "replace": f"/api/shipments/{identifier}/replace/",
                    "payment": f"/api/invoices/{identifier}/payments/",
                    "reply": f"/api/tickets/{identifier}/reply/",
                    "close": f"/api/tickets/{identifier}/close/",
                    "activity": f"/api/crm/leads/{identifier}/activity/",
                    "review": f"/api/drivers/{identifier}/review/",
                    "resolve": f"/api/incidents/{identifier}/resolve/",
                    "waybill_issue": f"/api/shipments/{identifier}/waybill-issue/",
                    "waybill_photo": f"/api/shipments/{identifier}/waybill-photo/",
                }
                if selected and (selected.pk != identifier or action not in OPERATION_ACTIONS[section]):
                    raise forms.ValidationError("عملیات با رکورد انتخاب‌شده مطابقت ندارد.")
                if action in ("waybill_issue", "waybill_photo") and section != "shipment":
                    raise PermissionDenied
                if action == "inspection_decision":
                    report_id = forms.IntegerField(min_value=1).clean(payload.get("inspection"))
                    reports = inspection_reports(selected, report_id) if section == "shipment" else []
                    if not reports or not reports[0][1]:
                        raise forms.ValidationError("گزارش بازرسی منتظر بررسی برای این محموله پیدا نشد.")
                    if payload.get("review_mode") == "final" and not payload.get("decision"):
                        raise forms.ValidationError("تصمیم نهایی گزارش بازرسی را انتخاب کنید.")
                    endpoint = f"/api/inspections/{report_id}/decision/"
                    payload = {
                        "decision": "" if payload.get("review_mode") == "items" else payload.get("decision"),
                        "note": payload.get("note"),
                        "item_reviews": {
                            key.removeprefix("item_review_"): value
                            for key, value in payload.items()
                            if key.startswith("item_review_") and value != payload.get("previous_" + key, "")
                        },
                    }
                else:
                    endpoint = endpoints.get(action)
                    if endpoint is None:
                        raise forms.ValidationError("عملیات معتبر انتخاب کنید.")
                if action == "review":
                    payload = review_payload(request.POST)
                if action == "inspection_decision" and payload["decision"] and len((payload["note"] or "").strip()) < 3:
                    inspection_input = {
                        "id": report_id, "decision": payload["decision"],
                        "note": payload["note"] or "", "items": payload["item_reviews"],
                    }
                elif action == "waybill_photo":
                    uploaded = request.FILES.get("file")
                    if uploaded is None:
                        raise forms.ValidationError("فایل بارنامه را انتخاب کنید.")
                    result = call_api(request.user, endpoint, {"file": uploaded}, format="multipart")
                else:
                    result = call_api(request.user, endpoint, payload)
                if inspection_input is None:
                    if result.status_code < 400:
                        messages.success(request, "عملیات ثبت شد.")
                    elif (
                        action == "assign"
                        and isinstance(result.data, dict)
                        and (active_shipment_id := result.data.get("active_shipment_id"))
                    ):
                        messages.warning(
                            request,
                            format_html(
                                '{} <a class="button" href="{}">مشاهدهٔ بار فعال</a>',
                                result.data["detail"],
                                reverse("admin:logistics_shipment_change", args=[active_shipment_id]),
                            ),
                        )
                    else:
                        messages.error(request, json.dumps(result.data, ensure_ascii=False))
                    return redirect(return_to)
            except forms.ValidationError as error:
                messages.error(request, " · ".join(error.messages))
                return redirect(return_to)

        from .operations import profile_data

        review = None
        if not selected and request.GET.get("driver") and "verification" in caps:
            try:
                driver_id = forms.IntegerField(min_value=1).clean(request.GET["driver"])
            except forms.ValidationError:
                driver_id = None
                messages.error(request, "شناسهٔ راننده معتبر نیست.")
            driver = User.objects.filter(pk=driver_id, role="driver").first()
            if driver:
                review = profile_data(driver)
                vehicle = review.get("vehicle")
                review["vehicle_standard"] = (
                    vehicle_standard(vehicle["tractor_type"], vehicle["trailer_type"]) if vehicle else None
                )
                submitted_at = driver.driver_profile.submitted_at
                review["submission"] = submitted_at.isoformat() if submitted_at else ""
                labels = {
                    "national_id": "کد ملی",
                    "birth_date": "تاریخ تولد",
                    "license_expiry": "اعتبار گواهینامه",
                    "insurance_expiry": "اعتبار بیمه",
                    "emergency_name": "نام تماس اضطراری",
                    "emergency_phone": "تلفن اضطراری",
                    "address": "نشانی",
                }
                review["fields"] = [
                    (label, review["profile"].get(key)) for key, label in labels.items()
                ]
        monitoring = (
            call_api(request.user, "/api/control-room/", method="get").data
            if not selected and "monitoring" in caps
            else None
        )
        shipments = []
        if "dispatch" in caps and section in (None, "shipment"):
            shipments = list(operations_for(
                Shipment.objects.select_related("owner", "driver", "inspector")
                .prefetch_related(
                    Prefetch(
                        "offers",
                        queryset=Offer.objects.select_related("driver").order_by(
                            "amount", "pk"
                        ),
                    )
                )
                .order_by("-created_at", "-pk"), selected,
            ))
            status_labels = dict(Shipment.Status.choices)
            for shipment in shipments:
                shipment.can_assign_inspector = can_assign_inspector(shipment)
                if selected:
                    from .driver_flow import reveal_code

                    waybill = getattr(shipment, "waybill", None)
                    loading_report = shipment.current_inspections.filter(stage="loading").first()
                    shipment.can_issue_waybill = (
                        shipment.status in ("arrived_pickup", "loading", "waybill")
                        and shipment.driver_id and loading_report and loading_report.passed
                    )
                    shipment.waybill_code_display = reveal_code(waybill.code_signed) if waybill and waybill.sms_sent_at and not waybill.verified_at else ""
                shipment.operation_statuses = [
                    (target, status_labels[target])
                    for target, (source_statuses, roles) in TRANSITIONS.items()
                    if shipment.status in source_statuses and "operator" in roles and target != "waybill"
                ]
                if shipment.status in ("pending", "approved", "assigned"):
                    shipment.operation_statuses.append(("cancelled", status_labels["cancelled"]))
        inspection_reviews = []
        if section == "shipment":
            for report, can_review in inspection_reports(selected):
                rows = inspection_review_rows(report)
                if inspection_input and report.pk == inspection_input["id"]:
                    report.form_input = inspection_input
                for row in rows:
                    row["selected"] = getattr(report, "form_input", {}).get("items", {}).get(row["key"], row["decision"])
                inspection_reviews.append((report, rows, can_review))
        context = {
            **self.each_context(request),
            "title": f"عملیات {selected._meta.verbose_name} · {selected}" if selected else "عملیات و پیگیری حمل",
            "caps": caps,
            "portal_revision": revision,
            "section": section,
            "selected": selected,
            "shipments": shipments,
            "drivers": User.objects.filter(role="driver", verified=True)
            if shipments
            else [],
            "inspectors": User.objects.filter(role="inspector", is_active=True)
            if shipments
            else [],
            "inspection_reviews": inspection_reviews,
            "queue": DriverProfile.objects.select_related("user")
            .filter(status="submitted")
            .order_by(*dossier_order("submitted", DRIVER_CASE_TIME))
            if not selected and "verification" in caps
            else [],
            "invoices": operations_for(Invoice.objects.select_related("shipment").order_by("-created_at", "-pk"), selected)
            if "finance" in caps and section in (None, "invoice")
            else [],
            "leads": operations_for(Lead.objects.order_by("-created_at", "-pk"), selected)
            if "crm" in caps and section in (None, "lead") else [],
            "tickets": operations_for(Ticket.objects.prefetch_related("messages__author").order_by("-created_at", "-pk"), selected)
            if section in (None, "ticket") else [],
            "review": review,
            "monitoring": monitoring,
            "incidents": operations_for(
                Incident.objects.select_related("shipment") if selected
                else Incident.objects.select_related("shipment").exclude(status="resolved"),
                selected,
            )
            if "dispatch" in caps and section in (None, "incident")
            else [],
        }
        return TemplateResponse(request, "admin/alamut_operations.html", context)
