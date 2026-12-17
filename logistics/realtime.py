from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.utils import timezone

from .models import Complaint, Notification, PortalPushSubscription, RealtimeEvent, Ticket, User
from .push import enabled as push_enabled


PANEL_EVENTS = {"profile.changed", "shipment.changed"}


def invalidate_panel(kind, user_ids, *, operators=False):
    events = [RealtimeEvent(kind=kind, user_id=user_id) for user_id in user_ids if user_id]
    if operators:
        events.append(RealtimeEvent(kind=kind))
    RealtimeEvent.objects.bulk_create(events)


def enqueue(kind, *, user_id=None, resource_id=None, channel=""):
    RealtimeEvent.objects.create(
        kind=kind, user_id=user_id, resource_id=resource_id, channel=channel
    )


@transaction.atomic
def notify_one(**fields):
    if fields.get("priority") == Notification.Priority.URGENT:
        fields.setdefault("acknowledge_by", timezone.now() + timedelta(minutes=30))
    notice = Notification.objects.create(**fields)
    enqueue("notifications.changed", user_id=notice.user_id)
    enqueue_push([notice])
    return notice


@transaction.atomic
def notify_document_rejection(user, *, title, reason):
    instructions = "جزئیات در «پرونده و مدارک من» است. برای اصلاح اطلاعات یا ارسال مدرک جدید به مرکز پشتیبانی پیام بفرستید."
    reason = reason.strip()[:500 - len(instructions) - 1]
    body = f"{reason}\n{instructions}" if reason else instructions
    notify_one(user=user, kind="document", title=title, body=body)


@transaction.atomic
def notify_many(notices):
    notices = list(notices)
    pushed = []
    routine = []
    with_push = push_enabled()
    for notice in notices:
        if with_push and notice.priority != Notification.Priority.ROUTINE:
            # MySQL does not populate primary keys on bulk_create.
            notice.save(force_insert=True)
            pushed.append(notice)
        else:
            routine.append(notice)
    Notification.objects.bulk_create(routine)
    RealtimeEvent.objects.bulk_create([
        RealtimeEvent(kind="notifications.changed", user_id=user_id)
        for user_id in {notice.user_id for notice in notices}
    ])

    enqueue_push(pushed)


def enqueue_push(notices):
    if not push_enabled():
        return
    notices = [notice for notice in notices if notice.priority != Notification.Priority.ROUTINE]
    if not notices:
        return
    by_user = {}
    for user_id, key in PortalPushSubscription.objects.filter(
        user_id__in={notice.user_id for notice in notices}
    ).values_list("user_id", "pk"):
        by_user.setdefault(user_id, []).append(key)
    RealtimeEvent.objects.bulk_create([
        RealtimeEvent(kind="push.notification", user_id=notice.user_id,
                      resource_id=notice.pk, subscription_id=key)
        for notice in notices for key in by_user.get(notice.user_id, ())
    ])


def user_group(user_id):
    return f"portal.user.{user_id}"


def chat_group(shipment_id, channel):
    return f"portal.chat.{shipment_id}.{channel}"


def recipients(kind, resource_id):
    if kind in PANEL_EVENTS:
        # Panel events carry no record ID or private data. Each read is authorized separately.
        return set(User.objects.filter(role=User.Role.OPERATOR, is_active=True).values_list("pk", flat=True))
    model = Ticket if kind == "ticket.changed" else Complaint
    member = model.objects.filter(pk=resource_id).values_list("user_id", flat=True).first()
    if member is None:
        return set()
    return {member} | set(
        User.objects.filter(role="operator", is_active=True).values_list("pk", flat=True)
    )


def deliver(event):
    layer = get_channel_layer()
    payload = {"v": 1, "event_id": event.pk, "type": event.kind}
    if event.resource_id:
        payload["resource_id"] = event.resource_id
    if event.channel:
        payload["channel"] = event.channel
    if event.kind == "shipment.messages.changed":
        groups = [chat_group(event.resource_id, event.channel)]
    else:
        ids = {event.user_id} if event.user_id else recipients(event.kind, event.resource_id)
        groups = [user_group(user_id) for user_id in ids]
    for group in groups:
        async_to_sync(layer.group_send)(group, {"type": "portal.event", "payload": payload})
