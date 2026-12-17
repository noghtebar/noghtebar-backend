import asyncio
import json
import logging
from time import monotonic
from contextlib import suppress
from importlib import import_module
from urllib.parse import urlsplit

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.conf import settings
from django.contrib.auth import get_user
from django.contrib.auth.models import AnonymousUser
from django.http import HttpRequest

from .models import Complaint, Shipment, Ticket
from .local_panels import LOOPBACK
from .realtime import PANEL_EVENTS, chat_group, user_group
from .session_policy import session_expired

logger = logging.getLogger(__name__)


def allowed_origin(scope):
    headers = dict(scope["headers"])
    origin = headers.get(b"origin", b"").decode("latin-1")
    host = headers.get(b"host", b"").decode("latin-1").lower()
    origins = {url: role for role, url in settings.ROLE_ORIGINS.items()}
    if not settings.MULTI_APP:
        origins[settings.APP_PUBLIC_URL] = None
        if settings.DEBUG:
            origins.update({"http://localhost:3001": None, "http://127.0.0.1:3001": None})
    if origin in origins and urlsplit(origin).netloc.lower() == host:
        return True, origins[origin]
    local_role = scope.get("local_panel_role")
    if local_role:
        # Next's local rewrite sends the backend Host and the original forwarded Host.
        forwarded_host = headers.get(b"x-forwarded-host", b"").decode("latin-1").lower()
        try:
            source = urlsplit(origin)
        except ValueError:
            return False, None
        if (
            source.scheme in {"http", "https"}
            and source.hostname in LOOPBACK
            and source.netloc in {host, forwarded_host}
        ):
            return True, local_role
    return False, None


@database_sync_to_async
def current_user(session_key):
    request = HttpRequest()
    store = import_module(settings.SESSION_ENGINE).SessionStore
    request.session = store(session_key=session_key)
    user = get_user(request)
    if user.is_authenticated and session_expired(request.session, user):
        return AnonymousUser()
    return user


@database_sync_to_async
def can_receive(user, payload):
    kind = payload["type"]
    if kind in PANEL_EVENTS or kind in {"notifications.changed", "shipment.access.changed"}:
        return True
    if kind in {"ticket.changed", "complaint.changed"}:
        model = Ticket if kind == "ticket.changed" else Complaint
        return user.role == "operator" or model.objects.filter(
            pk=payload["resource_id"], user_id=user.pk
        ).exists()
    if user.role == "operator":
        return "dispatch" in user.capabilities and Shipment.objects.filter(
            pk=payload["resource_id"]
        ).exists()
    channel = payload["channel"]
    filters = {"pk": payload["resource_id"]}
    if user.role == "driver" and channel == "driver_operator":
        return Shipment.objects.filter(**filters, driver_id=user.pk).exists()
    if user.role == "owner" and channel == "owner_operator":
        return Shipment.objects.filter(**filters, owner_id=user.pk).exists()
    return False


class PortalEvents(AsyncJsonWebsocketConsumer):
    group = None
    watchdog = None
    chat = None
    last_subscription = 0.0

    async def connect(self):
        valid, self.role = allowed_origin(self.scope)
        self.role = self.role or self.scope.get("local_panel_role")
        user = self.scope["user"]
        if not valid or not user.is_authenticated or not user.is_active or (
            self.role and user.role != self.role
        ):
            await self.close(4403)
            return
        if session_expired(self.scope["session"], user):
            await self.close(4401)
            return
        self.group = user_group(user.pk)
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()
        await self.send_json({"v": 1, "type": "ready"})
        self.watchdog = asyncio.create_task(self.check_session())

    async def authenticated_user(self):
        user = await current_user(self.scope["session"].session_key)
        if (
            user.pk != self.scope["user"].pk or not user.is_active
            or (self.role and user.role != self.role)
        ):
            await self.close(4401)
            return None
        return user

    async def check_session(self):
        while True:
            await asyncio.sleep(30)
            try:
                if not await self.authenticated_user():
                    return
                await self.channel_layer.group_add(self.group, self.channel_name)
                if self.chat:
                    await self.channel_layer.group_add(self.chat, self.channel_name)
            except Exception:
                logger.exception("Portal session check failed")
                await self.close(1011)
                return

    async def portal_event(self, event):
        payload = event["payload"]
        if payload["type"] == "shipment.messages.changed" and self.chat != chat_group(
            payload["resource_id"], payload["channel"]
        ):
            return
        user = await self.authenticated_user()
        if user and await can_receive(user, payload):
            await self.send_json(payload)

    async def receive(self, text_data=None, bytes_data=None):
        now = monotonic()
        if now - self.last_subscription < 0.1:
            await self.close(1008)
            return
        self.last_subscription = now
        try:
            data = json.loads(text_data or "")
        except ValueError:
            await self.close(1003)
            return
        if not isinstance(data, dict) or data.get("type") != "chat.subscribe":
            await self.close(1003)
            return
        identifier = data.get("resource_id")
        channel = data.get("channel")
        user = await self.authenticated_user()
        if not user:
            return
        if self.chat:
            await self.channel_layer.group_discard(self.chat, self.channel_name)
            self.chat = None
        if identifier is None:
            return
        if (
            type(identifier) is not int or not 1 <= identifier <= 2**63 - 1
            or channel not in ("driver_operator", "owner_operator")
        ):
            await self.close(1008)
            return
        payload = {
            "v": 1, "type": "shipment.messages.changed",
            "resource_id": identifier, "channel": channel,
        }
        if await can_receive(user, payload):
            self.chat = chat_group(identifier, channel)
            await self.channel_layer.group_add(self.chat, self.channel_name)
            await self.send_json({**payload, "type": "chat.subscribed"})

    async def disconnect(self, code):
        if self.watchdog:
            self.watchdog.cancel()
            with suppress(asyncio.CancelledError):
                await self.watchdog
        for group in (self.group, self.chat):
            if group:
                await self.channel_layer.group_discard(group, self.channel_name)
