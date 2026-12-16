import logging
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from logistics.draft_photos import draft_photo_deadline
from logistics.models import DraftPhoto, RealtimeEvent
from logistics.realtime import deliver
from logistics.push import deliver_push

logger = logging.getLogger(__name__)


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
            (deliver_push if push else deliver)(event)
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
    help = "Deliver committed portal events to the WebSocket channel layer."

    def add_arguments(self, parser):
        parser.add_argument("--push", action="store_true")

    def handle(self, *args, **options):
        next_cleanup = 0
        while True:
            close_old_connections()
            if not options["push"] and time.monotonic() >= next_cleanup:
                DraftPhoto.objects.filter(created_at__lt=draft_photo_deadline()).delete()
                next_cleanup = time.monotonic() + 3600
            drain(push=options["push"])
            time.sleep(0.5)
