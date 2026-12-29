"""Driver onboarding, customer relations, operational monitoring and bookkeeping."""

from datetime import timedelta
from io import BytesIO
from PIL import Image, UnidentifiedImageError
from django.db import transaction
from django.db.models import Sum, Q, Count, OuterRef, Subquery
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, viewsets
from rest_framework.permissions import BasePermission
from rest_framework.decorators import api_view, action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError
from drf_spectacular.utils import extend_schema
from drf_spectacular.types import OpenApiTypes
from .realtime import notify_document_rejection, notify_one
from .models import *
from .verification_order import DRIVER_CASE_TIME, dossier_order
from .input_validation import LICENSE_NUMBER_ERROR, NATIONAL_ID_ERROR, digits_ok, national_id_ok
from .serializers import LocalizedInputSerializer
from .services import DOSSIER_LOCKED_MESSAGE, audit, dossier_locked, mark_dossier_seen, notify, versioned_file_url
from .permissions import RolePermission

LICENSE_CREDENTIALS = {"license", "license_selfie"}
BASE_CREDENTIALS = {"license", "vehicle_card", "insurance"}
IDENTITY_PAIRS = (
    frozenset({"national_card", "national_card_selfie"}),
    frozenset({"shenasnameh", "shenasnameh_selfie"}),
)
REQUIRED_CREDENTIALS = BASE_CREDENTIALS | {"national_card", "national_card_selfie"}


def required_credentials(profile):
    return LICENSE_CREDENTIALS if profile.license_number else REQUIRED_CREDENTIALS


def missing_credentials(kinds, profile):
    kinds = set(kinds)
    if profile.license_number:
        return LICENSE_CREDENTIALS - kinds
    missing = set(BASE_CREDENTIALS - kinds)
    if not any(pair <= kinds for pair in IDENTITY_PAIRS):
        missing.add("identity")
    return missing


class OperatorOnly(RolePermission):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.role == "operator"


def validate_upload(file):
    if not file or file.size > 10 * 1024 * 1024:
        raise ValidationError("فایل باید حداکثر ۱۰ مگابایت باشد.")
    ext = file.name.rsplit(".", 1)[-1].lower()
    data = file.read()
    file.seek(0)
    if ext == "pdf":
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-2048:]:
            raise ValidationError("ساختار PDF معتبر نیست.")
    elif ext in ["jpg", "jpeg", "png"]:
        try:
            with Image.open(BytesIO(data)) as image:
                if (
                    image.format not in ["JPEG", "PNG"]
                    or image.width * image.height > 30_000_000
                ):
                    raise ValueError()
                if (ext == "png") != (image.format == "PNG"):
                    raise ValueError()
                image.verify()
        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            Image.DecompressionBombError,
        ):
            raise ValidationError("تصویر معتبر PNG یا JPG انتخاب کنید.")
    else:
        raise ValidationError("فقط PDF، PNG و JPG پذیرفته می‌شود.")
    return file


def validate_identity_image(file):
    formats = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}
    expected = formats.get(file.name.rsplit(".", 1)[-1].lower()) if file else None
    if expected:
        try:
            with Image.open(file, formats=[expected]) as image:
                if image.width * image.height > 30_000_000:
                    raise ValueError()
                image.verify()
            return file
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
        finally:
            file.seek(0)
    raise ValidationError("تصویر معتبر JPG، PNG یا WEBP انتخاب کنید.")


