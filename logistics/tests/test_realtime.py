import asyncio
import json
from unittest.mock import patch

from asgiref.testing import ApplicationCommunicator
from channels.db import database_sync_to_async
from django.conf import settings
from django.db import transaction
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from config.asgi import application
from logistics.management.commands.deliver_realtime import drain
from logistics.models import Notification, PortalPushSubscription, RealtimeEvent, Shipment, ShipmentMessage, User
from logistics.realtime import enqueue, notify_one
from logistics.services import replace_driver


@override_settings(
    MULTI_APP=True,
    SITE_PUBLIC_URL="http://site.test",
    ROLE_ORIGINS={"driver": "http://driver.test", "operator": "http://admin.test", "owner": "http://owner.test"},
    ALLOWED_HOSTS=["driver.test", "admin.test"],
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class RealtimeTests(TransactionTestCase):
    def setUp(self):
        self.driver = User.objects.create_user(username="recipient", phone="09120000001", role="driver")
        self.other = User.objects.create_user(username="other", phone="09120000002", role="driver")
        self.operator = User.objects.create_user(
            username="staff", phone="09120000003", role="operator", is_staff=True, capabilities=["monitoring"]
        )

    def socket(self, client, host="driver.test", origin=None):
        cookie = client.cookies[settings.SESSION_COOKIE_NAME].value
        return ApplicationCommunicator(application, {
            "type": "websocket", "path": "/ws/v1/events/",
            "headers": [
                (b"host", host.encode()),
                (b"origin", (origin or f"http://{host}").encode()),
                (b"cookie", f"{settings.SESSION_COOKIE_NAME}={cookie}".encode()),
            ],
        })

    @override_settings(DEBUG=True, MULTI_APP=False, APP_PUBLIC_URL="http://127.0.0.1:3005")
    def test_local_socket_selects_role_cookie_through_the_frontend_proxy(self):
        owner = User.objects.create_user(username="owner", phone="09120000004", role="owner")
        owner_client, driver_client = Client(), Client()
        owner_client.force_login(owner)
        driver_client.force_login(self.driver)
        name = settings.SESSION_COOKIE_NAME
        owner_cookie = owner_client.cookies[name].value
        driver_cookie = driver_client.cookies[name].value

        async def scenario():
            cookies = f"{name}={driver_cookie}; {name}_owner={owner_cookie}; {name}_driver={driver_cookie}"
            headers = [
                (b"host", b"127.0.0.1:8002"),
                (b"x-forwarded-host", b"127.0.0.1:3005"),
                (b"origin", b"http://127.0.0.1:3005"),
                (b"cookie", cookies.encode()),
            ]
            for role, expected in (("owner", "websocket.accept"), ("driver", "websocket.accept"),
                                   ("inspector", "websocket.close")):
                tab = ApplicationCommunicator(application, {
                    "type": "websocket", "path": "/ws/v1/events/",
                    "query_string": f"panel={role}".encode(), "headers": headers,
                })
                await tab.send_input({"type": "websocket.connect"})
                self.assertEqual((await tab.receive_output())["type"], expected)
                await tab.send_input({"type": "websocket.disconnect", "code": 1000})
                await tab.wait()

        asyncio.run(scenario())

    def test_committed_admin_notification_reaches_only_recipient(self):
        clients = [Client(), Client(), Client()]
        for client, user in zip(clients, [self.driver, self.other, self.operator]):
            client.force_login(user)
        driver, other, admin = clients

        async def scenario():
            wrong_origin = self.socket(driver, origin="http://owner.test")
            await wrong_origin.send_input({"type": "websocket.connect"})
            self.assertEqual((await wrong_origin.receive_output())["type"], "websocket.close")
            await wrong_origin.send_input({"type": "websocket.disconnect", "code": 1000})
            await wrong_origin.wait()

            target, bystander = self.socket(driver), self.socket(other)
            for tab in (target, bystander):
                await tab.send_input({"type": "websocket.connect"})
                self.assertEqual((await tab.receive_output())["type"], "websocket.accept")
                self.assertEqual(json.loads((await tab.receive_output())["text"])["type"], "ready")

            response = await database_sync_to_async(admin.post)(
                "/django-admin/send-notification/",
                {"username": self.driver.username, "title": "Test", "body": "Private"},
                HTTP_HOST="admin.test",
            )
            self.assertEqual(response.status_code, 302)
            await database_sync_to_async(drain)()
            event = json.loads((await target.receive_output())["text"])
            self.assertEqual(event["type"], "notifications.changed")
            self.assertNotIn("body", event)
            self.assertTrue(await bystander.receive_nothing())
            summary = await database_sync_to_async(driver.get)(
                "/api/notifications/summary/", HTTP_HOST="driver.test"
            )
            notice = await Notification.objects.aget(user=self.driver, title="Test")
            self.assertEqual(summary.json(), {"unread": 1, "latest_unread_id": notice.pk})

            await database_sync_to_async(driver.post)(
                "/api/auth/logout/", HTTP_HOST="driver.test"
            )
            await database_sync_to_async(notify_one)(user=self.driver, title="After logout")
            await database_sync_to_async(drain)()
            self.assertEqual((await target.receive_output())["code"], 4401)
            for tab in (target, bystander):
                await tab.send_input({"type": "websocket.disconnect", "code": 1000})
                await tab.wait()

        asyncio.run(scenario())

    def test_rollback_and_retry(self):
        with transaction.atomic():
            notify_one(user=self.driver, title="Rolled back")
            transaction.set_rollback(True)
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(RealtimeEvent.objects.exists())
        notify_one(user=self.driver, title="Committed")
        with patch(
            "logistics.management.commands.deliver_realtime.deliver",
            side_effect=ConnectionError("Redis offline"),
        ), self.assertLogs(level="ERROR"):
            drain()
        self.assertEqual(RealtimeEvent.objects.get().attempts, 1)
        self.assertTrue(Notification.objects.exists())
        RealtimeEvent.objects.update(available_at=timezone.now())
        drain()
        self.assertFalse(RealtimeEvent.objects.exists())

    def test_chat_groups_follow_current_assignment(self):
        owner = User.objects.create_user(
            username="owner", phone="09120000004", role="owner",
        )
        shipment = Shipment.objects.create(
            owner=owner, driver=self.driver, weight=1, price=1000,
            pickup_date=timezone.localdate(),
        )
        driver_client, owner_client = Client(), Client()
        driver_client.force_login(self.driver)
        owner_client.force_login(owner)

        async def scenario():
            driver = self.socket(driver_client)
            owner_tab = self.socket(owner_client, host="owner.test")
            for tab, channel in ((driver, "driver_operator"), (owner_tab, "owner_operator")):
                await tab.send_input({"type": "websocket.connect"})
                self.assertEqual((await tab.receive_output())["type"], "websocket.accept")
                await tab.receive_output()
                await tab.send_input({"type": "websocket.receive", "text": json.dumps({
                    "type": "chat.subscribe", "resource_id": shipment.pk, "channel": channel,
                })})
                self.assertEqual(json.loads((await tab.receive_output())["text"])["type"], "chat.subscribed")

            async def dispatch():
                await database_sync_to_async(enqueue)(
                    "shipment.messages.changed", resource_id=shipment.pk, channel="driver_operator",
                )
                await database_sync_to_async(drain)()

            await dispatch()
            self.assertEqual(json.loads((await driver.receive_output())["text"])["channel"], "driver_operator")
            self.assertTrue(await owner_tab.receive_nothing())
            await Shipment.objects.filter(pk=shipment.pk).aupdate(driver=self.other)
            await dispatch()
            self.assertTrue(await driver.receive_nothing())
            for tab in (driver, owner_tab):
                await tab.send_input({"type": "websocket.disconnect", "code": 1000})
                await tab.wait()

        asyncio.run(scenario())

    @override_settings(PUSH_PUBLIC_KEY="public", PUSH_PRIVATE_KEY="private", PUSH_SUBJECT="mailto:test@example.test")
    def test_push_is_queued_for_only_the_recipient(self):
        for user in (self.driver, self.other):
            PortalPushSubscription.objects.create(
                user=user, endpoint_hash=str(user.pk), session_hash="test",
                endpoint=f"https://fcm.googleapis.com/fcm/send/{user.pk}",
            )
        notify_one(user=self.driver, title="Routine")
        notify_one(user=self.driver, title="Push", priority=Notification.Priority.OPERATIONAL)
        with patch("logistics.management.commands.deliver_realtime.deliver_push") as push:
            drain()
            self.assertFalse(push.called)
            drain(push=True)
            push.assert_called_once()
            event = push.call_args.args[0]
            self.assertEqual(event.user_id, self.driver.pk)
            self.assertEqual(event.subscription_id, self.driver.portalpushsubscription_set.get().pk)


    def test_urgent_acknowledgement_requires_recipient_and_is_idempotent(self):
        notice = notify_one(user=self.driver, title="Urgent", priority=Notification.Priority.URGENT)
        self.assertIsNotNone(notice.acknowledge_by)
        path = f"/api/notifications/{notice.pk}/acknowledge/"
        client = Client()
        client.force_login(self.other)
        self.assertEqual(client.post(path, HTTP_HOST="driver.test").status_code, 404)
        client.force_login(self.driver)
        client.post("/api/notifications/read_all/", HTTP_HOST="driver.test")
        notice.refresh_from_db()
        self.assertTrue(notice.read)
        self.assertIsNone(notice.acknowledged_at)
        first = client.post(path, HTTP_HOST="driver.test")
        second = client.post(path, HTTP_HOST="driver.test")
        self.assertEqual(first.status_code, 200)
        self.assertIsNotNone(first.json()["acknowledged_at"])
        self.assertEqual(first.json()["acknowledged_at"], second.json()["acknowledged_at"])


    def test_replacement_separates_previous_driver_history(self):
        shipment = Shipment.objects.create(
            owner=self.operator, driver=self.driver, weight=1, price=1000,
            pickup_date=timezone.localdate(), status="assigned",
        )
        old_message = ShipmentMessage.objects.create(
            shipment=shipment, author=self.driver, body="old private message",
            channel="driver_operator",
        )
        with patch("logistics.services.timezone.now", return_value=old_message.created_at):
            replace_driver(shipment.pk, self.operator, "Fixture reason")
        Shipment.objects.filter(pk=shipment.pk).update(driver=self.other, status="assigned")
        new_message = ShipmentMessage.objects.create(
            shipment=shipment, author=self.operator, body="new message",
            channel="driver_operator",
        )
        ShipmentMessage.objects.filter(pk=new_message.pk).update(created_at=old_message.created_at)
        client = Client()
        client.force_login(self.other)
        response = client.get(f"/api/shipments/{shipment.pk}/messages/", HTTP_HOST="driver.test")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["body"] for row in response.json()], ["new message"])
        self.assertTrue(shipment.messages.filter(body="old private message").exists())
