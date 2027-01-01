import base64
import tempfile, shutil
from datetime import timedelta
from io import BytesIO
from PIL import Image
from unittest.mock import patch
from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient
from logistics.models import *


@override_settings(ROOT_URLCONF="config.urls")
class FreightTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = {}
        for i, role in enumerate(["owner", "driver", "operator", "inspector"]):
            cls.users[role] = User.objects.create_user(
                username=role,
                password="StrongTest!2026",
                role=role,
                phone=f"0912000000{i}",
                first_name=role,
                verified=True,
            )
        cls.other = User.objects.create_user(
            username="other", role="owner", phone="09120000009"
        )
        DriverProfile.objects.create(
            user=cls.users["driver"],
            status="approved",
            license_expiry=timezone.localdate() + timedelta(days=365),
            insurance_expiry=timezone.localdate() + timedelta(days=365),
        )
        Vehicle.objects.create(
            driver=cls.users["driver"],
            kind="trailer",
            plate="test-plate",
            capacity=24,
            license_number="test-license",
        )
        cls.users["owner"].national_id = "1234567891"
        cls.users["owner"].postal_code = "1234567890"
        cls.users["owner"].save(update_fields=["national_id", "postal_code"])
        OwnerIdentity.objects.create(
            user=cls.users["owner"], id_type="national_card", status="approved"
        )

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.as_role("owner")

    def as_role(self, role):
        self.client.force_authenticate(self.users[role])

    def payload(self, **kwargs):
        return {
            "title": "Test cargo",
            "origin": "تهران",
            "destination": "مشهد",
            "origin_address": "Warehouse A",
            "destination_address": "Warehouse B",
            "recipient_name": "Test recipient",
            "recipient_phone": "09120000008",
            "weight": "10.00",
            "vehicle_type": "trailer",
            "price": 10000000,
            "cargo_value": 100000000,
            "pickup_date": str(timezone.localdate() + timedelta(days=2)),
            **kwargs,
        }

    def shipment(self, **kwargs):
        return Shipment.objects.create(
            owner=self.users["owner"], **self.payload(**kwargs)
        )

    def post(self, path, data):
        return self.client.post("/api/" + path, data, format="json")

    def test_owner_create_records_pending_without_notifying_until_approval(self):
        r = self.post("shipments/", self.payload())
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["status"], "pending")
        s = Shipment.objects.get(pk=r.data["id"])
        self.assertEqual(s.owner, self.users["owner"])
        self.assertEqual(s.events.count(), 1)
        self.assertFalse(Notification.objects.filter(shipment=s, user=s.owner).exists())
        owner_events = RealtimeEvent.objects.filter(user_id=s.owner_id)
        self.assertTrue(owner_events.filter(kind="shipment.changed").exists())
        self.assertFalse(owner_events.filter(kind="notifications.changed").exists())
        self.assertTrue(AuditLog.objects.filter(action="shipment.pending").exists())
        self.as_role("operator")
        approved = self.post(f"shipments/{s.pk}/transition/", {"status": "approved"})
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertTrue(Notification.objects.filter(shipment=s, user=s.owner).exists())

    def test_draft_photos_bind_to_their_owner_and_purpose(self):
        output = BytesIO()
        Image.new("RGB", (2, 2), "white").save(output, format="PNG")
        image = output.getvalue()

        def upload(path, name):
            return self.client.post(path, {"file": SimpleUploadedFile(name, image)}, format="multipart")

        base = "/api/draft-photos/shipment/"
        staged = upload(base, "draft.png")
        self.assertEqual(staged.status_code, 201, staged.data)
        token = staged.data["id"]
        preview = self.client.get(staged.data["preview_url"])
        self.assertEqual(preview["Content-Type"], "image/png")
        self.assertEqual(preview.content, image)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(staged.data["preview_url"]).status_code, 404)
        self.assertEqual(upload(f"{base}{token}/", "other.png").status_code, 404)
        self.as_role("owner")
        replaced = upload(f"{base}{token}/", "replacement.png")
        self.assertEqual(replaced.status_code, 201, replaced.data)
        self.assertEqual(replaced.data["id"], token)
        bad = self.post("complaints/", {
            "type": "other", "description": "شرح آزمایشی شکایت", "photo_tokens": [token],
        })
        self.assertEqual(bad.status_code, 400, bad.data)
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            created = self.post("shipments/", {**self.payload(), "photo_tokens": [token]})
            self.assertEqual(created.status_code, 201, created.data)
            self.assertEqual(Document.objects.get(shipment_id=created.data["id"]).name, "replacement.png")
            repeated = self.post("shipments/", {**self.payload(), "photo_tokens": [token]})
            self.assertEqual(repeated.status_code, 400, repeated.data)

    def test_owner_route_history_and_recipient_choice_are_private(self):
        response = self.post("shipments/", self.payload(recipient_is_self=False))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["recipient_is_self"], False)
        self.shipment()
        history = self.client.get("/api/shipments/recent-places/")
        self.assertEqual(history.status_code, 200, history.data)
        self.assertEqual(history.data["origin"], [{"name": "تهران", "province": ""}])
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get("/api/shipments/recent-places/").data["origin"], [])
        self.as_role("driver")
        self.assertEqual(self.client.get("/api/shipments/recent-places/").status_code, 403)

    def test_phone_only_owner_can_browse_but_cannot_create_until_approved(self):
        self.client.force_authenticate(self.other)
        for path in ("dashboard/", "shipments/", "invoices/", "tickets/", "notifications/", "addresses/", "owner-identity/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get("/api/" + path).status_code, 200)

        account = self.client.get("/api/auth/me/").data
        self.assertIn("پرونده و مدارک من", account["owner_shipment_block"])
        blocked = self.post("shipments/", self.payload(title="Phone-only shipment"))
        self.assertEqual(blocked.status_code, 400, blocked.data)
        self.assertEqual(blocked.data["code"], "owner_documents_required")
        self.assertEqual(blocked.data["detail"], account["owner_shipment_block"])
        self.assertFalse(Shipment.objects.filter(owner=self.other).exists())

        saved = self.client.patch("/api/auth/me/", {
            "national_id": "0912000007", "postal_code": "1419733111",
        }, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        identity = OwnerIdentity.objects.create(user=self.other, id_type="national_card", status="pending")
        self.other.refresh_from_db()
        self.assertEqual(self.client.get("/api/auth/me/").data["owner_shipment_block"], account["owner_shipment_block"])
        self.assertEqual(self.post("shipments/", self.payload()).status_code, 400)

        identity.status = "approved"
        identity.save(update_fields=["status"])
        self.other.refresh_from_db()
        self.assertEqual(self.client.get("/api/auth/me/").data["owner_shipment_block"], "")
        self.assertEqual(self.post("shipments/", self.payload()).status_code, 201)

    def test_owner_cannot_impersonate_or_set_status(self):
        r = self.post(
            "shipments/",
            self.payload(
                owner=self.other.pk, status="completed", driver=self.users["driver"].pk
            ),
        )
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["owner"], self.users["owner"].pk)
        self.assertEqual(r.data["status"], "pending")
        self.assertIsNone(r.data["driver"])

    def test_driver_cannot_create(self):
        self.as_role("driver")
        self.assertEqual(self.post("shipments/", self.payload()).status_code, 403)

    def test_inspector_cannot_create(self):
        self.as_role("inspector")
        self.assertEqual(self.post("shipments/", self.payload()).status_code, 403)

    def test_invalid_amount_and_weight(self):
        for data in [
            self.payload(price=0),
            self.payload(weight=0),
            self.payload(price=-1),
            self.payload(cargo_value=-1),
            self.payload(cargo_value="صد میلیون"),
            self.payload(recipient_name="گیرنده ۲"),
        ]:
            self.assertEqual(self.post("shipments/", data).status_code, 400)

    def test_owner_can_register_without_a_fare_and_driver_can_accept_directly(self):
        data = self.payload()
        del data["price"]
        response = self.post("shipments/", data)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(response.data["price"])
        shipment_id = response.data["id"]

        self.as_role("operator")
        approval = self.post(f"shipments/{shipment_id}/transition/", {"status": "approved"})
        self.assertEqual(approval.status_code, 200, approval.data)

        self.as_role("driver")
        accepted = self.post(f"shipments/{shipment_id}/accept/", {})
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(accepted.data["driver"], self.users["driver"].pk)
        self.assertEqual(accepted.data["status"], "assigned")
        self.assertIsNone(accepted.data["price"])

    def test_past_pickup_rejected(self):
        self.assertEqual(
            self.post(
                "shipments/",
                self.payload(pickup_date=str(timezone.localdate() - timedelta(days=1))),
            ).status_code,
            400,
        )

    def test_same_cities_rejected(self):
        self.assertEqual(
            self.post("shipments/", self.payload(destination="تهران")).status_code, 400
        )

    def test_bad_recipient_phone(self):
        self.assertEqual(
            self.post("shipments/", self.payload(recipient_phone="123")).status_code,
            400,
        )

    def test_owner_cannot_see_other_owner(self):
        s = self.shipment()
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(f"/api/shipments/{s.pk}/").status_code, 404)
        self.assertEqual(self.client.get("/api/shipments/").data["count"], 0)

    def test_inspector_only_assigned(self):
        s = self.shipment()
        self.as_role("inspector")
        self.assertEqual(self.client.get(f"/api/shipments/{s.pk}/").status_code, 404)

    def test_driver_market_redacts_contacts_and_documents(self):
        s = self.shipment(status="approved")
        self.as_role("driver")
        r = self.client.get(f"/api/shipments/{s.pk}/")
        self.assertEqual(r.status_code, 200)
        for key in [
            "origin_address",
            "destination_address",
            "recipient_phone",
            "recipient_name",
            "documents",
            "notes",
        ]:
            self.assertNotIn(key, r.data)

    def test_driver_cannot_see_pending(self):
        s = self.shipment()
        self.as_role("driver")
        self.assertEqual(self.client.get(f"/api/shipments/{s.pk}/").status_code, 404)

    def test_expired_driver_keeps_assigned_trip_and_can_only_preview_market(self):
        driver = self.users["driver"]
        market = self.shipment(status="approved")
        assigned = self.shipment(status="assigned", driver=driver)
        DriverProfile.objects.filter(user=driver).update(
            license_expiry=timezone.localdate()
        )
        driver.refresh_from_db()
        self.as_role("driver")
        self.assertFalse(self.client.get("/api/auth/me/").data["driver_market_enabled"])
        preview = self.client.get(f"/api/shipments/{market.pk}/")
        self.assertEqual(preview.status_code, 200)
        self.assertNotIn("recipient_phone", preview.data)
        blocked = self.post(f"shipments/{market.pk}/accept/", {})
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.data["code"], "driver_documents_required")
        self.assertEqual(self.client.get(f"/api/shipments/{assigned.pk}/").status_code, 200)

    def test_edit_only_pending(self):
        s = self.shipment()
        url = f"/api/shipments/{s.pk}/"
        r = self.client.patch(url, {"title": "Updated"}, format="json")
        self.assertEqual(r.status_code, 200)
        s.status = "approved"
        s.save()
        self.assertEqual(
            self.client.patch(url, {"title": "No"}, format="json").status_code, 403
        )

    def test_no_delete_endpoint(self):
        self.assertEqual(
            self.client.delete(f"/api/shipments/{self.shipment().pk}/").status_code, 405
        )

    def test_owner_cannot_approve(self):
        s = self.shipment()
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "approved"}
            ).status_code,
            403,
        )

    def test_skipping_stages_rejected(self):
        s = self.shipment()
        self.as_role("operator")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "delivered"}
            ).status_code,
            400,
        )

    def assign(self, s):
        self.as_role("operator")
        return self.post(
            f"shipments/{s.pk}/assign/",
            {
                "driver": self.users["driver"].pk,
                "inspector": self.users["inspector"].pk,
            },
        )

    def test_assign_requires_approval(self):
        self.assertEqual(self.assign(self.shipment()).status_code, 400)

    def test_assign_requires_verified_driver(self):
        self.users["driver"].verified = False
        self.users["driver"].save()
        self.assertEqual(self.assign(self.shipment(status="approved")).status_code, 400)

    def test_assign_rejects_capacity(self):
        self.assertEqual(
            self.assign(self.shipment(status="approved", weight=30)).status_code, 400
        )

    def test_assign_rejects_kind(self):
        self.assertEqual(
            self.assign(
                self.shipment(status="approved", vehicle_type="truck")
            ).status_code,
            400,
        )

    def test_assign_rejects_unavailable(self):
        Vehicle.objects.filter(driver=self.users["driver"]).update(available=False)
        self.assertEqual(self.assign(self.shipment(status="approved")).status_code, 400)

    def test_double_booking_rejected(self):
        self.assertEqual(self.assign(self.shipment(status="approved")).status_code, 200)
        self.assertEqual(self.assign(self.shipment(status="approved")).status_code, 400)

    def test_owner_cannot_assign(self):
        s = self.shipment(status="approved")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/assign/",
                {
                    "driver": self.users["driver"].pk,
                    "inspector": self.users["inspector"].pk,
                },
            ).status_code,
            403,
        )

    def test_assignment_without_fare_ignores_archived_offer(self):
        shipment = self.shipment(status="approved", price=None)
        old_offer = Offer.objects.create(shipment=shipment, driver=self.users["driver"], amount=9000000)
        response = self.assign(shipment)
        self.assertEqual(response.status_code, 200, response.data)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "assigned")
        self.assertIsNone(shipment.price)
        self.assertTrue(Offer.objects.filter(pk=old_offer.pk).exists())

    def test_fare_negotiation_endpoints_are_removed(self):
        shipment = self.shipment(status="approved", operator_price=2500000, price_status="proposed")
        actions = [
            ("driver", "offer", {"amount": 9000000}),
            ("operator", "operator-price", {"amount": 2500000}),
            ("owner", "price-response", {"accept": True}),
        ]
        for role, action, data in actions:
            self.as_role(role)
            self.assertEqual(self.post(f"shipments/{shipment.pk}/{action}/", data).status_code, 404)
        response = self.client.get(f"/api/shipments/{shipment.pk}/")
        for field in ("offers", "operator_price", "price_status"):
            self.assertNotIn(field, response.data)
        shipment.refresh_from_db()
        self.assertEqual(shipment.price, 10000000)

    def test_completion_without_fare_creates_no_invoice(self):
        shipment = self.shipment(
            status="delivered", price=None,
            driver=self.users["driver"], inspector=self.users["inspector"],
        )
        inspected = self.inspection(shipment, "delivery")
        self.assertEqual(inspected.status_code, 201, inspected.data)
        self.as_role("owner")
        completed = self.post(f"shipments/{shipment.pk}/transition/", {"status": "completed"})
        self.assertEqual(completed.status_code, 200, completed.data)
        self.assertEqual(completed.data["status"], "completed")
        self.assertIsNone(completed.data["price"])
        self.assertFalse(Invoice.objects.filter(shipment=shipment).exists())

    def test_driver_cannot_cancel_market_cargo(self):
        s = self.shipment(status="approved")
        self.as_role("driver")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "cancelled", "note": "no"}
            ).status_code,
            403,
        )

    def test_cancellation_requires_reason(self):
        s = self.shipment()
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "cancelled"}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/",
                {"status": "cancelled", "note": "Changed plan"},
            ).status_code,
            200,
        )

    def test_owner_cannot_cancel_in_transit(self):
        s = self.shipment(status="in_transit")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "cancelled", "note": "no"}
            ).status_code,
            400,
        )

    def issue_waybill(self, s):
        self.as_role("operator")
        sent = self.post(f"shipments/{s.pk}/waybill/", {"action": "send"})
        self.as_role("driver")
        self.post(
            f"shipments/{s.pk}/waybill/",
            {"action": "confirm", "code": sent.data["waybill_code"]},
        )
        self.as_role("operator")
        photo = SimpleUploadedFile(
            "waybill.png",
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
            ),
            content_type="image/png",
        )
        return self.client.post(
            f"/api/shipments/{s.pk}/waybill/",
            {"action": "photo", "photo": photo},
            format="multipart",
        )

    def inspection(self, s, stage="loading", passed=True):
        self.as_role("inspector")
        return self.post(
            f"shipments/{s.pk}/inspect/",
            {
                "stage": stage,
                "packaging_ok": passed,
                "weight_ok": True,
                "vehicle_ok": True,
                "seal_number": "SEAL-001",
            },
        )

    def test_full_freight_flow_and_settlement(self):
        s = self.shipment()
        self.as_role("operator")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "approved"}
            ).status_code,
            200,
        )
        self.assertEqual(self.assign(s).status_code, 200)
        self.as_role("driver")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "loading"}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "in_transit"}
            ).status_code,
            400,
        )
        self.assertEqual(self.inspection(s).status_code, 201)
        self.assertEqual(self.issue_waybill(s).status_code, 200)
        self.as_role("driver")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "in_transit"}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "delivered"}
            ).status_code,
            200,
        )
        self.as_role("owner")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "completed"}
            ).status_code,
            400,
        )
        self.assertEqual(self.inspection(s, "delivery").status_code, 201)
        self.as_role("owner")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "completed"}
            ).status_code,
            200,
        )
        invoice = Invoice.objects.get(shipment=s)
        self.assertEqual(invoice.amount, s.price)
        self.assertEqual(
            self.post(
                f"invoices/{invoice.pk}/settle/", {"reference": "BANK-001"}
            ).status_code,
            403,
        )
        self.as_role("operator")
        self.assertEqual(
            self.post(f"invoices/{invoice.pk}/settle/", {"reference": "a"}).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                f"invoices/{invoice.pk}/settle/", {"reference": "BANK-001"}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.post(
                f"invoices/{invoice.pk}/settle/", {"reference": "BANK-001"}
            ).status_code,
            400,
        )
        self.assertEqual(Invoice.objects.filter(shipment=s).count(), 1)

    def test_latest_failed_inspection_blocks_movement(self):
        s = self.shipment(
            status="loading",
            driver=self.users["driver"],
            inspector=self.users["inspector"],
        )
        self.inspection(s)
        self.inspection(s, passed=False)
        self.as_role("driver")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "in_transit"}
            ).status_code,
            400,
        )

    def test_inspection_cannot_fake_passed(self):
        s = self.shipment(status="loading", inspector=self.users["inspector"])
        r = self.inspection(s, passed=False)
        self.assertFalse(r.data["passed"])

    def test_inspection_wrong_phase_rejected(self):
        s = self.shipment(status="assigned", inspector=self.users["inspector"])
        self.assertEqual(self.inspection(s).status_code, 400)

    def test_inspection_only_inspector(self):
        s = self.shipment(status="loading", inspector=self.users["inspector"])
        self.as_role("operator")
        self.assertEqual(self.post(f"shipments/{s.pk}/inspect/", {}).status_code, 403)

    @override_settings(MEDIA_ROOT=tempfile.gettempdir() + "/alamut-tests-media")
    def test_upload_download_is_private(self):
        s = self.shipment()
        file = SimpleUploadedFile(
            "receipt.pdf",
            b"%PDF-1.4\nminimal test document",
            content_type="application/pdf",
        )
        r = self.client.post(
            f"/api/shipments/{s.pk}/documents/", {"file": file}, format="multipart"
        )
        self.assertEqual(r.status_code, 201, r.data)
        url = r.data["url"]
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        shutil.rmtree(tempfile.gettempdir() + "/alamut-tests-media", ignore_errors=True)

    def test_file_signature_and_extension_checked(self):
        s = self.shipment()
        for name, body in [
            ("evil.pdf", b"<script>bad</script>"),
            ("evil.html", b"%PDF-1.4"),
            ("evil.png", b"not png"),
        ]:
            r = self.client.post(
                f"/api/shipments/{s.pk}/documents/",
                {"file": SimpleUploadedFile(name, body)},
                format="multipart",
            )
            self.assertEqual(r.status_code, 400)

    def test_owner_can_replace_and_delete_each_shipment_photo(self):
        def image(name, color):
            output = BytesIO()
            Image.new("RGB", (2, 2), color).save(output, "PNG")
            return SimpleUploadedFile(name, output.getvalue(), content_type="image/png")

        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            shipment = self.shipment()
            endpoint = f"/api/shipments/{shipment.pk}/documents/"
            first = self.client.post(endpoint, {"file": image("first.png", "red")}, format="multipart")
            second = self.client.post(endpoint, {"file": image("second.png", "blue")}, format="multipart")
            self.assertEqual((first.status_code, second.status_code), (201, 201))
            self.assertNotEqual(first.data["id"], second.data["id"])
            path = f'/api/documents/{first.data["id"]}/photo/'
            preview = self.client.get(first.data["url"] + "&preview=1")
            self.assertEqual(preview["Content-Type"], "image/png")
            self.assertIn("inline", preview["Content-Disposition"])
            self.assertTrue(b"".join(preview.streaming_content).startswith(b"\x89PNG"))

            self.client.force_authenticate(self.other)
            self.assertEqual(self.client.delete(path).status_code, 404)
            self.as_role("driver")
            self.assertEqual(self.client.delete(path).status_code, 403)
            self.as_role("owner")
            self.assertEqual(self.client.patch(
                path, {"file": SimpleUploadedFile("receipt.pdf", b"%PDF-1.4")}, format="multipart",
            ).status_code, 400)
            old_file = Document.objects.get(pk=first.data["id"]).file
            with self.captureOnCommitCallbacks(execute=True):
                replaced = self.client.patch(path, {"file": image("new.png", "green")}, format="multipart")
            self.assertEqual(replaced.status_code, 200, replaced.data)
            self.assertEqual(replaced.data["id"], first.data["id"])
            self.assertNotEqual(replaced.data["url"], first.data["url"])
            self.assertFalse(old_file.storage.exists(old_file.name))
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.client.delete(path).status_code, 204)
            self.assertEqual(list(shipment.documents.values_list("name", flat=True)), ["second.png"])

    def test_market_driver_cannot_upload(self):
        s = self.shipment(status="approved")
        self.as_role("driver")
        self.assertEqual(
            self.client.post(
                f"/api/shipments/{s.pk}/documents/",
                {"file": SimpleUploadedFile("x.pdf", b"%PDF-1.4")},
                format="multipart",
            ).status_code,
            403,
        )

    def test_ticket_scope_reply_and_close(self):
        r = self.post(
            "tickets/",
            {"subject": "Help", "body": "Need assistance", "priority": "urgent"},
        )
        self.assertEqual(r.status_code, 201)
        pk = r.data["id"]
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(f"/api/tickets/{pk}/").status_code, 404)
        self.as_role("operator")
        self.assertEqual(
            self.post(f"tickets/{pk}/reply/", {"body": "We are here"}).status_code, 200
        )
        self.as_role("owner")
        self.assertEqual(self.post(f"tickets/{pk}/close/", {}).status_code, 200)
        self.assertEqual(
            self.post(f"tickets/{pk}/reply/", {"body": "closed"}).status_code, 400
        )

    def test_notifications_scoped_and_read(self):
        Notification.objects.create(user=self.other, title="Private")
        Notification.objects.create(user=self.users["owner"], title="Mine")
        Notification.objects.create(user=self.users["owner"], title="Already read", read=True)
        self.assertEqual(self.client.get("/api/notifications/").data["count"], 2)
        unread = self.client.get("/api/notifications/?unread=1").data
        self.assertEqual([notice["title"] for notice in unread["results"]], ["Mine"])
        self.post("notifications/read_all/", {})
        self.assertTrue(Notification.objects.get(title="Mine").read)
        self.assertFalse(Notification.objects.get(title="Private").read)
        self.assertEqual(self.client.get("/api/notifications/?unread=1").data["count"], 0)
        self.assertEqual(self.client.get("/api/notifications/").data["count"], 2)

    def test_team_and_operations_operator_only(self):
        for path in ["team/", "operations/"]:
            self.assertEqual(self.client.get("/api/" + path).status_code, 403)
        self.as_role("operator")
        self.assertEqual(self.client.get("/api/team/").status_code, 200)

    def test_verify_cannot_change_role(self):
        self.as_role("operator")
        r = self.post(
            f"team/{self.users['driver'].pk}/verify/",
            {"verified": False, "role": "operator"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["role"], "driver")

    def test_profile_role_is_readonly(self):
        r = self.client.patch(
            "/api/auth/me/",
            {"role": "operator", "verified": True},
            format="json",
        )
        self.assertEqual(r.data["role"], "owner")
        self.assertEqual(r.data["first_name"], self.users["owner"].first_name)

    def test_password_requires_current(self):
        self.assertEqual(
            self.post(
                "auth/password/",
                {"old_password": "bad", "new_password": "StrongNew!2026"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                "auth/password/",
                {"old_password": "StrongTest!2026", "new_password": "123"},
            ).status_code,
            400,
        )

    def test_dashboard_is_scoped(self):
        self.shipment()
        Shipment.objects.create(owner=self.other, **self.payload())
        self.assertEqual(self.client.get("/api/dashboard/").data["total"], 1)

    def test_tracking_does_not_disclose_contacts(self):
        s = self.shipment()
        self.client.force_authenticate(None)
        r = self.client.get("/api/tracking/", {"code": s.code})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            set(r.data), {"code", "origin", "destination", "status", "updated_at"}
        )

    def test_export_scope_and_formula_injection(self):
        self.shipment(title="=IMPORTXML(1)")
        Shipment.objects.create(owner=self.other, **self.payload(title="Secret cargo"))
        r = self.client.get("/api/shipments/export/")
        text = r.content.decode("utf-8-sig")
        self.assertIn("'=IMPORTXML", text)
        self.assertNotIn("Secret cargo", text)

    def test_search_and_filter(self):
        self.shipment(status="approved")
        self.shipment(status="pending", title="Another")
        self.assertEqual(
            self.client.get("/api/shipments/?status=approved").data["count"], 1
        )
        self.assertEqual(self.client.get("/api/shipments/?q=Another").data["count"], 1)

    def test_public_contact_validation(self):
        self.client.force_authenticate(None)
        self.assertEqual(
            self.post(
                "contact/", {"name": "Test", "phone": "bad", "message": "Hello"}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                "contact/", {"name": "Test", "phone": "٠٩١٢٠٠٠٠٠٠٨", "message": "Hello"}
            ).status_code,
            201,
        )

    def test_no_anonymous_operations(self):
        self.client.force_authenticate(None)
        for path in [
            "shipments/",
            "dashboard/",
            "invoices/",
            "tickets/",
            "notifications/",
            "team/",
            "operations/",
        ]:
            self.assertIn(self.client.get("/api/" + path).status_code, [401, 403])

    def test_owner_can_replace_and_delete_only_their_pending_complaint_photos(self):
        def image(name, color):
            output = BytesIO()
            Image.new("RGB", (2, 2), color).save(output, "PNG")
            return SimpleUploadedFile(name, output.getvalue(), content_type="image/png")

        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            complaint = Complaint.objects.create(
                user=self.users["owner"], type="other", description="Complaint photo test",
            )
            endpoint = f"/api/complaints/{complaint.pk}/photos/"
            first = self.client.post(endpoint, {"file": image("first.png", "red")}, format="multipart")
            second = self.client.post(endpoint, {"file": image("second.png", "blue")}, format="multipart")
            self.assertEqual((first.status_code, second.status_code), (201, 201))
            path = f'/api/complaint-photos/{first.data["id"]}/'
            self.client.force_authenticate(self.other)
            self.assertEqual(self.client.delete(path).status_code, 404)
            self.as_role("owner")
            with self.captureOnCommitCallbacks(execute=True):
                replaced = self.client.patch(path, {"file": image("new.png", "green")}, format="multipart")
            self.assertEqual(replaced.status_code, 200, replaced.data)
            self.assertEqual(replaced.data["id"], first.data["id"])
            self.assertNotEqual(replaced.data["url"], first.data["url"])
            preview = self.client.get(replaced.data["url"] + "&preview=1")
            self.assertIn("inline", preview["Content-Disposition"])
            self.assertTrue(b"".join(preview.streaming_content).startswith(b"\x89PNG"))
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.client.delete(path).status_code, 204)
            self.assertEqual(list(complaint.photos.values_list("pk", flat=True)), [second.data["id"]])
            Complaint.objects.filter(pk=complaint.pk).update(status=Complaint.Status.REVIEWED)
            second_path = f'/api/complaint-photos/{second.data["id"]}/'
            self.assertEqual(self.client.delete(second_path).status_code, 403)
            self.assertEqual(self.client.patch(
                second_path, {"file": image("blocked.png", "green")}, format="multipart",
            ).status_code, 403)

    def test_owner_cargo_details_complaint_and_rating(self):
        r = self.post(
            "shipments/",
            self.payload(
                cargo_type="ورق فولادی",
                packaging="پالت",
                package_count=4,
                length_m="2.50",
                width_m="1.20",
                height_m="1.00",
                urgency="scheduled",
                pickup_window="08-12",
                loading_method="forklift",
                unloading_method="manual",
                recipient_national_id="1234567891",
                recipient_postal_code="1347698214",
                insurance_requested=True,
            ),
        )
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["cargo_type"], "ورق فولادی")
        self.assertTrue(r.data["insurance_requested"])
        self.assertIsNone(r.data["rating"])
        shipment = Shipment.objects.get(pk=r.data["id"])
        shipment.driver = self.users["driver"]
        shipment.status = "completed"
        shipment.save()
        self.as_role("driver")
        hidden = self.client.get(f"/api/shipments/{shipment.pk}/").data
        self.assertNotIn("recipient_national_id", hidden)
        self.as_role("owner")
        pending = self.shipment()
        denied = self.post(f"shipments/{pending.pk}/rate/", {"driver_score": 4})
        self.assertEqual(denied.status_code, 400)
        rated = self.post(
            f"shipments/{shipment.pk}/rate/",
            {"driver_score": 5, "inspector_score": 4, "comment": "حمل منظم بود."},
        )
        self.assertEqual(rated.status_code, 200, rated.data)
        self.assertEqual(rated.data["rating"]["driver_score"], 5)
        again = self.post(f"shipments/{shipment.pk}/rate/", {"driver_score": 3})
        self.assertEqual(again.status_code, 400)
        complaint = self.post(
            "complaints/",
            {
                "type": "delay",
                "shipment": shipment.pk,
                "description": "محموله با تأخیر به مقصد رسید.",
            },
        )
        self.assertEqual(complaint.status_code, 201, complaint.data)
        foreign_shipment = Shipment.objects.create(
            owner=self.other, **self.payload(title="Foreign cargo")
        )
        foreign = self.post(
            "complaints/",
            {
                "type": "cargo",
                "shipment": foreign_shipment.pk,
                "description": "این محموله متعلق به من نیست.",
            },
        )
        self.assertEqual(foreign.status_code, 400)
        self.as_role("driver")
        self.assertEqual(
            self.post(
                "complaints/",
                {"type": "other", "description": "راننده نمی‌تواند شکایت ثبت کند."},
            ).status_code,
            403,
        )
        self.as_role("operator")
        reviewed = self.client.post(
            f"/api/complaints/{complaint.data['id']}/review/",
            {"status": "resolved"},
            format="json",
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.data)
        self.assertEqual(reviewed.data["status"], "resolved")
        me = self.client.patch(
            "/api/auth/me/",
            {"national_id": "1000000001", "postal_code": "1347698214"},
            format="json",
        )
        self.assertEqual(me.status_code, 200, me.data)
        self.assertEqual(me.data["national_id"], "1000000001")

    @override_settings(MEDIA_ROOT=tempfile.gettempdir() + "/alamut-tests-media")
    def test_owner_panel_map_chat_hold_and_kyc(self):
        created = self.post(
            "shipments/",
            self.payload(pickup_window="08-12,16-20", destination_address=""),
        )
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["pickup_window"], "08-12,16-20")
        self.assertEqual(
            self.post(
                "shipments/", self.payload(pickup_window="09-11")
            ).status_code,
            400,
        )
        shipment_id = created.data["id"]
        self.assertEqual(
            self.post(
                f"shipments/{shipment_id}/messages/", {"body": "هماهنگ شد"}
            ).status_code,
            201,
        )
        self.as_role("driver")
        self.assertIn(
            self.post(
                f"shipments/{shipment_id}/messages/", {"body": "نه"}
            ).status_code,
            (403, 404),
        )
        self.as_role("operator")
        held = self.post(f"shipments/{shipment_id}/hold/", {})
        self.assertEqual(held.status_code, 200, held.data)
        self.assertEqual(held.data["status"], "on_hold")
        resumed = self.post(f"shipments/{shipment_id}/resume/", {})
        self.assertEqual(resumed.data["status"], "pending")
        self.as_role("owner")
        self.users["owner"].national_id = ""
        self.users["owner"].save(update_fields=["national_id"])
        self.assertEqual(
            self.post("shipments/", self.payload(title="blocked")).status_code,
            400,
        )
        self.users["owner"].national_id = "1234567891"
        self.users["owner"].save(update_fields=["national_id"])
        identity = OwnerIdentity.objects.get(user=self.users["owner"])
        identity.status = "pending"
        identity.save(update_fields=["status"])
        self.users["owner"].refresh_from_db()
        self.users["owner"].__dict__.pop("owner_identity", None)
        self.assertEqual(
            self.post("shipments/", self.payload(title="waiting")).status_code,
            400,
        )
        identity.status = "missing"
        identity.save(update_fields=["status"])
        saved_profile = self.client.patch(
            "/api/auth/me/", {"last_name": "Test"}, format="json",
        )
        self.assertEqual(saved_profile.status_code, 200, saved_profile.data)
        saved = self.client.post(
            "/api/owner-identity/",
            {"id_type": "national_card"},
            format="json",
        )
        self.assertIn(saved.status_code, (200, 201), saved.data)
        output = BytesIO()
        Image.new("RGB", (2, 2), "white").save(output, format="PNG")
        png = output.getvalue()
        document = self.client.post(
            f"/api/owner-identity/{identity.id}/files/",
            {
                "slot": "document",
                "file": SimpleUploadedFile("card.png", png, content_type="image/png"),
            },
            format="multipart",
        )
        self.assertEqual(document.status_code, 200, document.data)
        self.assertEqual(document.data["status"], "missing")
        selfie = self.client.post(
            f"/api/owner-identity/{identity.id}/files/",
            {
                "slot": "selfie",
                "file": SimpleUploadedFile("selfie.png", png, content_type="image/png"),
            },
            format="multipart",
        )
        self.assertEqual(selfie.status_code, 200, selfie.data)
        self.assertEqual(selfie.data["status"], "pending")
        uploaded_avatar = self.client.post(
            "/api/auth/avatar/",
            {"file": SimpleUploadedFile("avatar.png", png, content_type="image/png")},
            format="multipart",
        )
        self.assertEqual(uploaded_avatar.status_code, 200, uploaded_avatar.data)
        self.assertTrue(selfie.data["editable"])
        invalid_postal = self.client.patch("/api/auth/me/", {"postal_code": "1230000400"}, format="json")
        self.assertEqual(invalid_postal.status_code, 400, invalid_postal.data)
        self.assertIn("postal_code", invalid_postal.data)
        saved = self.client.patch("/api/auth/me/", {"postal_code": "۱۳۴۷۶۰۰۴۰۰"}, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["postal_code"], "1347600400")
        newer = self.client.post(
            f"/api/owner-identity/{identity.pk}/files/",
            {"slot": "document", "file": SimpleUploadedFile("new-card.png", png, content_type="image/png")},
            format="multipart",
        )
        self.assertEqual(newer.status_code, 200, newer.data)
        operator = self.users["operator"]
        operator.is_staff = True
        operator.capabilities = ["verification"]
        operator.save(update_fields=["is_staff", "capabilities"])
        admin_client = Client()
        admin_client.force_login(operator)
        review_url = f"/django-admin/logistics/owneridentity/{identity.pk}/change/"
        list_url = "/django-admin/logistics/owneridentity/"
        legacy_list = "/django-admin/logistics/ownerkycfile/"
        listing = admin_client.get(list_url)
        self.assertEqual(listing.context["cl"].list_display, ("person_name", "status", "case_time"))
        self.assertContains(listing, review_url)
        identity.refresh_from_db()
        self.assertIsNone(identity.first_seen_at)
        self.assertEqual(admin_client.get(review_url).status_code, 200)
        identity.refresh_from_db()
        self.assertIsNotNone(identity.first_seen_at)
        self.assertEqual(self.client.patch("/api/auth/me/", {"postal_code": "1347600500"}, format="json").status_code, 403)
        self.assertEqual(self.post(f"owner-identity/{identity.pk}/submit/", {}).status_code, 403)
        self.assertEqual(self.client.post(
            f"/api/owner-identity/{identity.pk}/files/",
            {"slot": "document", "file": SimpleUploadedFile("blocked.png", png, content_type="image/png")},
            format="multipart",
        ).status_code, 403)
        owner_links = [
            item["admin_url"]
            for app in listing.context["available_apps"]
            for item in app["models"]
            if item["name"] == "مدارک صاحب بار"
        ]
        self.assertEqual(owner_links, [list_url])
        self.assertNotContains(listing, f'href="{legacy_list}"')
        self.assertRedirects(admin_client.get(legacy_list), list_url)
        for file in identity.files.all():
            self.assertRedirects(admin_client.get(f"{legacy_list}{file.pk}/change/"), review_url)
        admin_page = admin_client.get(review_url)
        self.assertEqual(admin_page.status_code, 200)
        self.assertContains(admin_page, "پیش‌نمایش تصویر", count=2)
        self.assertContains(admin_page, "سلفی با کارت ملی")
        photo_url = f"/django-admin/logistics/owneridentity/{identity.pk}/profile-photo/"
        self.assertContains(admin_page, photo_url)
        photo = admin_client.get(photo_url + "?download=1")
        self.assertEqual(photo.status_code, 200)
        self.assertIn("attachment", photo["Content-Disposition"])
        self.assertEqual(b"".join(photo.streaming_content), png)
        self.assertEqual(Client().get(photo_url).status_code, 302)
        reviewed = admin_client.post(
            review_url, {"status": "approved", "note": "ok",
                         "submission": admin_page.context_data["submission"]},
        )
        self.assertEqual(reviewed.status_code, 302)
        identity.refresh_from_db()
        self.assertEqual(identity.status, "approved")
        self.users["owner"].refresh_from_db()
        self.as_role("owner")
        self.assertTrue(Notification.objects.filter(user=self.users["owner"], kind="document").exists())
        self.assertEqual(self.client.patch("/api/auth/me/", {"first_name": "Changed"}, format="json").status_code, 403)
        shipment = self.post("shipments/", self.payload(title="Approved owner"))
        self.assertEqual(shipment.status_code, 201, shipment.data)
        preview = self.client.get(document.data["files"][0]["url"] + "?preview=1")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(b"".join(preview.streaming_content), png)

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=False, DEMO_ENABLED=True)
    def test_owner_otp_login(self):
        self.client.force_authenticate(user=None)
        started = self.client.post(
            "/api/auth/otp/", {"phone": "09120000000"}, format="json"
        )
        self.assertEqual(started.status_code, 200, started.data)
        confirmed = self.client.post(
            "/api/auth/otp/confirm/",
            {"phone": "09120000000", "code": started.data["demo_code"]},
            format="json",
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(confirmed.data["username"], "owner")

    @override_settings(DEBUG=False)
    @patch("logistics.sms.send_pattern_sms", return_value={"sent": True})
    def test_first_time_owner_can_sign_in_with_legacy_routes(self, send):
        phone = "09120000979"
        started = self.client.post("/api/auth/otp/", {"phone": phone}, format="json")
        self.assertEqual(started.status_code, 200)
        self.assertNotIn("demo_code", started.data)
        send.assert_called_once()
        number, code = send.call_args.args
        self.assertEqual(number, phone)
        self.assertFalse(User.objects.filter(phone=phone).exists())
        response = self.client.post("/api/auth/otp/confirm/", {"phone": phone, "code": code}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["role"], "owner")


@override_settings(DEMO_ENABLED=False)
class AuthTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="test-staff",
            password="StrongTest!2026",
            role="operator",
            phone="09120000000",
        )
        self.client = APIClient(enforce_csrf_checks=True)

    def login(self, **kwargs):
        if kwargs.get("password", "StrongTest!2026") == "StrongTest!2026" and "role" not in kwargs:
            with patch("logistics.sms.send_pattern_sms", return_value={"sent": True}) as send:
                token = self.client.get("/api/auth/csrf/").data["csrfToken"]
                started = self.client.post(
                    "/api/auth/otp/request/", {"phone": self.user.phone, "role": self.user.role},
                    format="json", HTTP_X_CSRFTOKEN=token,
                )
                self.assertEqual(started.status_code, 200, started.data)
            kwargs = {"phone": self.user.phone, "sms_code": send.call_args.args[1], **kwargs}
        token = self.client.get("/api/auth/csrf/").data["csrfToken"]
        return self.client.post(
            "/api/auth/login/",
            {"username": "test-staff", "password": "StrongTest!2026", **kwargs},
            format="json",
            HTTP_X_CSRFTOKEN=token,
        )

    def test_login_requires_csrf_even_anonymous(self):
        self.assertEqual(
            self.client.post(
                "/api/auth/login/",
                {"username": "test-staff", "password": "StrongTest!2026"},
            ).status_code,
            403,
        )

    def test_session_login_and_logout(self):
        self.assertEqual(self.login().status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me/").status_code, 200)
        token = self.client.get("/api/auth/csrf/").data["csrfToken"]
        self.assertEqual(
            self.client.post(
                "/api/auth/logout/", {}, HTTP_X_CSRFTOKEN=token
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get("/api/auth/me/").status_code, 403)

    def test_role_mismatch(self):
        self.assertEqual(self.login(role="owner").status_code, 403)

    def test_invalid_password(self):
        self.assertEqual(self.login(password="bad").status_code, 400)

    def test_separate_registration_is_retired(self):
        token = self.client.get("/api/auth/csrf/").data["csrfToken"]
        response = self.client.post(
            "/api/auth/register/",
            {"phone": "09120000001", "role": "owner"},
            format="json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 410)
        self.assertFalse(User.objects.filter(phone="09120000001").exists())

    def test_disabled_demo(self):
        self.assertFalse(self.client.get("/api/auth/csrf/").data["demo_enabled"])

    def test_mutation_requires_csrf_after_login(self):
        self.login()
        self.assertEqual(
            self.client.patch(
                "/api/auth/me/", {"first_name": "No"}, format="json"
            ).status_code,
            403,
        )

    def test_login_throttle(self):
        for _ in range(10):
            self.login(password="bad")
        self.assertEqual(self.login(password="bad").status_code, 429)


@override_settings(DEBUG=True, LOCAL_LOGIN_CODES=False, DEMO_ENABLED=True, MULTI_APP=False, SMS_USERNAME="", SMS_PASSWORD="")
class PhoneEntryTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient(enforce_csrf_checks=True)

    def otp(self, action, phone, role, **data):
        token = self.client.get("/api/auth/csrf/").data["csrfToken"]
        return self.client.post(
            f"/api/auth/otp/{action}/",
            {"phone": phone, "role": role, **data},
            format="json",
            HTTP_X_CSRFTOKEN=token,
        )

    def test_first_verified_phone_creates_minimal_account_then_reuses_it(self):
        for role, phone in (("owner", "09120000981"), ("driver", "09120000982")):
            with self.subTest(role=role):
                cache.clear()
                started = self.otp("request", phone, role)
                self.assertEqual(started.status_code, 200, started.data)
                self.assertFalse(User.objects.filter(phone=phone).exists())
                code = started.data["demo_code"]
                wrong = "0000" if code != "0000" else "0001"
                self.assertEqual(self.otp("verify", phone, role, code=wrong).status_code, 400)
                self.assertEqual(PhoneLoginCode.objects.get(phone=phone).attempts, 1)
                result = self.otp("verify", phone, role, code=code)
                self.assertEqual(result.status_code, 200, result.data)
                account = User.objects.get(phone=phone)
                self.assertEqual(account.role, role)
                self.assertEqual((account.first_name, account.last_name), ("", ""))
                self.assertFalse(account.has_usable_password())
                self.assertFalse(account.verified)
                self.assertEqual(hasattr(account, "driver_profile"), role == "driver")
                self.assertEqual(self.client.get("/api/auth/me/").data["id"], account.pk)
                self.client.logout()
                self.assertEqual(self.otp("verify", phone, role, code=code).status_code, 400)
                latest = self.otp("request", phone, role).data["demo_code"]
                self.assertEqual(self.otp("verify", phone, role, code=latest).data["id"], account.pk)
                self.client.logout()

    def test_remember_device_controls_otp_session_and_logout_clears_it(self):
        User.objects.create_user(username="inspector-remember", role="inspector", phone="09120000990")
        for role, phone in (("owner", "09120000991"), ("driver", "09120000992"), ("inspector", "09120000990")):
            for remember in (True, False):
                with self.subTest(role=role, remember=remember):
                    cache.clear()
                    code = self.otp("request", phone, role).data["demo_code"]
                    result = self.otp("verify", phone, role, code=code, remember=remember)
                    self.assertEqual(result.status_code, 200, result.data)
                    cookie = result.cookies[settings.SESSION_COOKIE_NAME]
                    self.assertTrue(cookie["httponly"])
                    self.assertEqual(cookie["max-age"], settings.REMEMBER_SESSION_AGE if remember else "")
                    self.assertEqual(self.client.get("/api/auth/me/").data["role"], role)
                    csrf = self.client.get("/api/auth/csrf/").data["csrfToken"]
                    logout = self.client.post("/api/auth/logout/", {}, HTTP_X_CSRFTOKEN=csrf)
                    self.assertEqual(logout.status_code, 200)
                    self.assertEqual(self.client.get("/api/auth/me/").status_code, 403)

    @override_settings(DEBUG=False, DEMO_ENABLED=True)
    @patch("logistics.sms.send_pattern_sms", return_value={"sent": True})
    def test_new_phone_is_sent_a_code_without_exposing_it(self, send):
        phone = "09120000985"
        started = self.otp("request", phone, "driver")
        self.assertEqual(started.status_code, 200, started.data)
        self.assertNotIn("demo_code", started.data)
        send.assert_called_once()
        number, code = send.call_args.args
        self.assertEqual(number, phone)
        result = self.otp("verify", phone, "driver", code=code)
        self.assertEqual(result.status_code, 200, result.data)

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=True)
    @patch("logistics.sms.send_pattern_sms")
    def test_local_phone_entry_displays_the_development_code(self, send):
        for index, role in enumerate(("owner", "driver", "inspector", "operator")):
            with self.subTest(role=role):
                cache.clear()
                phone = f"0912000097{index}"
                if role in ("inspector", "operator"):
                    User.objects.create_user(username=role, role=role, phone=phone)
                self.assertTrue(self.client.get("/api/auth/csrf/").data["local_login_codes"])
                started = self.otp("request", phone, role)
                self.assertEqual(started.status_code, 200, started.data)
                self.assertEqual(started.data["expires_in"], 120)
                code = started.data["demo_code"]
                self.assertEqual(code, "1234")
                result = self.otp("verify", phone, role, code=code)
                self.assertEqual(result.status_code, 200, result.data)
                self.assertEqual(result.data["role"], role)
                self.client.logout()
                self.assertEqual(self.otp("verify", phone, role, code=code).status_code, 400)
        send.assert_not_called()
        self.assertFalse(SmsOutbox.objects.exists())

    @override_settings(DEBUG=False, LOCAL_LOGIN_CODES=True)
    def test_local_login_option_is_unavailable_without_debug(self):
        self.assertFalse(self.client.get("/api/auth/csrf/").data["local_login_codes"])
        refused = self.otp("request", "09120000974", "operator")
        self.assertNotIn("demo_code", refused.data)
        self.assertFalse(PhoneLoginCode.objects.filter(phone="09120000974").exists())

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=True, SITE_PUBLIC_URL="http://127.0.0.1:3005")
    def test_local_staff_without_an_account_get_a_clear_error(self):
        for role in ("inspector", "operator"):
            result = self.otp("request", "09120000977", role)
            self.assertEqual(result.status_code, 403)
            self.assertEqual(result.data["code"], "local_staff_account_required")
        self.assertFalse(PhoneLoginCode.objects.filter(phone="09120000977").exists())

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=True, SITE_PUBLIC_URL="https://noghtebar.example")
    @patch("logistics.sms.send_pattern_sms", return_value={"sent": True})
    def test_staff_on_an_online_site_receive_sms_without_a_displayed_code(self, send):
        for index, role in enumerate(("inspector", "operator")):
            phone = f"0912000095{index}"
            User.objects.create_user(username=role, phone=phone, role=role)
            result = self.otp("request", phone, role)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertNotIn("demo_code", result.data)
            self.assertEqual(send.call_args.args[0], phone)
        self.assertEqual(send.call_count, 2)

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=True)
    def test_local_operator_otp_requires_mfa_when_enabled(self):
        import pyotp
        from logistics.security import encrypt

        phone = "09120000975"
        user = User.objects.create_user(username="operator", role="operator", phone=phone)
        totp = pyotp.TOTP(pyotp.random_base32())
        AccountSecurity.objects.create(user=user, enabled=True, secret=encrypt(totp.secret))

        code = self.otp("request", phone, "operator").data["demo_code"]
        self.assertEqual(self.otp("verify", phone, "operator", code=code).status_code, 400)

        code = self.otp("request", phone, "operator").data["demo_code"]
        response = self.otp("verify", phone, "operator", code=code, mfa=totp.now())
        self.assertEqual(response.status_code, 200, response.data)

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=True)
    def test_lockout_survives_resend_and_escalates(self):
        phone = "09120000976"
        self.otp("request", phone, "owner")
        for _ in range(3):
            self.assertEqual(self.otp("verify", phone, "owner", code="0000").status_code, 400)

        now = timezone.now()
        PhoneLoginCode.objects.filter(phone=phone).update(expires_at=now)
        self.assertEqual(self.otp("verify", phone, "owner", code="1234").data["code"], "otp_expired")
        self.assertEqual(self.otp("request", phone, "owner").data["expires_in"], 120)
        self.otp("verify", phone, "owner", code="0000")
        locked = self.otp("verify", phone, "owner", code="0000")
        self.assertEqual((locked.status_code, locked.data["code"], locked["Retry-After"]), (429, "otp_locked", "900"))
        cache.clear()
        self.assertEqual(self.otp("request", phone, "owner").status_code, 429)
        self.assertEqual(self.otp("verify", phone, "owner", code="1234").status_code, 429)
        PhoneLoginLimit.objects.filter(phone=phone).update(locked_until=now)
        self.otp("request", phone, "owner")
        for _ in range(5):
            locked = self.otp("verify", phone, "owner", code="0000")
        self.assertEqual((locked.status_code, locked.data["code"], locked["Retry-After"]), (429, "otp_locked", "1800"))

    def test_phone_challenge_cannot_create_account_in_another_role(self):
        phone = "09120000983"
        code = self.otp("request", phone, "owner").data["demo_code"]
        self.assertEqual(self.otp("verify", phone, "driver", code=code).status_code, 400)
        self.assertFalse(User.objects.filter(phone=phone).exists())
        self.assertEqual(self.otp("verify", phone, "owner", code=code).status_code, 200)
        self.client.logout()
        self.assertEqual(self.otp("request", phone, "driver").data["code"], "phone_panel_mismatch")
        self.assertNotIn("demo_code", self.otp("request", phone, "operator").data)

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=True)
    def test_remembered_session_has_an_absolute_fourteen_day_deadline(self):
        from django.contrib.sessions.models import Session

        signed_in_at = timezone.now()
        deadline = signed_in_at + timedelta(days=14)
        for index, role in enumerate(("owner", "driver", "inspector", "operator")):
            with self.subTest(role=role):
                cache.clear()
                phone = f"0912000096{index}"
                if role in ("inspector", "operator"):
                    User.objects.create_user(username=role, role=role, phone=phone)
                with patch("logistics.session_policy.timezone.now", return_value=signed_in_at):
                    code = self.otp("request", phone, role).data["demo_code"]
                    result = self.otp("verify", phone, role, code=code, remember=True)
                    self.assertEqual(result.status_code, 200, result.data)
                session_key = self.client.session.session_key
                Session.objects.filter(session_key=session_key).update(
                    expire_date=deadline + timedelta(days=5),
                )
                with patch("logistics.session_policy.timezone.now", return_value=deadline - timedelta(seconds=1)):
                    self.assertEqual(self.client.get("/api/auth/me/").status_code, 200)
                with patch("logistics.session_policy.timezone.now", return_value=deadline):
                    self.assertEqual(self.client.get("/api/auth/me/").status_code, 403)
                    code = self.otp("request", phone, role).data["demo_code"]
                    result = self.otp("verify", phone, role, code=code, remember=True)
                    self.assertEqual(result.status_code, 200, result.data)
                self.assertNotEqual(self.client.session.session_key, session_key)
                self.client.logout()

    def test_existing_session_uses_the_previous_login_time(self):
        from logistics.session_policy import LOGIN_DEADLINE

        user = User.objects.create_user(username="legacy-owner", phone="09120000965", role="owner")
        self.client.force_login(user)
        session = self.client.session
        del session[LOGIN_DEADLINE]
        session.set_expiry(30 * 24 * 60 * 60)
        session.save()
        User.objects.filter(pk=user.pk).update(last_login=timezone.now() - timedelta(days=14))
        self.assertEqual(self.client.get("/api/auth/me/").status_code, 403)

    @override_settings(DEBUG=False, DEMO_ENABLED=False)
    @patch("logistics.sms.send_pattern_sms")
    def test_registered_phone_reports_the_correct_public_panel_without_sending_sms(self, send):
        for owner_role, other_role, label, phone in (
            ("owner", "driver", "صاحب بار", "09120000987"),
            ("driver", "owner", "راننده", "09120000988"),
        ):
            with self.subTest(role=owner_role):
                User.objects.create_user(username=owner_role, role=owner_role, phone=phone)
                for action, data in (("request", {}), ("verify", {"code": "1234"})):
                    refused = self.otp(action, phone, other_role, **data)
                    self.assertEqual(refused.status_code, 403)
                    self.assertEqual(refused.data["code"], "phone_panel_mismatch")
                    self.assertIn(f"پنل {label}", refused.data["detail"])
                self.assertFalse(PhoneLoginCode.objects.filter(phone=phone).exists())
        send.assert_not_called()

    def test_legacy_customer_password_does_not_log_in(self):
        user = User.objects.create_user(username="old-owner", phone="09120000984", password="StrongTest!2026")
        token = self.client.get("/api/auth/csrf/").data["csrfToken"]
        response = self.client.post(
            "/api/auth/login/",
            {"username": user.username, "password": "StrongTest!2026"},
            format="json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get("/api/auth/me/").status_code, 403)