class ProfileSerializer(LocalizedInputSerializer):
    digit_fields = ("national_id", "license_number", "emergency_phone")
    personal_name_fields = ("first_name", "last_name", "emergency_name")
    first_name = serializers.CharField(write_only=True, max_length=150, required=False)
    last_name = serializers.CharField(write_only=True, max_length=150, required=False)

    def validate_license_number(self, value):
        if not digits_ok(value, 10):
            raise serializers.ValidationError(LICENSE_NUMBER_ERROR)
        return value

    def update(self, instance, validated_data):
        names = {
            key: validated_data.pop(key)
            for key in ("first_name", "last_name")
            if key in validated_data
        }
        if names:
            for key, value in names.items():
                setattr(instance.user, key, value)
            instance.user.save(update_fields=names.keys())
        return super().update(instance, validated_data)

    class Meta:
        model = DriverProfile
        exclude = ["user"]
        read_only_fields = [
            "id",
            "status",
            "review_note",
            "reviewed_by",
            "submitted_at",
            "updated_at",
        ]

    def validate_national_id(self, value):
        if value and value != getattr(self.instance, "national_id", None) and not national_id_ok(value):
            raise serializers.ValidationError(NATIONAL_ID_ERROR)
        return value

    def validate_birth_date(self, value):
        today = timezone.localdate()
        if value:
            age = (
                today.year
                - value.year
                - ((today.month, today.day) < (value.month, value.day))
            )
            if not 18 <= age <= 100:
                raise serializers.ValidationError(
                    "سن راننده باید بین ۱۸ و ۱۰۰ سال باشد."
                )
        return value

    def validate(self, data):
        for key in ["license_expiry", "insurance_expiry"]:
            if data.get(key) and data[key] <= timezone.localdate():
                raise serializers.ValidationError(
                    {key: "تاریخ اعتبار باید در آینده باشد."}
                )
        return data


def credential_data(doc):
    return {
        "id": doc.pk,
        "kind": doc.kind,
        "label": doc.get_kind_display(),
        "status": doc.status,
        "note": doc.note,
        "name": doc.original_name,
        "uploaded_at": doc.uploaded_at,
        "url": versioned_file_url(f"/api/credentials/{doc.pk}/download/", doc.file),
    }


def prepare_profile_edit(profile):
    if dossier_locked(profile):
        raise PermissionDenied(DOSSIER_LOCKED_MESSAGE)


def profile_data(user):
    profile, _ = DriverProfile.objects.get_or_create(user=user)
    user.driver_profile = profile
    from .serializers import UserSerializer, VehicleSerializer

    today = timezone.localdate()
    expiries = (profile.license_expiry,) if profile.license_number else (profile.license_expiry, profile.insurance_expiry)

    return {
        "user": UserSerializer(user).data,
        "profile": ProfileSerializer(profile).data,
        "submission": profile.submitted_at.isoformat() if profile.submitted_at else None,
        "vehicle": VehicleSerializer(user.vehicle).data
        if hasattr(user, "vehicle")
        else None,
        "documents": [credential_data(d) for d in user.credentials.all()],
        "editable": not dossier_locked(profile),
        "documents_expired": profile.status == "approved" and any(day and day <= today for day in expiries),
        "required_documents": list(sorted(LICENSE_CREDENTIALS if profile.license_number else BASE_CREDENTIALS)),
        "identity_options": [sorted(pair) for pair in IDENTITY_PAIRS],
        "avatar_url": profile.avatar.url if profile.avatar else "",
    }


def invalidate(user, profile):
    user.verified = False
    user.save(update_fields=["verified"])
    if profile.status == "submitted":
        profile.submitted_at = timezone.now()
    else:
        profile.status = "draft"
    profile.reviewed_by = None
    profile.save()


