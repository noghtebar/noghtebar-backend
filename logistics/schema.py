from rest_framework import serializers


class LoginRequest(serializers.Serializer):
    remember = serializers.BooleanField(required=False)
    code = serializers.CharField(required=False, allow_blank=True, max_length=6)
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)
    role = serializers.ChoiceField(
        choices=["owner", "driver", "operator", "inspector"], required=False
    )


class PasswordRequest(serializers.Serializer):
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True)


class TransitionRequest(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=[
            "approved",
            "en_route_pickup",
            "arrived_pickup",
            "loading",
            "waybill",
            "in_transit",
            "near_destination",
            "on_hold",
            "delivered",
            "completed",
            "cancelled",
        ]
    )
    note = serializers.CharField(required=False, max_length=1000, allow_blank=True)


class AssignInspectorRequest(serializers.Serializer):
    inspector = serializers.IntegerField(min_value=1)


class AssignRequest(AssignInspectorRequest):
    driver = serializers.IntegerField(min_value=1)


class SettlementRequest(serializers.Serializer):
    reference = serializers.CharField(min_length=5, max_length=100)


class VerifyRequest(serializers.Serializer):
    verified = serializers.BooleanField()


class UploadRequest(serializers.Serializer):
    file = serializers.FileField()


class DetailResponse(serializers.Serializer):
    detail = serializers.CharField()


class PhoneCodeResponse(DetailResponse):
    expires_in = serializers.IntegerField()
    demo_code = serializers.CharField(required=False)


class CsrfResponse(serializers.Serializer):
    csrfToken = serializers.CharField()
    demo_enabled = serializers.BooleanField()
    local_login_codes = serializers.BooleanField()


class HealthResponse(serializers.Serializer):
    status = serializers.CharField()
    service = serializers.CharField()
    database = serializers.CharField()


class TrackingResponse(serializers.Serializer):
    code = serializers.CharField()
    origin = serializers.CharField()
    destination = serializers.CharField()
    status = serializers.CharField()
    updated_at = serializers.DateTimeField()
