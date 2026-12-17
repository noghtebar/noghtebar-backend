import asyncio
import logging
import os
from contextlib import suppress

from channels.db import database_sync_to_async
from django.conf import settings

from channels.auth import AuthMiddleware
from channels.sessions import CookieMiddleware, SessionMiddleware
from channels.routing import ProtocolTypeRouter, URLRouter
from django.core.asgi import get_asgi_application
from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
from django.urls import path

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
# ASGI uses a separate thread context per request. Keeping those connections
# alive exhausts MySQL during bursts of panel and notification refreshes.
settings.DATABASES["default"]["CONN_MAX_AGE"] = 0
django_application = get_asgi_application()
if settings.DEBUG:
    django_application = ASGIStaticFilesHandler(django_application)

from logistics.consumers import PortalEvents
from logistics.local_panels import LocalPanelSocketCookies
from logistics.management.commands.deliver_realtime import drain


async def local_delivery():
    while True:
        try:
            await database_sync_to_async(drain)()
        except Exception:
            logging.getLogger(__name__).exception("Local realtime worker failed")
        await asyncio.sleep(0.5)


async def lifespan(scope, receive, send):
    worker = None
    while True:
        event = await receive()
        if event["type"] == "lifespan.startup":
            if settings.DEBUG and not os.getenv("REALTIME_REDIS_URL"):
                worker = asyncio.create_task(local_delivery())
            await send({"type": "lifespan.startup.complete"})
        elif event["type"] == "lifespan.shutdown":
            if worker:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
            await send({"type": "lifespan.shutdown.complete"})
            return

application = ProtocolTypeRouter({
    "lifespan": lifespan,
    "http": django_application,
    "websocket": CookieMiddleware(LocalPanelSocketCookies(SessionMiddleware(AuthMiddleware(URLRouter([
        path("ws/v1/events/", PortalEvents.as_asgi()),
    ]))))),
})