@extend_schema(request=ProfileSerializer, responses=OpenApiTypes.OBJECT)
@api_view(["GET", "PATCH"])
def onboarding(request, driver_id=None):
    if request.user.role == "operator" and driver_id:
        user = get_object_or_404(User, pk=driver_id, role="driver")
    elif request.user.role == "driver" and (
        driver_id is None or driver_id == request.user.pk
    ):
        user = request.user
    else:
        raise PermissionDenied()
    if request.method == "PATCH":
        if user.pk != request.user.pk:
            raise PermissionDenied()
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=user.pk)
            profile, _ = DriverProfile.objects.get_or_create(user=user)
            prepare_profile_edit(profile)
            serializer = ProfileSerializer(profile, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            previous_license = profile.license_number
            serializer.save()
            if profile.status == "submitted":
                validate_driver_national_id_claim(profile)
            if profile.license_number != previous_license:
                user.credentials.filter(kind__in=LICENSE_CREDENTIALS).update(status="rejected", note="")
            user.refresh_from_db()
            invalidate(user, profile)
            audit(user, "driver.profile", profile)
    if request.method == "GET" and user.pk != request.user.pk:
        profile = getattr(user, "driver_profile", None)
        if profile:
            mark_dossier_seen(request.user, profile)
            user.refresh_from_db()
    return Response(profile_data(user))


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
@api_view(["POST"])
@transaction.atomic
def credential_upload(request):
    if request.user.role != "driver":
        raise PermissionDenied()
    user = User.objects.select_for_update().get(pk=request.user.pk)
    kind = request.data.get("kind")
    if kind not in dict(DriverCredential.KINDS):
        raise ValidationError("نوع مدرک معتبر نیست.")
    profile, _ = DriverProfile.objects.get_or_create(user=user)
    previous = user.credentials.filter(kind=kind).first()
    if previous and previous.status == "approved":
        raise PermissionDenied("مدرک تأییدشده قابل جایگزینی نیست.")
    replacing_rejected = previous is not None and previous.status == "rejected"
    if not replacing_rejected:
        prepare_profile_edit(profile)
    if profile.license_number and kind not in LICENSE_CREDENTIALS:
        raise ValidationError("عکس گواهینامه یا سلفی با گواهینامه را انتخاب کنید.")
    identity_pair = next((pair for pair in IDENTITY_PAIRS if kind in pair), None)
    if identity_pair is not None and not replacing_rejected:
        uploaded = set(user.credentials.values_list("kind", flat=True))
        if not identity_pair <= uploaded and any(pair <= uploaded for pair in IDENTITY_PAIRS):
            raise ValidationError("پس از بارگذاری هر دو تصویر، تغییر نوع مدرک ممکن نیست.")
    if len(request.FILES.getlist("file")) != 1:
        raise ValidationError("برای هر بخش یک تصویر انتخاب کنید.")
    raw_file = request.FILES["file"]
    file = (
        validate_identity_image(raw_file)
        if profile.license_number or kind == "license_selfie"
        else validate_upload(raw_file)
    )
    doc, _ = DriverCredential.objects.update_or_create(
        driver=user,
        kind=kind,
        defaults={
            "file": file,
            "original_name": file.name[:180],
            "status": "pending",
            "note": "",
            "uploaded_at": timezone.now(),
        },
    )
    if previous and previous.file.name != doc.file.name:
        transaction.on_commit(lambda: previous.file.delete(save=False))
    if not replacing_rejected:
        invalidate(user, profile)
    elif profile.status == "submitted":
        profile.submitted_at = timezone.now()
        profile.save(update_fields=["submitted_at", "updated_at"])
    audit(user, "credential.upload", doc)
    return Response(credential_data(doc), status=201)


@extend_schema(request=OpenApiTypes.BINARY, responses=OpenApiTypes.OBJECT)
@api_view(["POST", "DELETE"])
def avatar(request):
    if request.user.role != "driver":
        raise PermissionDenied()
    profile, _ = DriverProfile.objects.get_or_create(user=request.user)
    if request.method == "DELETE":
        if profile.avatar:
            profile.avatar.delete(save=False)
        profile.avatar = None
        profile.save(update_fields=["avatar"])
        return Response(profile_data(request.user))
    uploaded = request.FILES.get("file")
    if not uploaded or uploaded.size > 5 * 1024 * 1024:
        raise ValidationError("حجم عکس باید کمتر از ۵ مگابایت باشد.")
    ext = uploaded.name.rsplit(".", 1)[-1].lower()
    if ext not in ["jpg", "jpeg", "png"]:
        raise ValidationError("فقط فایل تصویری مجاز است.")
    validate_upload(uploaded)
    profile.avatar = uploaded
    profile.save(update_fields=["avatar"])
    return Response(profile_data(request.user))


@extend_schema(responses=OpenApiTypes.BINARY)
@api_view(["GET"])
def credential_download(request, pk):
    doc = get_object_or_404(DriverCredential, pk=pk)
    if (
        not request.user.is_superuser
        and request.user.role != "operator"
        and doc.driver_id != request.user.pk
    ):
        raise PermissionDenied()
    if request.user.role == "operator" or request.user.is_superuser:
        profile = getattr(doc.driver, "driver_profile", None)
        if profile:
            mark_dossier_seen(request.user, profile)
            doc.refresh_from_db()
    try:
        return FileResponse(
            doc.file.open("rb"), as_attachment=request.query_params.get("preview") != "1",
            filename=doc.original_name, headers={"Cache-Control": "private, no-store"}
        )
    except FileNotFoundError as error:
        from rest_framework.exceptions import NotFound

        raise NotFound("فایل این مدرک پیدا نشد.") from error


def validate_driver_dossier_details(user, p):
    if p.license_number:
        if not (p.national_id and user.first_name.strip() and user.last_name.strip()):
            raise ValidationError("اطلاعات هویتی را تکمیل کنید.")
    elif not all((p.national_id, p.birth_date, p.license_expiry, p.insurance_expiry,
                  p.emergency_name, p.emergency_phone, p.address)):
        raise ValidationError("اطلاعات هویتی را تکمیل کنید.")
    vehicle = getattr(user, "vehicle", None)
    if not vehicle or (p.license_number and not (
        vehicle.tractor_type and vehicle.trailer_type and vehicle.smart_card_number
        and vehicle.license_number == p.license_number
    )):
        raise ValidationError("اطلاعات خودرو را تکمیل کنید.")


def validate_driver_national_id_claim(profile):
    if not profile.national_id:
        raise ValidationError("کد ملی پرونده باید تکمیل شود.")
    claims = list(
        DriverProfile.objects.select_for_update()
        .filter(national_id=profile.national_id)
        .order_by("pk")
    )
    if any(
        item.user_id != profile.user_id and item.status in ["submitted", "approved"]
        for item in claims
    ):
        raise ValidationError(
            "کد ملی در پرونده فعال دیگری ثبت شده است؛ با پشتیبانی تماس بگیرید."
        )


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
@api_view(["POST"])
@transaction.atomic
def onboarding_submit(request):
    if request.user.role != "driver":
        raise PermissionDenied()
    user = User.objects.select_for_update().get(pk=request.user.pk)
    p = get_object_or_404(DriverProfile, user=user)
    if p.status == "submitted":
        return Response(profile_data(user))
    if p.status == "rejected":
        if user.credentials.filter(status="rejected").exists() or not user.credentials.filter(status="pending").exists():
            raise ValidationError("ابتدا مدارک ردشده را جایگزین کنید.")
    else:
        prepare_profile_edit(p)
    validate_driver_dossier_details(user, p)
    valid_uploads = user.credentials.exclude(status="rejected").values_list("kind", flat=True)
    if missing_credentials(valid_uploads, p):
        raise ValidationError("هر دو عکس گواهینامه را بارگذاری کنید." if p.license_number
                              else "مدارک خودرو و مدارک هویتی را تکمیل کنید.")
    if ((p.license_expiry and p.license_expiry <= timezone.localdate())
        or (not p.license_number and p.insurance_expiry <= timezone.localdate())):
        raise ValidationError("مدارک منقضی شده‌اند.")
    validate_driver_national_id_claim(p)
    p.status = "submitted"
    p.first_seen_at = None
    p.submitted_at = timezone.now()
    p.save()
    audit(user, "driver.submit", p)
    return Response(profile_data(user))


def reviewable_profile(reviewer, driver_id, submission):
    # Driver edits, document uploads, and both review paths lock the same user.
    user = get_object_or_404(
        User.objects.select_for_update(), pk=driver_id, role="driver"
    )
    profile = get_object_or_404(DriverProfile, user=user)
    if profile.status != "submitted":
        raise ValidationError("راننده باید ابتدا پرونده را ارسال کند.")
    if submission is not None and (
        profile.submitted_at is None
        or submission != profile.submitted_at.isoformat()
    ):
        raise ValidationError("نسخهٔ پرونده تغییر کرده است. مشخصات و فایل‌های جدید را دوباره بررسی کنید.")
    return mark_dossier_seen(reviewer, profile)


def apply_credential_review(credential, outcome, note):
    if outcome not in ("approved", "rejected"):
        raise ValidationError("نتیجهٔ بررسی مدرک معتبر نیست.")
    if outcome == "rejected" and len(note) < 5:
        raise ValidationError("دلیل رد هر مدرک الزامی است.")
    credential.status = outcome
    credential.note = note[:1000]
    credential.save(update_fields=["status", "note"])


@transaction.atomic
def review_single_credential(reviewer, credential, outcome, note, submission):
    profile = reviewable_profile(reviewer, credential.driver_id, submission)
    current = get_object_or_404(DriverCredential, pk=credential.pk, driver=profile.user)
    newly_rejected = outcome == "rejected" and current.status != "rejected"
    apply_credential_review(current, outcome, note.strip())
    audit(reviewer, "credential.review", current, {"status": outcome})
    if newly_rejected:
        notify_document_rejection(
            profile.user, title=f"مدرک «{current.get_kind_display()}» رد شد",
            reason=current.note,
        )


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
@api_view(["POST"])
@transaction.atomic
def review_driver(request, driver_id):
    if request.user.role != "operator" and not request.user.is_superuser:
        raise PermissionDenied()
    outcome = request.data.get("status")
    note = str(request.data.get("note", "")).strip()
    if outcome not in ["approved", "rejected"]:
        raise ValidationError("نتیجه بررسی معتبر نیست.")
    profile = reviewable_profile(request.user, driver_id, request.data.get("submission"))
    user = profile.user
    if outcome == "rejected" and len(note) < 5:
        raise ValidationError("دلیل رد را کامل بنویسید.")
    docs = request.data.get("documents", [])
    if not isinstance(docs, list):
        raise ValidationError("لیست بررسی مدارک نامعتبر است.")
    original_statuses = {}
    reviewed_documents = {}
    for item in docs:
        if not isinstance(item, dict) or item.get("status") not in [
            "approved",
            "rejected",
        ]:
            raise ValidationError("نتیجه مدرک نامعتبر است.")
        doc_id = serializers.IntegerField(min_value=1).run_validation(item.get("id"))
        doc = get_object_or_404(DriverCredential, driver=user, pk=doc_id)
        original_statuses.setdefault(doc_id, doc.status)
        apply_credential_review(doc, item["status"], str(item.get("note", "")).strip())
        reviewed_documents[doc_id] = doc
    if outcome == "approved":
        accepted = set(
            user.credentials.filter(status="approved").values_list("kind", flat=True)
        )
        if missing_credentials(accepted, profile):
            raise ValidationError("تمام مدارک الزامی باید جداگانه تأیید شوند.")
        validate_driver_dossier_details(user, profile)
        validate_driver_national_id_claim(profile)
        if (
            (profile.license_expiry and profile.license_expiry <= timezone.localdate())
            or (not profile.license_number and (
                not profile.license_expiry or not profile.insurance_expiry
                or profile.insurance_expiry <= timezone.localdate()
            ))
        ):
            raise ValidationError("اعتبار مدارک پایان یافته است.")
    profile.status = outcome
    profile.review_note = note[:2000]
    profile.reviewed_by = request.user
    profile.save()
    user.verified = outcome == "approved"
    user.save(update_fields=["verified"])
    audit(request.user, "driver.review", profile, {"status": outcome})
    rejected_documents = [
        f"{doc.get_kind_display()} — {doc.note[:100]}"
        for doc in reviewed_documents.values()
        if doc.status == "rejected" and original_statuses[doc.pk] != "rejected"
    ]
    if outcome == "approved":
        notify_one(
            user=user, kind="document", title="پرونده رانندگی: " + profile.get_status_display(),
            body="مدارک الزامی شما تأیید شد و می‌توانید بار قبول کنید.",
        )
    if outcome == "rejected" or rejected_documents:
        if outcome == "rejected":
            title = "پرونده رانندگی نیاز به اصلاح دارد"
            rejected_documents.insert(0, profile.review_note[:180])
        else:
            title = "مدرک رانندگی نیاز به اصلاح دارد"
        notify_document_rejection(user, title=title, reason="\n".join(rejected_documents))
    return Response(profile_data(user))


class ActivitySerializer(serializers.ModelSerializer):
    actor_name = serializers.CharField(source="actor.get_full_name", read_only=True)

    class Meta:
        model = CRMActivity
        fields = ["id", "kind", "body", "created_at", "actor_name"]
        read_only_fields = ["id", "created_at"]


class LeadSerializer(LocalizedInputSerializer):
    digit_fields = ("phone",)
    personal_name_fields = ("name",)
    activities = ActivitySerializer(many=True, read_only=True)
    assigned_name = serializers.CharField(
        source="assigned_to.get_full_name", read_only=True, default=""
    )
    assigned_to = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(role="operator", is_active=True),
        allow_null=True,
        required=False,
    )

    class Meta:
        model = Lead
        fields = "__all__"
        read_only_fields = [
            "id",
            "created_by",
            "created_at",
            "updated_at",
            "contact_request",
        ]


