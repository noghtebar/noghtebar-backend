import logging
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from logistics.driver_flow import loopback_development
from logistics.models import RealtimeEvent, User
from logistics.realtime import deliver
from logistics.push import deliver_push
from logistics.sms import send_document_rejection_sms

logger = logging.getLogger(__name__)


def deliver_document_rejection(event):
    if loopback_development():
        return
    document = {"driver": "مدارک رانندگی", "owner": "مدارک احراز هویت"}.get(event.channel)
    phone = User.objects.filter(pk=event.user_id, is_active=True).values_list("phone", flat=True).first()
    if not document or not phone:
        return
    result = send_document_rejection_sms(phone, document)
    if not result.get("sent"):
        raise RuntimeError(f"Document rejection SMS failed: {result.get('error', 'unavailable')}")


def drain(push=False):
    now = timezone.now()
    ready = RealtimeEvent.objects.filter(available_at__lte=now)
    ready = ready.filter(kind="push.notification") if push else ready.exclude(kind="push.notification")
    for event in ready.order_by("available_at", "pk")[:100]:
        lease = timezone.now() + timedelta(minutes=2)
        if not ready.filter(pk=event.pk).update(available_at=lease):
            continue
        claimed = RealtimeEvent.objects.filter(pk=event.pk, available_at=lease)
        try:
            if push:
                deliver_push(event)
            elif event.kind == "sms.document_rejected":
                deliver_document_rejection(event)
            else:
                deliver(event)
        except Exception:
            logger.exception("Realtime delivery failed for event %s", event.pk)
            if push and event.attempts >= 9:
                claimed.delete()
                continue
            claimed.update(
                attempts=event.attempts + 1,
                available_at=timezone.now() + timedelta(seconds=2 ** min(event.attempts + 1, 8)),
            )
        else:
            if claimed.delete()[0]:
                age = (timezone.now() - event.created_at).total_seconds()
                if age >= 5:
                    logger.warning("Delayed %s event %s processed after %.1fs", event.kind, event.pk, age)


class Command(BaseCommand):
    help = "Deliver committed portal events and transactional SMS, or browser push notifications with --push."

    def add_arguments(self, parser):
        parser.add_argument("--push", action="store_true")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            drain(push=options["push"])
            time.sleep(0.5)
