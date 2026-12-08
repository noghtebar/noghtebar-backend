import tempfile
from datetime import timedelta
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from logistics.models import SmsOutbox, User
from logistics.tests.test_api import FreightTests


def png():
    output = BytesIO()
    Image.new("RGB", (8, 8), "white").save(output, format="PNG")
    return SimpleUploadedFile("seal.png", output.getvalue(), content_type="image/png")


@override_settings(MEDIA_ROOT=tempfile.gettempdir() + "/alamut-driver-flow")
class DriverFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        FreightTests.setUpTestData.__func__(cls)

    setUp = FreightTests.setUp
    as_role = FreightTests.as_role
    payload = FreightTests.payload
    shipment = FreightTests.shipment
    post = FreightTests.post
    inspection = FreightTests.inspection
    def test_accept_decline_and_one_active_trip(self):
        first = self.shipment(status="approved", vehicle_type="trailer")
        second = self.shipment(status="approved", vehicle_type="trailer")
        self.as_role("driver")
        self.assertEqual(self.post(f"shipments/{first.pk}/accept/", {}).status_code, 200)
        blocked = self.post(f"shipments/{second.pk}/accept/", {})
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("یک بار فعال", str(blocked.data))
        self.assertEqual(self.post(f"shipments/{second.pk}/decline/", {}).status_code, 200)
        listed = self.client.get("/api/shipments/?tab=offered")
        self.assertNotIn(second.pk, [row["id"] for row in listed.data["results"]])

    def test_phone_only_driver_can_browse_offers_but_cannot_accept(self):
        offer = self.shipment(
            status="approved", title="Visible offer",
            origin_lat=32.65, origin_lng=51.67,
            cargo_note="Private pickup notes",
        )
        self.shipment(status="approved", title="Expired offer", offer_expires_at=timezone.now() - timedelta(minutes=1))
        self.shipment(status="approved", title="Assigned offer", driver=self.users["driver"])
        self.shipment(status="pending", title="Unapproved offer")
        driver = User.objects.create_user(username="phone-driver", phone="09120000541", role="driver")
        self.client.force_authenticate(driver)

        dashboard = self.client.get("/api/dashboard/")
        self.assertEqual(dashboard.status_code, 200, dashboard.data)
        self.assertEqual(dashboard.data["driver"]["offered"], 1)
        listed = self.client.get("/api/shipments/?tab=offered")
        self.assertEqual([row["id"] for row in listed.data["results"]], [offer.pk])

        for path in (
            f"/api/shipments/{offer.pk}/",
            "/api/shipments/route-search/?origin=تهران",
            "/api/shipments/nearby/?lat=35.7&lng=51.4&band=50",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.data)
                row = response.data if isinstance(response.data, dict) else response.data[0]
                self.assertEqual(row["id"], offer.pk)
                self.assertTrue(row["destination_locked"])
                for field in (
                    "owner", "owner_name", "recipient_phone", "origin_address",
                    "destination_address", "origin_lat", "origin_zone", "cargo_note",
                    "waybill", "documents", "events",
                ):
                    self.assertNotIn(field, row)
        self.assertEqual(self.client.get(f"/api/shipments/{offer.pk}/messages/").status_code, 404)

        blocked = self.post(f"shipments/{offer.pk}/accept/", {})
        self.assertEqual(blocked.status_code, 403, blocked.data)
        self.assertEqual(blocked.data["code"], "driver_documents_required")
        self.assertIn("پرونده و مدارک من", blocked.data["detail"])
        offer.refresh_from_db()
        self.assertIsNone(offer.driver_id)

        self.assertEqual(self.post(f"shipments/{offer.pk}/decline/", {}).status_code, 200)
        self.assertEqual(self.client.get("/api/shipments/?tab=offered").data["count"], 0)

    def test_mission_tabs_and_province_route_filter(self):
        from_qom = self.shipment(status="approved", origin="قم", destination="چالوس")
        from_tehran = self.shipment(status="approved", origin="تهران", destination="ساری")
        self.shipment(status="approved", origin="قم", destination="یزد")
        active = self.shipment(status="assigned", driver=self.users["driver"])
        cancelled = self.shipment(status="cancelled", driver=self.users["driver"])
        delivered = self.shipment(status="delivered", driver=self.users["driver"])
        self.as_role("driver")
        path = "/api/shipments/route-search/"
        province = self.client.get(path, {"destination": "استان مازندران"})
        self.assertEqual({row["id"] for row in province.data}, {from_qom.pk, from_tehran.pk})
        city = self.client.get(path, {"destination": "ساری"})
        self.assertEqual([row["id"] for row in city.data], [from_tehran.pk])
        both = self.client.get(path, {"origin": "قم", "destination": "استان مازندران"})
        self.assertEqual([row["id"] for row in both.data], [from_qom.pk])

        listed = self.client.get("/api/shipments/?tab=active")
        self.assertEqual([row["id"] for row in listed.data["results"]], [active.pk])
        listed = self.client.get("/api/shipments/?tab=history")
        self.assertEqual({row["id"] for row in listed.data["results"]}, {cancelled.pk, delivered.pk})
        summary = self.client.get("/api/dashboard/").data["driver"]
        self.assertEqual((summary["active"], summary["history"]), (1, 2))

    def test_waybill_blocks_transit_until_photo(self):
        shipment = self.shipment(
            status="arrived_pickup",
            driver=self.users["driver"],
            inspector=self.users["inspector"],
        )
        self.assertEqual(self.inspection(shipment).status_code, 201)
        self.as_role("operator")
        issued = self.post(f"shipments/{shipment.pk}/waybill-issue/", {})
        self.assertEqual(issued.status_code, 200, issued.data)
        code = issued.data["code"]
        self.assertEqual(len(code), 4)
        self.as_role("driver")
        self.assertEqual(
            self.post(f"shipments/{shipment.pk}/transition/", {"status": "in_transit"}).status_code,
            400,
        )
        verified = self.post(f"shipments/{shipment.pk}/waybill-verify/", {"code": code})
        self.assertEqual(verified.status_code, 200, verified.data)
        self.assertTrue(verified.data["destination_locked"])
        self.as_role("operator")
        photo = self.client.post(
            f"/api/shipments/{shipment.pk}/waybill-photo/",
            {"file": png()},
            format="multipart",
        )
        self.assertEqual(photo.status_code, 200, photo.data)
        self.as_role("driver")
        moved = self.post(f"shipments/{shipment.pk}/transition/", {"status": "in_transit"})
        self.assertEqual(moved.status_code, 200, moved.data)
        self.assertFalse(moved.data["destination_locked"])
        self.assertIn(moved.data["destination_address"], ["Warehouse B"])

    def test_pod_requires_three_photos_and_code(self):
        shipment = self.shipment(
            status="near_destination",
            driver=self.users["driver"],
            inspector=self.users["inspector"],
        )
        self.as_role("driver")
        early = self.post(f"shipments/{shipment.pk}/pod/", {"code": "0000"})
        self.assertEqual(early.status_code, 400)
        self.post(f"shipments/{shipment.pk}/delivery-code/", {})
        sms = SmsOutbox.objects.filter(phone="09120000008").latest("id")
        code = sms.body.rsplit(":", 1)[-1].strip()
        for _ in range(3):
            uploaded = self.client.post(
                f"/api/shipments/{shipment.pk}/delivery-photos/",
                {"file": png()},
                format="multipart",
            )
            self.assertEqual(uploaded.status_code, 201, uploaded.data)
        done = self.post(f"shipments/{shipment.pk}/pod/", {"code": code})
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(done.data["status"], "delivered")
        self.assertEqual(done.data["pod"]["photo_count"], 3)
        photo_url = done.data["pod"]["photos"][0]["url"]
        self.assertIn("inline", self.client.get(photo_url + "?preview=1")["Content-Disposition"])
        self.assertIn("attachment", self.client.get(photo_url)["Content-Disposition"])
        self.as_role("inspector")
        self.assertEqual(self.client.get(photo_url + "?preview=1").status_code, 200)
        other = User.objects.create_user(username="other-owner", role="owner", phone="09120000991")
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(photo_url + "?preview=1").status_code, 404)

    def test_driver_avatar_uses_authenticated_photo_url(self):
        self.as_role("driver")
        response = self.client.post("/api/onboarding/avatar/", {"file": png()}, format="multipart")
        self.assertEqual(response.status_code, 200, response.data)
        url = response.data["user"]["avatar_url"]
        self.assertTrue(url.startswith("/api/auth/avatar/?v="))
        photo = self.client.get(url)
        self.assertEqual(photo.status_code, 200)
        self.assertEqual(photo["Content-Type"], "image/png")

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=False, DEMO_ENABLED=True, SMS_USERNAME="", SMS_PASSWORD="")
    def test_nearby_and_phone_login(self):
        self.shipment(status="approved", origin="تهران", destination="مشهد", vehicle_type="trailer")
        self.as_role("driver")
        nearby = self.client.get("/api/shipments/nearby/?lat=35.7&lng=51.4&band=50")
        self.assertEqual(nearby.status_code, 200, nearby.data)
        self.assertGreaterEqual(len(nearby.data), 1)
        self.assertLess(nearby.data[0]["distance_km"], 50)
        self.client.force_authenticate(user=None)
        asked = self.client.post("/api/auth/otp/request/", {"phone": "09120000001"}, format="json")
        self.assertEqual(asked.status_code, 200, asked.data)
        code = asked.data["demo_code"]
        verified = self.client.post(
            "/api/auth/otp/verify/",
            {"phone": "09120000001", "code": code, "remember": True, "role": "driver"},
            format="json",
        )
        self.assertEqual(verified.status_code, 200, verified.data)
        self.assertEqual(verified.data["role"], "driver")

    def test_sensitive_load_needs_inspector_before_move(self):
        shipment = self.shipment(status="assigned", driver=self.users["driver"], sensitive=True)
        self.as_role("driver")
        blocked = self.post(f"shipments/{shipment.pk}/transition/", {"status": "en_route_pickup"})
        self.assertEqual(blocked.status_code, 400)
        shipment.inspector = self.users["inspector"]
        shipment.save(update_fields=["inspector"])
        self.assertEqual(
            self.post(f"shipments/{shipment.pk}/transition/", {"status": "en_route_pickup"}).status_code,
            200,
        )

    def test_chat_between_driver_and_operator(self):
        shipment = self.shipment(status="assigned", driver=self.users["driver"])
        self.as_role("driver")
        sent = self.post(f"shipments/{shipment.pk}/messages/", {"body": "به بارگیری نزدیک می‌شوم"})
        self.assertEqual(sent.status_code, 200, sent.data)
        self.assertEqual(sent.data[-1]["body"], "به بارگیری نزدیک می‌شوم")
        self.as_role("owner")
        self.assertEqual(self.client.get(f"/api/shipments/{shipment.pk}/messages/").status_code, 403)