class LeadViewSet(viewsets.ModelViewSet):
    permission_classes = [OperatorOnly]
    serializer_class = LeadSerializer
    queryset = Lead.objects.select_related("assigned_to").prefetch_related(
        "activities__actor"
    )
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.query_params.get("stage"):
            qs = qs.filter(stage=self.request.query_params["stage"])
        if self.request.query_params.get("q"):
            qs = qs.filter(
                Q(name__icontains=self.request.query_params["q"])
                | Q(company__icontains=self.request.query_params["q"])
                | Q(phone__icontains=self.request.query_params["q"])
            )
        return qs

    def perform_create(self, serializer):
        obj = serializer.save(created_by=self.request.user)
        audit(self.request.user, "crm.create", obj)

    def perform_update(self, serializer):
        previous = serializer.instance.stage
        obj = serializer.save()
        if previous != obj.stage:
            CRMActivity.objects.create(
                lead=obj,
                actor=self.request.user,
                kind="stage",
                body=f"{previous} → {obj.stage}",
            )
        audit(self.request.user, "crm.update", obj)

    @extend_schema(request=ActivitySerializer, responses=ActivitySerializer)
    @action(detail=True, methods=["post"])
    def activity(self, request, pk=None):
        obj = self.get_object()
        serializer = ActivitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(lead=obj, actor=request.user)
        audit(request.user, "crm.activity", obj)
        return Response(serializer.data, status=201)


