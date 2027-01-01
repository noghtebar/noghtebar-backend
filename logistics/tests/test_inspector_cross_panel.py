import tempfile
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse
from PIL import Image

from logistics.models import Inspection, Notification, Shipment, User
from logistics.tests.test_api import FreightTests


def png():
    output = BytesIO()
    Image.new("RGB", (8, 8), "white").save(output, format="PNG")
    return SimpleUploadedFile("seal.png", output.getvalue(), content_type="image/png")


@override_settings(MEDIA_ROOT=tempfile.gettempdir() + "/alamut-inspector-flow")
class InspectorAndCrossPanelTests(FreightTests):
    @override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
    def test_driver_replacement_scopes_loading_reviews_and_photos_to_new_assignment(self):
        from logistics.admin_site import inspection_reports

        inspector = self.users["inspector"]
        previous = User.objects.create_user(username="former", role="driver", phone="09120000199")
        shipment = self.shipment(status="loading", inspector=inspector, driver=previous)
        path = f"shipments/{shipment.pk}/"
        self.as_role("inspector")
        photo = self.client.post("/api/" + path + "inspection-photos/", {"file": png(), "kind": "cargo"})
        self.assertEqual(photo.status_code, 200, photo.data)
        old_id = photo.data["id"]
        old_url = photo.data["photos"][0]["url"]
        report = {"stage": "loading", "finalize": True, "seal_number": "OLD"}
        self.assertEqual(self.post(path + "inspection-report/", report).status_code, 200)
        self.as_role("operator")
        self.assertEqual(self.post(path + "replace/", {"reason": "تعویض خودرو"}).status_code, 200)
        self.assertEqual(self.assign(shipment).status_code, 200)
        self.as_role("driver")
        self.assertEqual(self.post(path + "transition/", {"status": "loading"}).status_code, 200)
        self.assertEqual(self.client.get("/api/" + path).data["inspections"], [])
        self.assertEqual(self.client.get(old_url).status_code, 403)

        self.as_role("operator")
        shipment.refresh_from_db()
        self.assertEqual(inspection_reports(shipment), [])
        decision = {"decision": "approved", "note": "تأیید گزارش"}
        self.assertEqual(self.post(f"inspections/{old_id}/decision/", decision).status_code, 400)
        self.as_role("inspector")
        new = self.client.post("/api/" + path + "inspection-photos/", {"file": png(), "kind": "cargo"})
        self.assertEqual(new.status_code, 200, new.data)
        self.assertNotEqual(new.data["id"], old_id)
        self.assertEqual(len(new.data["photos"]), 1)
        self.assertTrue(shipment.inspections.get(pk=old_id).photos.exists())
        submitted = self.post(path + "inspection-report/", {**report, "seal_number": "NEW"})
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.as_role("operator")
        self.assertEqual(self.post(f"inspections/{new.data['id']}/decision/", decision).status_code, 200)
        self.assertEqual(self.post(path + "waybill-issue/", {}).status_code, 200)

    def test_reassignment_requires_fresh_approval_and_waybill_even_for_same_driver(self):
        shipment = self.shipment(status="loading", inspector=self.users["inspector"], driver=self.users["driver"])
        path = f"shipments/{shipment.pk}/"
        self.assertEqual(self.inspection(shipment).status_code, 201)
        self.assertEqual(self.issue_waybill(shipment).status_code, 200)
        self.as_role("operator")
        self.assertEqual(self.post(path + "replace/", {"reason": "تعویض خودرو"}).status_code, 200)
        self.assertEqual(self.assign(shipment).status_code, 200)
        self.as_role("driver")
        result = self.post(path + "transition/", {"status": "loading"})
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(result.data["destination_locked"])
        self.assertFalse(result.data["waybill_verified"])
        self.assertEqual(self.post(path + "transition/", {"status": "in_transit"}).status_code, 400)
        self.as_role("operator")
        self.assertEqual(self.post(path + "waybill/", {"action": "send"}).status_code, 400)
        self.assertEqual(self.post(path + "waybill-issue/", {}).status_code, 400)
        self.as_role("inspector")
        photo = self.client.post("/api/" + path + "inspection-photos/", {"file": png(), "kind": "cargo"})
        self.assertEqual(photo.status_code, 200, photo.data)
        self.assertEqual(shipment.inspections.count(), 2)

    @override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
    def test_operator_waybill_form_unlocks_driver_start_only_after_code_and_photo(self):
        driver = self.users["driver"]
        inspector = self.users["inspector"]
        operator = self.users["operator"]
        operator.is_staff = True
        operator.save(update_fields=["is_staff"])
        shipment = self.shipment(status="arrived_pickup", driver=driver, inspector=inspector)
        admin = Client()
        admin.force_login(operator)
        url = reverse("admin:alamut_operations") + f"?section=shipment&record={shipment.pk}"
        issue = {"record": shipment.pk, "action": "waybill_issue"}

        self.assertNotContains(admin.get(url), "<button>صدور کد بارنامه</button>", html=True)
        self.assertEqual(admin.post(url, issue).status_code, 302)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "arrived_pickup")

        Inspection.objects.create(
            shipment=shipment, inspector=inspector, stage="loading",
            packaging_ok=True, weight_ok=True, vehicle_ok=True, passed=True, decision="approved",
        )
        self.assertContains(admin.get(url), "<button>صدور کد بارنامه</button>", html=True)
        self.assertEqual(admin.post(url, issue).status_code, 302)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "waybill")
        self.assertRegex(shipment.waybill_code, r"^[0-9]{4}$")
        self.assertNotContains(admin.get(url), "<button>بارگذاری بارنامه</button>", html=True)

        self.as_role("driver")
        endpoint = f"shipments/{shipment.pk}/"
        verified = self.post(endpoint + "waybill-verify/", {"code": shipment.waybill_code})
        self.assertEqual(verified.status_code, 200, verified.data)
        self.assertEqual(self.post(endpoint + "transition/", {"status": "in_transit"}).status_code, 400)
        self.assertContains(admin.get(url), "<button>بارگذاری بارنامه</button>", html=True)
        self.assertEqual(admin.post(url, {"record": shipment.pk, "action": "waybill_photo", "file": png()}).status_code, 302)
        self.assertContains(admin.get(url), "مشاهدهٔ بارنامهٔ ثبت‌شده")
        self.assertEqual(self.post(endpoint + "transition/", {"status": "in_transit"}).status_code, 200)

    @override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
    def test_inspection_requires_finalization_and_only_one_operator_decision(self):
        shipment = self.shipment(status="loading", driver=self.users["driver"], inspector=self.users["inspector"])
        path = f"shipments/{shipment.pk}/"
        self.as_role("inspector")
        photo = self.client.post("/api/" + path + "inspection-photos/", {"file": png(), "kind": "cargo"})
        self.assertEqual(photo.status_code, 200, photo.data)
        decision = f"inspections/{photo.data['id']}/decision/"
        approve = {"decision": "approved", "note": "تأیید بازرسی"}
        self.as_role("operator")
        self.assertEqual(self.post(decision, approve).status_code, 400)
        self.assertEqual(self.post("inspections/999999/decision/", approve).status_code, 404)
        self.as_role("inspector")
        submitted = self.post(path + "inspection-report/", {"stage": "loading", "finalize": True})
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(self.inspection(shipment).status_code, 400)
        self.as_role("operator")
        self.assertEqual(self.post(decision, approve).status_code, 200)
        stale = self.post(decision, {"decision": "stopped", "note": "درخواست تکراری"})
        self.assertEqual(stale.status_code, 400)
        self.as_role("inspector")
        late = self.client.post("/api/" + path + "inspection-photos/", {"file": png(), "kind": "cargo"})
        self.assertEqual(late.status_code, 400)
        self.assertTrue(shipment.inspections.get().passed)

    def test_manual_hold_remembers_the_stage_and_cannot_restart_a_delivery(self):
        shipment = self.shipment(status="near_destination", driver=self.users["driver"], inspector=self.users["inspector"])
        path = f"shipments/{shipment.pk}/"
        self.as_role("operator")
        self.assertEqual(self.post(path + "transition/", {"status": "on_hold"}).status_code, 200)
        shipment.refresh_from_db()
        self.assertEqual(shipment.hold_resume, "near_destination")
        self.assertEqual(self.post(path + "transition/", {"status": "arrived_pickup"}).status_code, 400)
        self.assertEqual(self.inspection(shipment, "loading").status_code, 400)
        self.as_role("operator")
        self.assertEqual(self.post(path + "resume/", {}).data["status"], "near_destination")

    @override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
    def test_admin_resumes_an_operational_hold_at_destination_without_inspection(self):
        shipment = self.shipment(
            status="on_hold", hold_resume="near_destination",
            driver=self.users["driver"], inspector=self.users["inspector"],
        )
        historical = Inspection.objects.create(
            shipment=shipment, inspector=self.users["inspector"], stage="delivery",
            packaging_ok=True, weight_ok=True, vehicle_ok=True, decision="stopped",
        )
        path = f"shipments/{shipment.pk}/"
        self.as_role("inspector")
        self.assertEqual(self.inspection(shipment, "delivery").status_code, 400)
        self.assertEqual(self.post(path + "inspection-report/", {"stage": "delivery"}).status_code, 400)
        self.assertEqual(self.post(path + "inspection-report/", {"finalize": True}).status_code, 400)
        self.assertEqual(self.client.post(
            "/api/" + path + "inspection-photos/", {"file": png(), "kind": "cargo"},
        ).status_code, 400)
        self.as_role("operator")
        self.assertEqual(self.post(f"inspections/{historical.pk}/decision/", {
            "decision": "approved", "note": "این گزارش قدیمی است",
        }).status_code, 400)
        self.assertEqual(self.client.get("/api/" + path).data["inspections"], [])

        operator = self.users["operator"]
        operator.is_staff = True
        operator.save(update_fields=["is_staff"])
        admin = Client()
        admin.force_login(operator)
        url = reverse("admin:alamut_operations") + f"?section=shipment&record={shipment.pk}"
        page = admin.get(url)
        self.assertNotContains(page, f'<input type="hidden" name="inspection" value="{historical.pk}">', html=True)
        self.assertContains(page, 'name="action" value="resume"')
        self.assertEqual(admin.post(url, {
            "record": shipment.pk, "action": "resume",
        }).status_code, 302)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "near_destination")
        self.assertFalse(shipment.hold_resume)

    def test_migration_releases_only_holds_from_retired_destination_inspections(self):
        from importlib import import_module

        from django.apps import apps
        from django.db import connection

        from logistics.models import ShipmentEvent

        migration = import_module("logistics.migrations.0033_remove_destination_inspection")
        inspection_hold = self.shipment(status="on_hold", hold_resume="delivered")
        operational_hold = self.shipment(status="on_hold", hold_resume="near_destination")
        for shipment, notes in (
            (inspection_hold, ["توقف به‌خاطر مغایرت: بسته‌بندی"]),
            (operational_hold, ["توقف به‌خاطر مغایرت: بسته‌بندی", "توقف موقت اپراتور"]),
        ):
            Inspection.objects.create(
                shipment=shipment, inspector=self.users["inspector"], stage="delivery",
                packaging_ok=False, weight_ok=True, vehicle_ok=True, decision="stopped",
            )
            for note in notes:
                ShipmentEvent.objects.create(
                    shipment=shipment, actor=self.users["operator"], status="on_hold", note=note,
                )

        migration.remove_destination_inspection(apps, connection.schema_editor(atomic=False))

        inspection_hold.refresh_from_db()
        operational_hold.refresh_from_db()
        self.assertEqual((inspection_hold.status, inspection_hold.hold_resume), ("delivered", ""))
        self.assertEqual(
            (operational_hold.status, operational_hold.hold_resume), ("on_hold", "near_destination"),
        )
        self.assertEqual(Inspection.objects.filter(stage="delivery").count(), 2)

    @override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
    def test_operator_assigns_inspector_and_approves_report_after_driver_accepts(self):
        driver = self.users["driver"]
        inspector = self.users["inspector"]
        shipment = self.shipment(status="approved", requires_inspector=True)
        endpoint = f"shipments/{shipment.pk}/"
        self.as_role("driver")
        self.assertEqual(self.post(endpoint + "accept/", {}).status_code, 200)
        self.assertEqual(self.post(endpoint + "transition/", {"status": "en_route_pickup"}).status_code, 400)
        self.as_role("inspector")
        self.assertEqual(self.client.get("/api/" + endpoint).status_code, 404)

        operator = self.users["operator"]
        operator.is_staff = True
        operator.save(update_fields=["is_staff"])
        admin = Client()
        admin.force_login(operator)
        url = reverse("admin:alamut_operations") + f"?section=shipment&record={shipment.pk}"
        self.assertContains(admin.get(url), "تخصیص متصدی")
        assignment = {"record": shipment.pk, "action": "assign_inspector", "inspector": inspector.pk}
        self.assertEqual(admin.post(url, assignment).status_code, 302)
        self.assertEqual(admin.post(url, assignment).status_code, 302)
        shipment.refresh_from_db()
        self.assertEqual((shipment.driver_id, shipment.inspector_id, shipment.status), (driver.pk, inspector.pk, "assigned"))
        self.assertEqual(Notification.objects.filter(shipment=shipment, user=inspector).count(), 1)

        self.assertEqual([row["id"] for row in self.client.get("/api/shipments/").data["results"]], [shipment.pk])
        self.as_role("driver")
        for stage in ("en_route_pickup", "arrived_pickup"):
            result = self.post(endpoint + "transition/", {"status": stage})
            self.assertEqual(result.status_code, 200, result.data)

        self.as_role("inspector")
        uploaded = self.client.post("/api/" + endpoint + "inspection-photos/", {"file": png(), "kind": "cargo"})
        self.assertEqual(uploaded.status_code, 200, uploaded.data)
        self.assertNotContains(admin.get(url), "ثبت تصمیم بازرسی")
        finalized = self.post(endpoint + "inspection-report/", {
            "stage": "loading", "finalize": True, "seal_number": "QA-SEAL",
            "notes": "گزارش متصدی آزمایشی",
            "checklist": [{"key": "vehicle_present", "checked": True, "note": "در محل حاضر بود"}],
        })
        self.assertEqual(finalized.status_code, 200, finalized.data)
        self.assertEqual(finalized.data["review_status"], "submitted")
        before_retry = Notification.objects.filter(shipment=shipment).count()
        retry = self.post(endpoint + "inspection-report/", {
            "stage": "loading", "finalize": True, "seal_number": "QA-SEAL",
            "notes": "گزارش متصدی آزمایشی",
            "checklist": [{"key": "vehicle_present", "checked": True, "note": "در محل حاضر بود"}],
        })
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data["id"], finalized.data["id"])
        self.assertEqual(Notification.objects.filter(shipment=shipment).count(), before_retry)
        page = admin.get(url)
        self.assertContains(page, "ثبت تصمیم بازرسی")
        self.assertContains(page, "QA-SEAL")
        self.assertContains(page, "در محل حاضر بود")
        photo = finalized.data["photos"][0]
        self.assertContains(page, photo["url"] + "?preview=1")
        preview = admin.get(photo["url"] + "?preview=1")
        self.assertEqual(preview["Content-Type"], "image/png")
        self.assertTrue(preview["Content-Disposition"].startswith("inline"))
        self.assertTrue(b"".join(preview.streaming_content).startswith(b"\x89PNG\r\n\x1a\n"))
        decision = {
            "record": shipment.pk, "action": "inspection_decision",
            "inspection": finalized.data["id"], "decision": "approved", "note": "گزارش بررسی شد",
        }
        photo_key = f"photo_{photo['id']}"
        self.assertEqual(admin.post(url, {
            **decision, "review_mode": "items", "item_review_check_vehicle_present": "approved",
            f"item_review_{photo_key}": "rejected",
        }).status_code, 302)
        report = Inspection.objects.get(pk=finalized.data["id"])
        self.assertEqual(report.item_reviews, {"check_vehicle_present": "approved", photo_key: "rejected"})
        self.assertFalse(report.passed)
        self.assertEqual(admin.post(url, decision).status_code, 302)
        report.refresh_from_db()
        self.assertEqual(report.decision, "pending")
        self.assertEqual(admin.post(url, {**decision, "decision": "corrected"}).status_code, 302)
        self.as_role("driver")
        detail = self.client.get("/api/" + endpoint)
        self.assertTrue(detail.data["inspections"][0]["passed"])
        reviewed = admin.get(url)
        self.assertNotContains(reviewed, "ثبت تصمیم بازرسی")
        self.assertContains(reviewed, "رد اپراتور")
        self.assertContains(reviewed, photo["url"] + "?preview=1")

    @override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
    def test_operator_can_reject_a_legacy_report_that_only_the_inspector_approved(self):
        inspector = self.users["inspector"]
        shipment = self.shipment(status="arrived_pickup", driver=self.users["driver"], inspector=inspector)
        self.as_role("inspector")
        result = self.post(f"shipments/{shipment.pk}/inspect/", {
            "stage": "loading", "packaging_ok": True, "weight_ok": True, "vehicle_ok": True,
            "seal_number": "LEGACY", "notes": "گزارش با فرم قدیمی",
        })
        self.assertEqual(result.status_code, 201, result.data)
        self.assertTrue(result.data["passed"])
        operator = self.users["operator"]
        operator.is_staff = True
        operator.save(update_fields=["is_staff"])
        admin = Client()
        admin.force_login(operator)
        url = reverse("admin:alamut_operations") + f"?section=shipment&record={shipment.pk}"
        self.assertContains(admin.get(url), "رد گزارش و توقف بار")
        self.assertEqual(admin.post(url, {
            "record": shipment.pk, "action": "inspection_decision", "inspection": result.data["id"],
            "decision": "stopped", "note": "پلمب باید دوباره بررسی شود",
        }).status_code, 302)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "on_hold")
        self.assertNotContains(admin.get(url), "ثبت تصمیم بازرسی")
        self.assertContains(admin.get(url), "گزارش با فرم قدیمی")

    @override_settings(DEBUG=True, LOCAL_LOGIN_CODES=False, DEMO_ENABLED=True, SMS_USERNAME="", SMS_PASSWORD="")
    def test_define_inspector_otp_and_photo_keeps_checklist(self):
        self.as_role("operator")
        created = self.post(
            "inspectors/",
            {"full_name": "متصدی میدان", "phone": "09125550001", "notes": "پایانه"},
        )
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["phone"], "09125550001")
        person = User.objects.get(phone="09125550001")
        shipment = self.shipment(
            status="loading",
            driver=self.users["driver"],
            inspector=person,
            requires_inspector=True,
        )
        self.client.force_authenticate(user=None)
        asked = self.client.post("/api/auth/otp/request/", {"phone": "09125550001"}, format="json")
        self.assertEqual(asked.status_code, 200, asked.data)
        code = asked.data["demo_code"]
        verified = self.client.post(
            "/api/auth/otp/verify/",
            {"phone": "09125550001", "code": code, "role": "inspector"},
            format="json",
        )
        self.assertEqual(verified.status_code, 200, verified.data)
        self.assertEqual(verified.data["role"], "inspector")
        draft = self.post(
            f"shipments/{shipment.pk}/inspection-report/",
            {
                "stage": "loading",
                "checklist": [
                    {"key": "vehicle_present", "label": "خودرو", "checked": True, "note": "حاضر"},
                    {"key": "seal", "label": "پلمب", "checked": False, "note": ""},
                ],
                "finalize": False,
            },
        )
        self.assertEqual(draft.status_code, 200, draft.data)
        photo = self.client.post(
            f"/api/shipments/{shipment.pk}/inspection-photos/",
            {"file": png(), "kind": "seal"},
            format="multipart",
        )
        self.assertEqual(photo.status_code, 200, photo.data)
        self.assertEqual(len(photo.data["photos"]), 1)
        kept = next(row for row in photo.data["checklist"] if row["key"] == "vehicle_present")
        self.assertTrue(kept["checked"])
        self.assertEqual(kept["note"], "حاضر")

    def test_stopped_inspection_holds_the_load_for_driver_and_owner(self):
        shipment = self.shipment(
            status="loading",
            driver=self.users["driver"],
            inspector=self.users["inspector"],
        )
        self.as_role("inspector")
        self.post(
            f"shipments/{shipment.pk}/inspection-report/",
            {"stage": "loading", "checklist": [], "finalize": False},
        )
        self.client.post(
            f"/api/shipments/{shipment.pk}/inspection-photos/",
            {"file": png(), "kind": "cargo"},
            format="multipart",
        )
        sent = self.post(
            f"shipments/{shipment.pk}/inspection-report/",
            {"stage": "loading", "finalize": True, "seal_number": "PL-1"},
        )
        self.assertEqual(sent.status_code, 200, sent.data)
        report = Inspection.objects.get(shipment=shipment, stage="loading")
        self.as_role("operator")
        decided = self.post(
            f"inspections/{report.pk}/decision/",
            {"decision": "stopped", "note": "پلمب مخدوش است"},
        )
        self.assertEqual(decided.status_code, 200, decided.data)
        self.assertEqual(decided.data["status"], "on_hold")
        self.as_role("driver")
        driver_view = self.client.get(f"/api/shipments/{shipment.pk}/")
        self.assertEqual(driver_view.data["status"], "on_hold")
        self.as_role("owner")
        owner_view = self.client.get(f"/api/shipments/{shipment.pk}/")
        self.assertEqual(owner_view.data["status"], "on_hold")
        self.assertEqual(owner_view.data["status"], driver_view.data["status"])

    def test_deactivating_inspector_unassigns_open_loads(self):
        self.as_role("operator")
        created = self.post(
            "inspectors/",
            {"full_name": "متصدی موقت", "phone": "09125550002"},
        )
        person = User.objects.get(pk=created.data["id"])
        shipment = self.shipment(status="assigned", driver=self.users["driver"], inspector=person)
        updated = self.client.patch(
            f"/api/inspectors/{person.pk}/",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertGreaterEqual(updated.data["unassigned"], 1)
        shipment.refresh_from_db()
        self.assertIsNone(shipment.inspector_id)
        self.assertFalse(person.__class__.objects.get(pk=person.pk).is_active)

    def test_channels_stay_separate_and_one_load_matches_across_panels(self):
        shipment = self.shipment(status="assigned", driver=self.users["driver"], inspector=self.users["inspector"])
        self.as_role("owner")
        owner_note = self.post(f"shipments/{shipment.pk}/messages/", {"body": "ساعت بارگیری"})
        self.assertEqual(owner_note.status_code, 201, owner_note.data)
        self.as_role("driver")
        driver_seen = self.client.get(f"/api/shipments/{shipment.pk}/messages/")
        self.assertEqual(driver_seen.status_code, 200, driver_seen.data)
        self.assertEqual(driver_seen.data, [])
        driver_note = self.post(f"shipments/{shipment.pk}/messages/", {"body": "در راهم"})
        self.assertEqual(driver_note.status_code, 200, driver_note.data)
        self.assertEqual(driver_note.data[-1]["body"], "در راهم")
        self.as_role("owner")
        hidden = self.client.get(f"/api/shipments/{shipment.pk}/messages/")
        self.assertEqual(hidden.status_code, 403)
        owner_channel = self.client.get(
            f"/api/shipments/{shipment.pk}/messages/?channel=owner_operator"
        )
        self.assertEqual(owner_channel.data[-1]["body"], "ساعت بارگیری")
        self.assertNotIn("در راهم", [row["body"] for row in owner_channel.data])
        self.as_role("driver")
        for status in ("en_route_pickup", "arrived_pickup", "loading"):
            moved = self.post(f"shipments/{shipment.pk}/transition/", {"status": status})
            self.assertEqual(moved.status_code, 200, moved.data)
        self.as_role("inspector")
        self.client.post(
            f"/api/shipments/{shipment.pk}/inspection-photos/",
            {"file": png(), "kind": "lashing"},
            format="multipart",
        )
        self.post(
            f"shipments/{shipment.pk}/inspection-report/",
            {"stage": "loading", "checklist": [], "finalize": True},
        )
        report = Inspection.objects.filter(shipment=shipment, stage="loading").latest("id")
        self.as_role("operator")
        cleared = self.post(
            f"inspections/{report.pk}/decision/",
            {"decision": "approved", "note": "بار سالم است"},
        )
        self.assertEqual(cleared.status_code, 200, cleared.data)
        self.assertEqual(cleared.data["status"], "loading")
        issued = self.post(f"shipments/{shipment.pk}/waybill-issue/", {})
        self.assertEqual(issued.status_code, 200, issued.data)
        self.as_role("driver")
        verified = self.post(
            f"shipments/{shipment.pk}/waybill-verify/",
            {"code": issued.data["code"]},
        )
        self.assertEqual(verified.status_code, 200, verified.data)
        self.as_role("operator")
        photo = self.client.post(
            f"/api/shipments/{shipment.pk}/waybill-photo/",
            {"file": png()},
            format="multipart",
        )
        self.assertEqual(photo.status_code, 200, photo.data)
        self.as_role("driver")
        transit = self.post(f"shipments/{shipment.pk}/transition/", {"status": "in_transit"})
        self.assertEqual(transit.status_code, 200, transit.data)
        self.assertEqual(transit.data["status"], "in_transit")
        self.as_role("owner")
        same = self.client.get(f"/api/shipments/{shipment.pk}/")
        self.assertEqual(same.data["status"], "in_transit")
        self.assertEqual(Shipment.objects.get(pk=shipment.pk).status, "in_transit")
