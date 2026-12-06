import base64
import binascii
import hashlib
import json
import logging
import re
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from django.contrib.auth.signals import user_logged_out
from django.dispatch import receiver
from pywebpush import WebPushException, webpush
from rest_framework import serializers
from rest_framework.decorators import api_view
from rest_framework.response import Response

from .models import Notification, PortalPushSubscription

logger = logging.getLogger(__name__)
PUSH_HOSTS = {"fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com"}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def enabled():
    return all((settings.PUSH_PUBLIC_KEY, settings.PUSH_PRIVATE_KEY, settings.PUSH_SUBJECT))


def valid_endpoint(endpoint):
    try:
        url = urlsplit(endpoint)
        return (
            url.scheme == "https" and url.netloc in PUSH_HOSTS
            and bool(url.path.strip("/")) and not url.fragment
            and not re.search(r"[\s\\]", endpoint)
        )
    except ValueError:
        return False


class SubscriptionInput(serializers.Serializer):
    endpoint = serializers.CharField(max_length=2048)
    p256dh = serializers.RegexField(r"^[A-Za-z0-9_-]{87}$")
    auth = serializers.RegexField(r"^[A-Za-z0-9_-]{22}$")

    def validate(self, fields):
        if not valid_endpoint(fields["endpoint"]):
            raise serializers.ValidationError("نشانی سرویس اعلان پشتیبانی نمی‌شود.")
        try:
            key = base64.urlsafe_b64decode(fields["p256dh"] + "=")
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key)
            base64.urlsafe_b64decode(fields["auth"] + "==")
        except (ValueError, binascii.Error):
            raise serializers.ValidationError("کلید اشتراک اعلان معتبر نیست.")
        return fields


@api_view(["GET", "POST", "DELETE"])
def subscriptions(request):
    session_key = request.session.session_key
    if not session_key:
        return Response(status=403)
    session_hash = digest(session_key)
    active = PortalPushSubscription.objects.filter(user=request.user, session_hash=session_hash)
    if request.method == "GET":
        return Response({
            "public_key": settings.PUSH_PUBLIC_KEY if enabled() else "",
            "registered": active.exists(),
        })
    if request.method == "DELETE":
        active.delete()
        return Response(status=204)
    if not enabled():
        return Response(status=503)
    serializer = SubscriptionInput(data=request.data)
    serializer.is_valid(raise_exception=True)
    fields = serializer.validated_data
    PortalPushSubscription.objects.update_or_create(
        endpoint_hash=digest(fields["endpoint"]),
        defaults={**fields, "user": request.user, "session_hash": session_hash},
    )
    return Response(status=204)


@receiver(user_logged_out)
def remove_session_subscriptions(sender, request, user, **kwargs):
    key = request.session.session_key if request else None
    if user and key:
        PortalPushSubscription.objects.filter(user=user, session_hash=digest(key)).delete()


class NoRedirectSession(requests.Session):
    def post(self, url, **kwargs):
        return super().post(url, allow_redirects=False, **kwargs)


def deliver_push(event):
    subscription = PortalPushSubscription.objects.filter(pk=event.subscription_id, user_id=event.user_id, user__is_active=True).first()
    if not enabled() or not subscription or not valid_endpoint(subscription.endpoint):
        return
    if not Notification.objects.filter(pk=event.resource_id, user_id=subscription.user_id, acknowledged_at__isnull=True).exclude(
        read=True, acknowledge_by__isnull=True
    ).exists():
        return
    try:
        with NoRedirectSession() as session:
            response = webpush(
                {"endpoint": subscription.endpoint, "keys": {
                    "p256dh": subscription.p256dh, "auth": subscription.auth,
                }},
                data=json.dumps({"event_id": event.pk}),
                vapid_private_key=settings.PUSH_PRIVATE_KEY,
                vapid_claims={"sub": settings.PUSH_SUBJECT},
                ttl=3600, timeout=8, requests_session=session,
                headers={"Topic": f"notice-{event.pk}"},
            )
            if not 200 <= response.status_code < 300:
                logger.warning("Push provider returned status %s for event %s", response.status_code, event.pk)
    except WebPushException as error:
        status = error.response.status_code if error.response is not None else None
        if status in {404, 410}:
            PortalPushSubscription.objects.filter(pk=subscription.pk, session_hash=subscription.session_hash).delete()
            return
        if status and 400 <= status < 500 and status not in {408, 429}:
            logger.warning("Push provider rejected event %s with status %s", event.pk, status)
            return
        raise RuntimeError(f"Push provider error ({status})") from None
    except requests.RequestException:
        raise RuntimeError("Push provider connection failed") from None