class FollowUpSerializer(serializers.ModelSerializer):
    assigned_to = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(role="operator", is_active=True)
    )
    lead_name = serializers.CharField(source="lead.name", read_only=True, default="")

    class Meta:
        model = FollowUp
        fields = "__all__"
        read_only_fields = ["id", "created_by", "created_at", "completed_at"]


class FollowUpViewSet(viewsets.ModelViewSet):
    permission_classes = [OperatorOnly]
    serializer_class = FollowUpSerializer
    queryset = FollowUp.objects.select_related("lead", "assigned_to")
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.query_params.get("open") == "1":
            qs = qs.filter(done=False)
        return qs

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def perform_update(self, serializer):
        obj = serializer.save(
            completed_at=timezone.now()
            if serializer.validated_data.get("done", serializer.instance.done)
            else None
        )
        audit(self.request.user, "crm.followup", obj)


class AddressSerializer(LocalizedInputSerializer):
    digit_fields = ("phone",)
    personal_name_fields = ("recipient_name",)
    class Meta:
        model = SavedAddress
        exclude = ["user"]


class AddressViewSet(viewsets.ModelViewSet):
    serializer_class = AddressSerializer
    queryset = SavedAddress.objects.none()

    def get_queryset(self):
        return (
            SavedAddress.objects.filter(user=self.request.user).order_by("pk")
            if self.request.user.is_authenticated
            else SavedAddress.objects.none()
        )

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class IncidentSerializer(serializers.ModelSerializer):
    code = serializers.CharField(source="shipment.code", read_only=True)

    class Meta:
        model = Incident
        fields = "__all__"
        read_only_fields = [
            "id",
            "reporter",
            "status",
            "resolution",
            "resolved_by",
            "created_at",
            "updated_at",
        ]

    def validate_shipment(self, value):
        from .views import shipment_scope

        if (
            not shipment_scope(self.context["request"].user, market=False)
            .filter(pk=value.pk)
            .exists()
        ):
            raise serializers.ValidationError("به محموله دسترسی ندارید.")
        return value


class IncidentViewSet(viewsets.ModelViewSet):
    queryset = Incident.objects.none()
    serializer_class = IncidentSerializer
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Incident.objects.none()
        from .views import shipment_scope

        return Incident.objects.filter(
            shipment__in=shipment_scope(self.request.user, market=False)
        ).select_related("shipment", "reporter")

    @transaction.atomic
    def perform_create(self, serializer):
        Shipment.objects.select_for_update().get(
            pk=serializer.validated_data["shipment"].pk
        )
        obj = serializer.save(reporter=self.request.user)
        audit(self.request.user, "incident.create", obj)
        notify(obj.shipment, "گزارش رخداد جدید")

    @extend_schema(request=OpenApiTypes.OBJECT, responses=IncidentSerializer)
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def resolve(self, request, pk=None):
        if request.user.role != "operator":
            raise PermissionDenied()
        obj = self.get_object()
        obj = Incident.objects.select_for_update().get(pk=obj.pk)
        resolution = str(request.data.get("resolution", "")).strip()
        if obj.status == "resolved":
            raise ValidationError("رخداد قبلاً بسته شده است.")
        if len(resolution) < 10:
            raise ValidationError("شرح اقدام اصلاحی حداقل ۱۰ کاراکتر باشد.")
        obj.status = "resolved"
        obj.resolution = resolution[:3000]
        obj.resolved_by = request.user
        obj.save()
        audit(request.user, "incident.resolve", obj)
        notify(obj.shipment, "رخداد رفع شد")
        return Response(self.get_serializer(obj).data)


@extend_schema(responses=OpenApiTypes.OBJECT)
@api_view(["GET"])
def crm_staff(request):
    if request.user.role != "operator":
        raise PermissionDenied()
    return Response(
        list(
            User.objects.filter(role="operator", is_active=True).values(
                "id", "first_name", "last_name"
            )
        )
    )


def driver_position(point):
    return {
        "id": point.pk,
        "shipment": point.shipment_id,
        "code": point.shipment.code,
        "driver": str(point.driver),
        "origin": point.shipment.origin,
        "destination": point.shipment.destination,
        "latitude": str(point.latitude),
        "longitude": str(point.longitude),
        "accuracy": point.accuracy,
        "created_at": point.created_at,
        "observed_at": point.observed_at,
        "stale": point.observed_at < timezone.now() - timedelta(minutes=5),
    }


def active_driver_positions():
    latest = (
        LocationPing.objects.filter(
            shipment__status="in_transit",
            pk=Subquery(
                LocationPing.objects.filter(shipment_id=OuterRef("shipment_id"))
                .order_by("-observed_at", "-created_at", "-pk")
                .values("pk")[:1]
            ),
        )
        .select_related("driver", "shipment")
        .order_by("shipment_id")
    )
    return [driver_position(point) for point in latest]


@extend_schema(responses=OpenApiTypes.OBJECT)
@api_view(["GET"])
def control_room(request):
    if request.user.role != "operator":
        raise PermissionDenied()
    now = timezone.now()
    today = timezone.localdate()
    positions = active_driver_positions()
    moving = Shipment.objects.filter(status="in_transit")
    return Response(
        {
            "positions": positions,
            "moving_without_location": list(
                moving.exclude(pk__in=[point["shipment"] for point in positions]).values(
                    "id", "code", "origin", "destination"
                )
            ),
            "email_queue": OutboundEmail.objects.filter(status="pending").count(),
            "email_failed": OutboundEmail.objects.filter(status="failed").count(),
            "pending_drivers": DriverProfile.objects.filter(status="submitted").count(),
            "expired_drivers": DriverProfile.objects.filter(
                Q(license_expiry__lte=today) | Q(insurance_expiry__lte=today)
            ).count(),
            "pending_shipments": Shipment.objects.filter(status="pending").count(),
            "unassigned": Shipment.objects.filter(status="approved").count(),
            "late_pickups": list(
                Shipment.objects.filter(
                    pickup_date__lt=today,
                    status__in=["assigned", "approved", "loading"],
                ).values("id", "code", "pickup_date", "status")
            ),
            "open_incidents": Incident.objects.exclude(status="resolved").count(),
            "overdue_followups": FollowUp.objects.filter(
                done=False, due_at__lt=now
            ).count(),
            "lead_stages": list(
                Lead.objects.values("stage").annotate(count=Count("id"))
            ),
            "staff": list(
                User.objects.filter(role="operator", is_active=True).values(
                    "id", "first_name", "last_name"
                )
            ),
            "driver_queue": [
                {
                    "id": p.user_id,
                    "name": str(p.user),
                    "status": p.status,
                    "submitted_at": p.submitted_at,
                    "case_at": p.submitted_at or p.updated_at,
                }
                for p in DriverProfile.objects.select_related("user")
                .filter(status__in=["submitted", "rejected"])
                .order_by(*dossier_order("submitted", DRIVER_CASE_TIME))[:100]
            ],
        }
    )


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentRecord
        fields = ["id", "amount", "reference", "created_at"]
        read_only_fields = ["id", "created_at"]
        extra_kwargs = {"reference": {"min_length": 5}}


@extend_schema(request=PaymentSerializer, responses=PaymentSerializer)
@api_view(["POST"])
@transaction.atomic
def record_payment(request, pk):
    if request.user.role != "operator":
        raise PermissionDenied()
    invoice = get_object_or_404(Invoice.objects.select_for_update(), pk=pk)
    serializer = PaymentSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    paid = invoice.payments.aggregate(n=Sum("amount"))["n"] or (
        invoice.amount if invoice.status == "paid" else 0
    )
    if serializer.validated_data["amount"] > invoice.amount - paid:
        raise ValidationError("مبلغ بیشتر از مانده صورتحساب است.")
    if invoice.payments.filter(
        reference=serializer.validated_data["reference"]
    ).exists():
        raise ValidationError("این مرجع قبلاً ثبت شده است.")
    obj = serializer.save(invoice=invoice, actor=request.user)
    if paid + obj.amount == invoice.amount:
        invoice.status = "paid"
        invoice.reference = obj.reference
        invoice.paid_at = timezone.now()
        invoice.save()
    audit(
        request.user,
        "invoice.payment",
        invoice,
        {"amount": obj.amount, "reference": obj.reference},
    )
    return Response(serializer.data, status=201)
