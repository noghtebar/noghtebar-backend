import json
import re
from datetime import date, timedelta
from unittest.mock import patch
from io import BytesIO
from tempfile import TemporaryDirectory
from PIL import Image
from django.contrib.admin.templatetags.admin_list import result_headers
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient
from logistics.models import *


class VehicleAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.operator = User.objects.create_user(
            username="dispatch", role=User.Role.OPERATOR, phone="09120000011",
            is_staff=True, capabilities=["dispatch"],
        )
        cls.driver = User.objects.create_user(
            username="driver", role=User.Role.DRIVER, phone="09120000012",
        )
        cls.replacement = User.objects.create_user(
            username="replacement", role=User.Role.DRIVER, phone="09120000013",
        )
        cls.vehicle = Vehicle.objects.create(
            driver=cls.driver, kind="truck", plate="17", capacity=20,
            license_number="7654321",
        )

    def setUp(self):
        self.client.force_login(self.operator)
        self.url = reverse("admin:logistics_vehicle_change", args=[self.vehicle.pk])
        self.fields = {
            "driver": self.replacement.pk,
            "plate": "12ب34567",
            "capacity": "24.5",
            "license_number": "0123456789",
            "tractor_type": "trailer",
            "trailer_type": "flatbed",
            "smart_card_number": "0012345",
            "spec_length": "13.6m",
            "spec_width": "2.5-2.6",
        }

    def test_dispatch_admin_can_edit_and_save_vehicle_details(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'name="_save"')
        for field in [*self.fields, "available"]:
            self.assertContains(page, f'name="{field}"')
        self.assertNotContains(page, 'name="kind"')
        self.assertNotContains(page, 'name="specs"')
        self.assertContains(page, 'step="0.1"')
        self.assertContains(page, "حدهای استاندارد این ترکیب")

        result = self.client.post(self.url, self.fields)
        self.assertRedirects(result, reverse("admin:logistics_vehicle_changelist"))
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.driver, self.replacement)
        self.assertEqual(str(self.vehicle.capacity), "24.50")
        self.assertEqual(self.vehicle.kind, "trailer")
        self.assertEqual(self.vehicle.specs, {"length": "13.6m", "width": "2.5-2.6"})
        self.assertFalse(self.vehicle.available)
        for field in (
            "plate", "license_number", "tractor_type", "trailer_type", "smart_card_number",
        ):
            self.assertEqual(getattr(self.vehicle, field), self.fields[field])
        self.assertTrue(AuditLog.objects.filter(
            actor=self.operator, action="vehicle.update", object_id=str(self.vehicle.pk),
        ).exists())

    def test_vehicle_form_can_clear_room_specs(self):
        self.vehicle.specs = {"length": 6}
        self.vehicle.tractor_type, self.vehicle.trailer_type = "trailer", "flatbed"
        self.vehicle.save(update_fields=["specs", "tractor_type", "trailer_type"])

        result = self.client.post(self.url, {**self.fields, "spec_length": "", "spec_width": ""})

        self.assertRedirects(result, reverse("admin:logistics_vehicle_changelist"))
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.specs, {})

    def test_capacity_precision_and_configuration_are_validated(self):
        response = self.client.post(self.url, {**self.fields, "capacity": "24.55", "trailer_type": "covered"})
        errors = response.context["adminform"].form.errors
        self.assertIn("capacity", errors)
        self.assertIn("trailer_type", errors)

    def test_editing_one_room_field_preserves_legacy_ground_height_and_capacity(self):
        Vehicle.objects.filter(pk=self.vehicle.pk).update(
            tractor_type="trailer", trailer_type="flatbed", capacity="24.55",
            specs={"length": "13.6m", "width": "2.5-2.6", "groundHeight": "1.7"},
        )
        response = self.client.post(self.url, {**self.fields, "spec_width": "2.4-2.5"})
        self.assertRedirects(response, reverse("admin:logistics_vehicle_changelist"))
        self.vehicle.refresh_from_db()
        self.assertEqual(str(self.vehicle.capacity), "24.55")
        self.assertEqual(self.vehicle.specs, {"length": "13.6m", "width": "2.4-2.5", "groundHeight": "1.7"})

    def test_admin_without_dispatch_cannot_view_or_save_vehicle_details(self):
        self.operator.capabilities = ["finance"]
        self.operator.save(update_fields=["capabilities"])

        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.fields).status_code, 403)
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.driver, self.driver)
        self.assertEqual(self.vehicle.plate, "17")

    def test_vehicle_form_rejects_invalid_driver_and_vehicle_fields(self):
        result = self.client.post(self.url, {
            **self.fields,
            "driver": self.operator.pk,
            "capacity": "0",
            "smart_card_number": "12",
        })

        self.assertEqual(result.status_code, 200)
        self.assertEqual(set(result.context["adminform"].form.errors), {
            "driver", "capacity", "smart_card_number",
        })
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.plate, "17")


class OperationsTests(TestCase):
    def test_verification_lists_group_by_status_then_newest_submission(self):
        now = timezone.now()
        oldest = now - timedelta(days=4)
        newest = now - timedelta(days=1)
        approved_driver = User.objects.create_user(
            username="approved-driver", role="driver", phone="09120000141", verified=True,
        )
        newer_driver = User.objects.create_user(
            username="newer-driver", role="driver", phone="09120000142",
        )
        approved_owner = User.objects.create_user(
            username="approved-owner", role="owner", phone="09120000143",
        )
        driver_cases = [
            DriverProfile.objects.create(user=self.driver, status="submitted", submitted_at=oldest),
            DriverProfile.objects.create(user=newer_driver, status="submitted", submitted_at=newest),
            DriverProfile.objects.create(user=approved_driver, status="approved", submitted_at=oldest),
        ]
        owner_cases = [
            OwnerIdentity.objects.create(user=self.owner, status="rejected", submitted_at=oldest),
            OwnerIdentity.objects.create(user=self.other, status="pending", submitted_at=newest),
            OwnerIdentity.objects.create(user=approved_owner, status="approved", submitted_at=oldest),
        ]
        OwnerIdentity.objects.filter(pk=owner_cases[0].pk).update(updated_at=now)

        self.operator.is_staff = True
        self.operator.save(update_fields=["is_staff"])
        admin_client = Client()
        admin_client.force_login(self.operator)
        for model, cases in (("driverprofile", driver_cases), ("owneridentity", owner_cases)):
            with self.subTest(model=model):
                page = admin_client.get(reverse(f"admin:logistics_{model}_changelist"))
                self.assertEqual(list(page.context["cl"].result_list), [cases[1], cases[0], cases[2]])

        self.client.force_authenticate(self.operator)
        owner_results = self.client.get("/api/owner-identity/").data["results"]
        self.assertEqual([row["id"] for row in owner_results], [owner_cases[1].pk, owner_cases[0].pk, owner_cases[2].pk])
        driver_queue = self.client.get("/api/control-room/").data["driver_queue"]
        self.assertEqual([row["id"] for row in driver_queue], [newer_driver.pk, self.driver.pk])

        account_ids = {case.user_id for case in driver_cases + owner_cases}
        team_ids = [row["id"] for row in self.client.get("/api/team/").data if row["id"] in account_ids]
        self.assertCountEqual(team_ids[:2], [newer_driver.pk, self.other.pk])
        self.assertEqual(team_ids[2:4], [self.driver.pk, self.owner.pk])
        self.assertCountEqual(team_ids[4:], [approved_driver.pk, approved_owner.pk])

        root = User.objects.create_superuser(username="review-admin", role="operator", phone="09120000144")
        admin_client.force_login(root)
        directory = admin_client.get(reverse("admin:logistics_user_changelist"))
        user_ids = [user.pk for user in directory.context["cl"].result_list if user.pk in account_ids]
        self.assertCountEqual(user_ids[:2], [newer_driver.pk, self.other.pk])
        self.assertEqual(user_ids[2:4], [self.driver.pk, self.owner.pk])
        self.assertCountEqual(user_ids[4:], [approved_driver.pk, approved_owner.pk])

    def test_shipment_directory_shows_dates_outcomes_and_searchable_owner(self):
        self.operator.is_staff = True
        self.operator.save(update_fields=["is_staff"])
        self.owner.first_name, self.owner.last_name = "سارا", "احمدی نیا"
        self.owner.save(update_fields=["first_name", "last_name"])
        self.other.first_name, self.other.last_name = "آرش", "رضایی"
        self.other.save(update_fields=["first_name", "last_name"])
        client = Client()
        client.force_login(self.operator)
        approved = self.shipment(status=Shipment.Status.APPROVED)
        pending = self.shipment(status=Shipment.Status.PENDING)
        cancelled = self.shipment(status=Shipment.Status.CANCELLED)
        latest = timezone.now()
        Shipment.objects.filter(pk=approved.pk).update(title="قطعات کارخانه", code="QA-1234", created_at=latest)
        Shipment.objects.filter(pk=cancelled.pk).update(owner=self.other, created_at=latest)
        Shipment.objects.filter(pk=pending.pk).update(owner=self.other, created_at=latest - timedelta(days=8))

        url = reverse("admin:logistics_shipment_changelist")
        page = client.get(url)
        changelist = page.context["cl"]
        self.assertEqual(list(changelist.result_list), [cancelled, approved, pending])
        for value in ("قطعات کارخانه", "QA-1234", "سارا احمدی نیا", "تأیید شده · آماده تخصیص", "در انتظار بررسی", "لغو شده"):
            self.assertContains(page, value)
        self.assertContains(page, timezone.localtime(latest).isoformat())
        self.assertContains(page, approved.pickup_date.isoformat())
        self.assertContains(page, reverse("admin:logistics_shipment_change", args=[approved.pk]))

        headers = {header["text"]: header for header in result_headers(changelist)}
        for title in ("عنوان", "زمان ثبت", "وضعیت بار", "صاحب بار", "مبدأ", "مقصد", "تاریخ بارگیری"):
            self.assertTrue(headers[title]["sortable"], title)
        ascending = client.get(url + headers["زمان ثبت"]["url_primary"])
        self.assertEqual(ascending.context["cl"].result_list[0], pending)
        by_owner = client.get(url + headers["صاحب بار"]["url_primary"])
        self.assertEqual(list(by_owner.context["cl"].result_list), [cancelled, pending, approved])
        for query in (
            {"status__exact": "approved"},
            {"q": "سارا احمدی نیا"},
            {"q": "QA-۱۲۳۴"},
        ):
            self.assertEqual(list(client.get(url, query).context["cl"].result_list), [approved])

    def test_admin_record_actions_are_available_beyond_the_recent_operations_list(self):
        self.operator.is_staff = True
        self.operator.save(update_fields=["is_staff"])
        client = Client()
        client.force_login(self.operator)
        old_shipment = self.shipment(status="pending")
        old_shipment.title = "بار قدیمی آزمایشی"
        old_shipment.save(update_fields=["title"])
        other_shipments = [self.shipment() for _ in range(51)]
        overview = reverse("admin:alamut_operations")
        self.assertNotContains(client.get(overview), old_shipment.title)
        invoice = Invoice.objects.create(shipment=old_shipment, amount=old_shipment.price)
        incident = Incident.objects.create(shipment=old_shipment, reporter=self.driver, kind="delay", description="رخداد نمونه")
        lead = Lead.objects.create(name="مشتری نمونه", phone="09120000100", created_by=self.operator)
        ticket = Ticket.objects.create(user=self.owner, subject="درخواست نمونه")
        records = {
            "shipment": (old_shipment, "transition"),
            "invoice": (invoice, "payment"),
            "incident": (incident, "resolve"),
            "lead": (lead, "activity"),
            "ticket": (ticket, "reply"),
        }
        for section, (record, action) in records.items():
            with self.subTest(section=section):
                detail = reverse(f"admin:logistics_{section}_change", args=[record.pk])
                target = f"{overview}?section={section}&record={record.pk}"
                self.assertContains(client.get(detail), target.replace("&", "&amp;"))
                page = client.get(target)
                self.assertContains(page, f'name="action" value="{action}"')
                self.assertNotContains(page, other_shipments[-1].title)
        shipment_target = f"{overview}?section=shipment&record={old_shipment.pk}"
        wrong_record = client.post(shipment_target, {
            "action": "transition", "record": other_shipments[-1].pk, "status": "approved",
        }, follow=True)
        self.assertContains(wrong_record, "عملیات با رکورد انتخاب‌شده مطابقت ندارد.")
        result = client.post(shipment_target, {
            "action": "transition", "record": old_shipment.pk, "status": "approved",
        }, follow=True)
        self.assertContains(result, "عملیات ثبت شد.")
        old_shipment.refresh_from_db()
        self.assertEqual(old_shipment.status, "approved")
        self.operator.capabilities = ["crm"]
        self.operator.save(update_fields=["capabilities"])
        self.assertEqual(client.get(shipment_target).status_code, 403)

    def test_admin_assignment_warning_links_to_the_drivers_active_shipment(self):
        self.prepare()
        self.assertEqual(self.review().status_code, 200)
        self.operator.is_staff = True
        self.operator.save(update_fields=["is_staff"])
        active = self.shipment(status="in_transit")
        self.shipment(status="completed")
        pending_assignment = self.shipment(status="approved")
        pending_assignment.driver = None
        pending_assignment.save(update_fields=["driver"])
        operations = reverse("admin:alamut_operations")

        client = Client()
        client.force_login(self.operator)
        response = client.post(
            operations + f"?section=shipment&record={pending_assignment.pk}",
            {
                "action": "assign", "record": pending_assignment.pk,
                "driver": self.driver.pk, "inspector": self.inspector.pk,
            },
            follow=True,
        )

        details = reverse("admin:logistics_shipment_change", args=[active.pk])
        self.assertContains(response, "راننده یک سفر فعال دارد.")
        self.assertContains(
            response, f'<a class="button" href="{details}">مشاهدهٔ بار فعال</a>', html=True,
        )
        self.assertEqual(client.get(details).context["original"], active)
        pending_assignment.refresh_from_db()
        self.assertIsNone(pending_assignment.driver_id)

    def test_admin_shipment_document_links_to_authenticated_download(self):
        self.operator.is_staff = True
        self.operator.save(update_fields=["is_staff"])
        client = Client()
        client.force_login(self.operator)
        document = Document.objects.create(
            shipment=self.shipment(), uploaded_by=self.owner,
            name="proof.png", file=self.image(),
        )
        detail = reverse("admin:logistics_document_change", args=[document.pk])
        download = reverse("shipment-document-download", args=[document.pk])
        self.assertContains(client.get(detail), download)
        self.assertNotContains(client.get(detail), document.file.url)
        response = client.get(download)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertTrue(b"".join(response.streaming_content))
        document.file.delete(save=False)
        self.assertEqual(client.get(download).status_code, 404)

    def driver_review_page(self, operator=None):
        self.prepare()
        reviewer = operator or self.operator
        reviewer.is_staff = True
        reviewer.save(update_fields=["is_staff"])
        client = Client(enforce_csrf_checks=True)
        client.force_login(reviewer)
        profile = self.driver.driver_profile
        url = reverse("admin:logistics_driverprofile_change", args=[profile.pk])
        return client, profile, url

    def csrf_token(self, page):
        return re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', page.content)[1].decode()

    def test_admin_reviews_driver_and_downloads_private_documents(self):
        client, profile, url = self.driver_review_page()
        list_url = reverse("admin:logistics_driverprofile_changelist")
        listing = client.get(list_url)
        self.assertEqual(listing.context["cl"].list_display, ("person_name", "status", "case_time"))
        self.assertContains(listing, url)
        self.assertRedirects(client.get(reverse("admin:logistics_drivercredential_changelist")), list_url)
        page = client.get(url)
        for text in ["مشخصات راننده", "مدارک بارگذاری‌شده", "تأیید پرونده", "رد پرونده", "alamut/admin/admin.css"]:
            self.assertContains(page, text)
        self.assertContains(page, '<option value="" hidden disabled selected>انتخاب کنید</option>', html=True)
        documents = list(self.driver.credentials.all())
        download = reverse("credential-download", args=[documents[0].pk])
        self.assertContains(page, download)
        self.assertNotContains(page, documents[0].file.url)
        response = client.get(download)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertTrue(b"".join(response.streaming_content))
        index = client.get(reverse("admin:index"))
        self.assertContains(index, "پرونده‌های در انتظار بررسی")
        self.assertContains(index, "عملیات نقطه بار")
        csrf = self.csrf_token(page)
        self.assertEqual(client.post(url, {"status": "approved"}).status_code, 403)
        fields = {"status": "approved", "submission": profile.submitted_at.isoformat(), "csrfmiddlewaretoken": csrf}
        rejected = client.post(url, {**fields, f"document_{documents[0].pk}": "approved"})
        self.assertContains(rejected, "تمام مدارک الزامی")
        documents[0].refresh_from_db()
        self.assertEqual(documents[0].status, "pending")
        profile.refresh_from_db()
        self.assertEqual(profile.status, "submitted")
        response = client.post(url, {
            **fields,
            **{f"document_{document.pk}": "approved" for document in documents},
        }, follow=True)
        self.assertContains(response, "نتیجهٔ بررسی پرونده ثبت شد")
        self.assertNotContains(response, 'id="review-status"')
        profile.refresh_from_db()
        self.driver.refresh_from_db()
        self.assertEqual(profile.status, "approved")
        self.assertEqual(profile.reviewed_by, self.operator)
        self.assertTrue(self.driver.verified)
        self.assertTrue(Notification.objects.filter(user=self.driver).exists())
        self.assertTrue(AuditLog.objects.filter(actor=self.operator, action="driver.review").exists())

    def test_admin_requires_rejection_reasons_and_superuser_can_review(self):
        reviewer = User.objects.create_superuser("admin", phone="09120000007", password="test-only-password")
        client, profile, url = self.driver_review_page(reviewer)
        page = client.get(url)
        self.assertEqual(page.status_code, 200)
        document = self.driver.credentials.first()
        payload = {
            "status": "rejected",
            "submission": profile.submitted_at.isoformat(),
            f"document_{document.pk}": "rejected",
            "csrfmiddlewaretoken": self.csrf_token(page),
        }
        self.assertContains(client.post(url, payload), "دلیل رد را کامل بنویسید")
        payload["note"] = "تصویر واضح نیست."
        self.assertContains(client.post(url, payload), "دلیل رد هر مدرک")
        payload[f"reason_{document.pk}"] = "عکس تار است."
        profile.submitted_at += timedelta(seconds=1)
        profile.save(update_fields=["submitted_at"])
        self.assertContains(client.post(url, payload), "نسخهٔ پرونده تغییر کرده است")
        profile.refresh_from_db()
        self.assertEqual(profile.status, "submitted")
        payload["submission"] = profile.submitted_at.isoformat()
        self.assertContains(client.post(url, payload, follow=True), "نیازمند اصلاح")
        profile.refresh_from_db()
        document.refresh_from_db()
        self.assertEqual(profile.status, "rejected")
        self.assertEqual(profile.reviewed_by, reviewer)
        self.assertEqual(profile.review_note, payload["note"])
        self.assertEqual(document.note, payload[f"reason_{document.pk}"])

    def test_admin_review_requires_verification_capability(self):
        self.operator.capabilities = ["dispatch"]
        self.operator.save(update_fields=["capabilities"])
        client, profile, url = self.driver_review_page()
        self.assertEqual(client.get(url).status_code, 403)
        document = self.driver.credentials.first()
        self.assertEqual(client.get(reverse("admin:logistics_drivercredential_change", args=[document.pk])).status_code, 403)
        self.assertEqual(client.get(reverse("credential-download", args=[document.pk])).status_code, 403)
        self.assertNotContains(client.get(reverse("admin:index")), "پرونده‌های در انتظار بررسی")
        profile.refresh_from_db()
        self.assertEqual(profile.status, "submitted")

    def test_admin_can_review_a_single_credential_before_finalizing_dossier(self):
        client, profile, _ = self.driver_review_page()
        document = self.driver.credentials.first()
        address = reverse("admin:logistics_drivercredential_change", args=[document.pk])
        page = client.get(address)
        self.assertContains(page, "تأیید مدرک")
        self.assertContains(page, "مشاهدهٔ پرونده و ثبت نتیجهٔ نهایی")
        form = {"csrfmiddlewaretoken": self.csrf_token(page), "submission": profile.submitted_at.isoformat()}
        self.assertContains(client.post(address, {**form, "status": "rejected"}), "دلیل رد هر مدرک الزامی است")
        result = client.post(address, {**form, "status": "rejected", "note": "تصویر واضح نیست."}, follow=True)
        self.assertContains(result, "نتیجهٔ بررسی مدرک ثبت شد")
        document.refresh_from_db()
        self.assertEqual(document.status, "rejected")
        self.assertEqual(document.note, "تصویر واضح نیست.")
        result = client.post(address, {**form, "status": "approved"}, follow=True)
        self.assertContains(result, "تأیید شده")
        document.refresh_from_db()
        self.assertEqual(document.status, "approved")
        self.assertEqual(self.driver.credentials.filter(status="approved").count(), 1)
        self.assertTrue(AuditLog.objects.filter(actor=self.operator, action="credential.review", object_id=str(document.pk)).exists())
        profile.refresh_from_db()
        self.driver.refresh_from_db()
        self.assertEqual(profile.status, "submitted")
        self.assertFalse(self.driver.verified)
        self.assertContains(client.post(address, {**form, "status": "rejected", "note": "نسخه قدیمی", "submission": "outdated"}), "نسخهٔ پرونده تغییر کرده")
        document.refresh_from_db()
        self.assertEqual(document.status, "approved")

    def test_admin_map_uses_latest_active_fix_and_keeps_history_private(self):
        self.operator.is_staff = True
        self.operator.save(update_fields=["is_staff"])
        self.client.force_login(self.operator)
        active = self.shipment(status="in_transit")
        completed = self.shipment(status="completed")
        latest = LocationPing.objects.create(shipment=active, driver=self.driver, latitude=35, longitude=51)
        historical = LocationPing.objects.create(
            shipment=active, driver=self.driver, latitude=36, longitude=50,
            observed_at=timezone.now() - timedelta(minutes=12),
        )
        LocationPing.objects.create(shipment=completed, driver=self.driver, latitude=37, longitude=52)
        map_url = reverse("admin:alamut_driver_map")
        feed = reverse("admin:alamut_driver_map_positions")
        history = reverse("admin:logistics_locationping_change", args=[historical.pk])
        self.assertContains(self.client.get(map_url), "alamut-map-data")
        result = self.client.get(feed)
        self.assertEqual([point["id"] for point in result.json()["positions"]], [latest.pk])
        self.assertIn("no-store", result["Cache-Control"])
        self.assertContains(self.client.get(history), "موقعیت ثبت‌شده روی نقشه")
        self.operator.capabilities = ["verification"]
        self.operator.save(update_fields=["capabilities"])
        for url in (map_url, feed, history):
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_driver_age_uses_actual_birthday_not_365_day_years(self):
        self.client.force_authenticate(self.driver)
        with patch(
            "logistics.operations.timezone.localdate", return_value=date(2026, 11, 9)
        ):
            for birth, expected in [
                ("2008-11-10", 400),
                ("2008-11-09", 200),
                ("1926-11-09", 200),
                ("1925-11-09", 400),
            ]:
                with self.subTest(birth=birth):
                    response = self.client.patch(
                        "/api/onboarding/", {"birth_date": birth}, format="json"
                    )
                    self.assertEqual(response.status_code, expected)

    def test_duplicate_active_driver_identity_is_blocked(self):
        self.prepare()
        second = User.objects.create_user(
            username="second-driver", role="driver", phone="09120000009"
        )
        self.client.force_authenticate(second)
        self.put_profile()
        self.client.put(
            "/api/vehicle/",
            {
                "kind": "truck",
                "plate": "SECOND-TEST",
                "tractor_type": "single_truck",
                "trailer_type": "open",
                "capacity": 10,
                "license_number": "1234567890",
                "available": True,
            },
            format="json",
        )
        for kind in ["national_card", "national_card_selfie", "license", "vehicle_card", "insurance"]:
            self.client.post(
                "/api/onboarding/documents/",
                {"kind": kind, "file": self.image()},
                format="multipart",
            )
        r = self.post("onboarding/submit/", {})
        self.assertEqual(r.status_code, 400)
        self.assertIn("کد ملی", str(r.data))

    def test_late_arriving_old_fix_does_not_replace_newer_fix(self):
        s = self.shipment(status="in_transit")
        LocationPing.objects.create(
            shipment=s,
            driver=self.driver,
            latitude=36,
            longitude=50,
            observed_at=timezone.now() - timedelta(minutes=1),
        )
        LocationPing.objects.create(
            shipment=s,
            driver=self.driver,
            latitude=35,
            longitude=50,
            observed_at=timezone.now() - timedelta(hours=2),
        )
        self.client.force_authenticate(self.operator)
        r = self.client.get("/api/control-room/")
        self.assertEqual(r.data["positions"][0]["latitude"], "36.000000")
        self.assertFalse(r.data["positions"][0]["stale"])

    def test_availability_change_preserves_document_approval(self):
        self.prepare()
        self.review()
        self.client.force_authenticate(self.driver)
        r = self.client.put(
            "/api/vehicle/",
            {
                "kind": "truck",
                "plate": "TEST",
                "capacity": 10,
                "license_number": "0123456789",
                "available": False,
            },
            format="json",
        )
        self.assertEqual(r.status_code, 200)
        self.driver.refresh_from_db()
        self.assertTrue(self.driver.verified)

    def test_delayed_location_is_not_current_location(self):
        s = self.shipment(status="in_transit")
        old = timezone.now() - timedelta(hours=2)
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/location/",
                {"latitude": 36, "longitude": 50, "observed_at": old.isoformat()},
            ).status_code,
            201,
        )
        self.client.force_authenticate(self.operator)
        r = self.client.get("/api/control-room/")
        self.assertTrue(r.data["positions"][0]["stale"])

    def test_future_location_time_rejected(self):
        s = self.shipment(status="in_transit")
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/location/",
                {
                    "latitude": 36,
                    "longitude": 50,
                    "observed_at": (timezone.now() + timedelta(hours=1)).isoformat(),
                },
            ).status_code,
            400,
        )

    def test_restricted_operator_cannot_dispatch_or_read_finance(self):
        self.operator.capabilities = ["crm"]
        self.operator.save()
        self.client.force_authenticate(self.operator)
        self.assertEqual(self.client.get("/api/crm/leads/").status_code, 200)
        self.assertEqual(self.client.get("/api/shipments/").status_code, 403)
        self.assertEqual(self.client.get("/api/invoices/").status_code, 403)
        self.assertEqual(self.client.get("/api/control-room/").status_code, 403)
        self.assertEqual(self.client.get("/api/crm/staff/").status_code, 200)
        self.shipment(status="completed")
        self.assertEqual(self.client.get("/api/dashboard/").data["recent"], [])
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get("/api/crm/staff/").status_code, 403)

    def test_dispatch_permission_cannot_verify_accounts(self):
        self.operator.capabilities = ["dispatch"]
        self.operator.save()
        self.client.force_authenticate(self.operator)
        self.assertEqual(self.client.get("/api/team/").status_code, 200)
        self.assertEqual(
            self.post(f"team/{self.owner.pk}/verify/", {"verified": True}).status_code,
            403,
        )

    def test_capabilities_cannot_be_self_assigned(self):
        self.operator.capabilities = ["crm"]
        self.operator.save()
        self.client.force_authenticate(self.operator)
        r = self.client.patch(
            "/api/auth/me/", {"capabilities": ["finance"]}, format="json"
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["capabilities"], ["crm"])

    def setUp(self):
        self.client = APIClient()
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.override = override_settings(MEDIA_ROOT=self.tmp.name)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.driver = User.objects.create_user(
            username="driver", role="driver", phone="09120000001"
        )
        self.operator = User.objects.create_user(
            username="operator", role="operator", phone="09120000002"
        )
        self.owner = User.objects.create_user(
            username="owner", role="owner", phone="09120000003"
        )
        self.other = User.objects.create_user(
            username="other", role="owner", phone="09120000004"
        )
        self.inspector = User.objects.create_user(
            username="inspector", role="inspector", phone="09120000005"
        )
        self.client.force_authenticate(self.driver)

    def post(self, path, data):
        return self.client.post("/api/" + path, data, format="json")

    def put_profile(self, **kwargs):
        return self.client.patch(
            "/api/onboarding/",
            {
                "national_id": "0000000019",
                "birth_date": "1990-01-01",
                "license_expiry": str(timezone.localdate() + timedelta(days=365)),
                "insurance_expiry": str(timezone.localdate() + timedelta(days=365)),
                "emergency_name": "Emergency test",
                "emergency_phone": "09120000006",
                "address": "Fictional test address",
                **kwargs,
            },
            format="json",
        )

    def image(self):
        output = BytesIO()
        Image.new("RGB", (2, 2), "white").save(output, format="PNG")
        return SimpleUploadedFile(
            "sample.png", output.getvalue(), content_type="image/png"
        )

    def prepare(self):
        self.put_profile()
        self.client.put(
            "/api/vehicle/",
            {
                "kind": "truck",
                "plate": "TEST",
                "capacity": 10,
                "license_number": "0123456789",
                "tractor_type": "single_truck",
                "trailer_type": "open",
                "available": True,
            },
            format="json",
        )
        for kind in ["national_card", "national_card_selfie", "license", "vehicle_card", "insurance"]:
            r = self.client.post(
                "/api/onboarding/documents/",
                {"kind": kind, "file": self.image()},
                format="multipart",
            )
            self.assertEqual(r.status_code, 201, r.data)
        r = self.post("onboarding/submit/", {})
        self.assertEqual(r.status_code, 200, r.data)

    def review(self, status="approved", note=""):
        self.client.force_authenticate(self.operator)
        return self.post(
            f"drivers/{self.driver.pk}/review/",
            {
                "status": status,
                "note": note,
                "documents": [
                    {"id": d.pk, "status": "approved"}
                    for d in self.driver.credentials.all()
                ],
            },
        )

    def shipment(self, **kwargs):
        return Shipment.objects.create(
            owner=self.owner,
            driver=self.driver,
            inspector=self.inspector,
            title="Test freight",
            origin="A",
            destination="B",
            origin_address="A1",
            destination_address="B1",
            recipient_name="Recipient",
            recipient_phone="09120000006",
            weight=2,
            vehicle_type="truck",
            price=10000,
            pickup_date=timezone.localdate() + timedelta(days=2),
            **kwargs,
        )

    def test_profile_driver_only(self):
        self.assertEqual(self.client.get("/api/onboarding/").status_code, 200)
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get("/api/onboarding/").status_code, 403)

    def test_invalid_national_id(self):
        for value in ["123", "0000000000", "1234567890", "۱۲۳۴۵۶۷۸۹۰"]:
            self.assertEqual(self.put_profile(national_id=value).status_code, 400)

    def test_invalid_age_and_expired_dates(self):
        self.assertEqual(
            self.put_profile(birth_date=str(timezone.localdate())).status_code, 400
        )
        self.assertEqual(
            self.put_profile(license_expiry=str(timezone.localdate())).status_code, 400
        )

    def test_incomplete_submit_rejected(self):
        self.put_profile()
        self.assertEqual(self.post("onboarding/submit/", {}).status_code, 400)

    def test_cannot_bypass_review_by_verification_flag(self):
        self.client.force_authenticate(self.operator)
        self.assertEqual(
            self.post(f"team/{self.driver.pk}/verify/", {"verified": True}).status_code,
            400,
        )

    def test_complete_dossier_review(self):
        self.prepare()
        r = self.review()
        self.assertEqual(r.status_code, 200, r.data)
        self.driver.refresh_from_db()
        self.assertTrue(self.driver.verified)
        self.assertEqual(r.data["profile"]["status"], "approved")
        self.assertTrue(AuditLog.objects.filter(action="driver.review").exists())

    def test_approval_requires_individual_documents(self):
        self.prepare()
        self.client.force_authenticate(self.operator)
        r = self.post(f"drivers/{self.driver.pk}/review/", {"status": "approved"})
        self.assertEqual(r.status_code, 400)

    def test_rejection_requires_reason(self):
        self.prepare()
        self.assertEqual(self.review("rejected").status_code, 400)
        self.assertEqual(
            self.review(
                "rejected", "Please replace the insurance document"
            ).status_code,
            200,
        )

    def test_driver_can_replace_only_rejected_document_and_resubmit(self):
        self.prepare()
        self.client.force_authenticate(self.operator)
        documents = [
            {"id": doc.pk, "status": "rejected", "note": "عکس واضح نیست"} if doc.kind == "license"
            else {"id": doc.pk, "status": "approved"}
            for doc in self.driver.credentials.all()
        ]
        result = self.post(f"drivers/{self.driver.pk}/review/", {
            "status": "rejected", "note": "تصویر گواهینامه را جایگزین کنید", "documents": documents,
        })
        self.assertEqual(result.status_code, 200, result.data)
        self.client.force_authenticate(self.driver)
        unrelated = self.client.post("/api/onboarding/documents/", {"kind": "insurance", "file": self.image()}, format="multipart")
        self.assertEqual(unrelated.status_code, 403)
        replaced = self.client.post("/api/onboarding/documents/", {"kind": "license", "file": self.image()}, format="multipart")
        self.assertEqual(replaced.status_code, 201, replaced.data)
        self.assertEqual(replaced.data["status"], "pending")
        self.assertEqual(self.post("onboarding/submit/", {}).data["profile"]["status"], "submitted")

    def test_driver_cannot_review(self):
        self.prepare()
        self.assertEqual(
            self.post(
                f"drivers/{self.driver.pk}/review/", {"status": "approved"}
            ).status_code,
            403,
        )

    def test_approved_driver_profile_is_locked(self):
        self.prepare()
        self.review()
        self.client.force_authenticate(self.driver)
        response = self.put_profile(address="Updated test address")
        self.assertEqual(response.status_code, 403, response.data)
        self.driver.refresh_from_db()
        self.assertTrue(self.driver.verified)
        self.assertEqual(self.driver.driver_profile.status, "approved")

    def test_approved_driver_vehicle_is_locked(self):
        self.prepare()
        self.review()
        self.client.force_authenticate(self.driver)
        response = self.client.put(
            "/api/vehicle/",
            {
                "kind": "truck",
                "plate": "NEW",
                "capacity": 10,
                "license_number": "0123456789",
                "available": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403, response.data)
        self.driver.refresh_from_db()
        self.assertTrue(self.driver.verified)

    def test_approved_driver_documents_are_locked(self):
        self.prepare()
        self.review()
        self.client.force_authenticate(self.driver)
        response = self.client.post(
            "/api/onboarding/documents/",
            {"kind": "license", "file": self.image()},
            format="multipart",
        )
        self.assertEqual(response.status_code, 403, response.data)
        self.driver.refresh_from_db()
        self.assertTrue(self.driver.verified)

    def test_support_renews_a_locked_driver_dossier_and_records_the_ticket(self):
        self.prepare()
        self.assertEqual(self.review().status_code, 200)
        DriverProfile.objects.filter(user=self.driver).update(license_expiry=timezone.localdate())
        self.client.force_authenticate(self.driver)
        dossier = self.client.get("/api/onboarding/").data
        self.assertFalse(dossier["editable"])
        self.assertTrue(dossier["documents_expired"])
        self.assertEqual(self.put_profile().status_code, 403)
        self.assertEqual(self.post("onboarding/submit/", {}).status_code, 403)

        replaced = self.client.post(
            "/api/onboarding/documents/",
            {"kind": "license", "file": self.image()},
            format="multipart",
        )
        self.assertEqual(replaced.status_code, 403, replaced.data)
        profile = DriverProfile.objects.get(user=self.driver)
        admin_client, url, fields = self.correction_form("driverprofile", profile)
        ticket = Ticket.objects.create(user=self.driver, subject="تمدید گواهینامه")
        TicketMessage.objects.create(ticket=ticket, author=self.driver, body="درخواست به‌روزرسانی گواهینامه")
        fields.update(ticket=ticket.pk, reason="مدرک جدید در مکاتبه بررسی شد", profile_license_expiry=timezone.localdate() + timedelta(days=30))
        saved = admin_client.post(url, {**fields, "file_license": self.image()})
        self.assertEqual(saved.status_code, 302, saved.context["form"].errors if saved.status_code == 200 else "")
        profile.refresh_from_db()
        self.assertEqual(profile.status, "submitted")
        self.assertEqual(self.driver.credentials.get(kind="license").status, "pending")
        self.assertEqual(AuditLog.objects.get(action="dossier.correct").detail["ticket"], ticket.pk)
        self.assertEqual(self.put_profile().status_code, 403)
        self.assertEqual(self.review().status_code, 200)
        self.driver.refresh_from_db()
        self.assertTrue(self.driver.verified)

    def correction_form(self, model, case):
        self.operator.is_staff = True
        self.operator.save(update_fields=["is_staff"])
        client = Client()
        client.force_login(self.operator)
        url = reverse(f"admin:logistics_{model}_correct", args=[case.pk])
        page = client.get(url)
        self.assertEqual(page.status_code, 200)
        fields = {
            key: json.dumps(value) if isinstance(value, dict) else (value if value is not None else "")
            for key, value in page.context["form"].initial.items()
        }
        return client, url, fields

    def test_owner_correction_rejects_another_users_ticket_and_stale_version(self):
        self.owner.first_name, self.owner.last_name = "Owner", "Test"
        self.owner.national_id, self.owner.postal_code = "0000000019", "1234567890"
        self.owner.save()
        identity = OwnerIdentity.objects.create(user=self.owner, id_type="national_card", status="rejected")
        client, url, fields = self.correction_form("owneridentity", identity)
        own = Ticket.objects.create(user=self.owner, subject="اصلاح نام")
        other = Ticket.objects.create(user=self.other, subject="گفت‌وگوی کاربر دیگر")
        for ticket in (own, other):
            TicketMessage.objects.create(ticket=ticket, author=ticket.user, body="درخواست اصلاح اطلاعات")
        fields.update(user_full_name="Updated Test", reason="نام با مدرک تطبیق داده شد")
        foreign = client.post(url, {**fields, "ticket": other.pk})
        self.assertEqual(foreign.status_code, 200)
        self.assertIn("ticket", foreign.context["form"].errors)
        self.assertEqual(client.post(url, {**fields, "ticket": own.pk}).status_code, 302)
        accepted = client.post(url, {**fields, "ticket": own.pk, "user_full_name": "Stale Test"})
        self.assertContains(accepted, "نسخهٔ پرونده تغییر کرده است")
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, "Updated")
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.patch("/api/auth/me/", {"first_name": "Applicant"}, format="json").status_code, 403)

    def test_legacy_driver_saves_identity_license_then_classifies_existing_vehicle(self):
        profile = DriverProfile.objects.create(user=self.driver)
        vehicle = Vehicle.objects.create(
            driver=self.driver, kind="truck", plate="12ب34567", capacity=12,
            license_number="OLD-VEHICLE-REFERENCE",
        )
        data = {
            "kind": vehicle.kind, "plate": vehicle.plate, "capacity": "12.00",
            "tractor_type": "single_truck", "trailer_type": "open",
            "smart_card_number": "1234567", "license_number": vehicle.license_number,
        }

        incomplete = self.client.put("/api/vehicle/", data, format="json")
        self.assertEqual(incomplete.status_code, 400, incomplete.data)
        self.assertIn("license_number", incomplete.data)

        invalid_identity = self.put_profile(license_number="12345")
        self.assertEqual(invalid_identity.status_code, 400, invalid_identity.data)
        identity = self.put_profile(
            first_name="علی", last_name="احمدی", license_number="۰۱۲۳۴۵۶۷۸۹",
        )
        self.assertEqual(identity.status_code, 200, identity.data)
        profile.refresh_from_db()
        self.assertEqual(profile.license_number, "0123456789")

        mismatched = self.client.put(
            "/api/vehicle/", {**data, "license_number": "9876543210"}, format="json",
        )
        self.assertEqual(mismatched.status_code, 400, mismatched.data)
        saved = self.client.put(
            "/api/vehicle/", {**data, "license_number": profile.license_number}, format="json",
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["id"], vehicle.pk)
        vehicle.refresh_from_db()
        self.assertEqual(vehicle.license_number, profile.license_number)
        self.assertEqual((vehicle.tractor_type, vehicle.trailer_type), ("single_truck", "open"))

    def test_owner_can_replace_a_rejected_image_and_send_for_review_again(self):
        self.owner.first_name, self.owner.last_name = "Owner", "Test"
        self.owner.national_id, self.owner.postal_code = "0000000019", "1234567890"
        self.owner.save()
        identity = OwnerIdentity.objects.create(user=self.owner, id_type="national_card")
        self.client.force_authenticate(self.owner)
        endpoint = f"owner-identity/{identity.pk}/"
        for slot in ("document", "selfie"):
            result = self.client.post("/api/" + endpoint + "files/", {"slot": slot, "file": self.image()}, format="multipart")
            self.assertEqual(result.status_code, 200, result.data)
        original_urls = {file["slot"]: file["url"] for file in result.data["files"]}
        original_files = list(identity.files.order_by("pk").values_list("file", flat=True))
        switched = self.post("owner-identity/", {"id_type": "birth_certificate"})
        self.assertEqual(switched.status_code, 400, switched.data)
        identity.refresh_from_db()
        self.assertEqual(identity.id_type, "national_card")
        self.assertEqual(list(identity.files.order_by("pk").values_list("file", flat=True)), original_files)
        OwnerIdentity.objects.filter(pk=identity.pk).update(status="rejected", first_seen_at=timezone.now())
        self.assertEqual(self.post(endpoint + "submit/", {}).status_code, 400)
        result = self.client.post("/api/" + endpoint + "files/", {"slot": "document", "file": self.image()}, format="multipart")
        self.assertEqual(result.status_code, 200, result.data)
        replaced_urls = {file["slot"]: file["url"] for file in result.data["files"]}
        self.assertNotEqual(replaced_urls["document"], original_urls["document"])
        self.assertEqual(replaced_urls["selfie"], original_urls["selfie"])
        self.assertTrue(result.data["replacement_ready"])
        self.assertEqual(self.post(endpoint + "submit/", {}).data["status"], "pending")

    def test_driver_cannot_switch_after_uploading_an_identity_pair(self):
        endpoint = "/api/onboarding/documents/"
        responses = []
        for kind in ("shenasnameh", "shenasnameh_selfie", "shenasnameh"):
            result = self.client.post(endpoint, {"kind": kind, "file": self.image()}, format="multipart")
            self.assertEqual(result.status_code, 201, result.data)
            responses.append(result.data)
        self.assertEqual(responses[0]["id"], responses[2]["id"])
        self.assertNotEqual(responses[0]["url"], responses[2]["url"])
        switched = self.client.post(
            endpoint, {"kind": "national_card", "file": self.image()}, format="multipart"
        )
        self.assertEqual(switched.status_code, 400, switched.data)
        self.assertCountEqual(
            self.driver.credentials.values_list("kind", flat=True),
            ["shenasnameh", "shenasnameh_selfie"],
        )

    def test_driver_identity_and_license_photos_are_enough_for_approval(self):
        response = self.client.patch(
            "/api/onboarding/",
            {"first_name": "Test", "last_name": "Driver", "national_id": "0000000019",
             "license_number": "0123456789"}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["user"]["first_name"], "Test")
        response = self.client.put(
            "/api/vehicle/",
            {"kind": "truck", "plate": "12ب34567", "capacity": 10, "license_number": "0123456789",
             "tractor_type": "single_truck", "trailer_type": "open", "smart_card_number": "1234567"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        response = self.client.post("/api/onboarding/documents/",
                                    {"kind": "license", "file": self.image()}, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.post("onboarding/submit/", {}).status_code, 400)
        response = self.client.post("/api/onboarding/documents/",
                                    {"kind": "license_selfie", "file": self.image()}, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.post("onboarding/submit/", {}).status_code, 200)
        self.assertEqual(self.put_profile().status_code, 200)
        self.client.force_authenticate(self.operator)
        self.assertFalse(self.client.get(f"/api/drivers/{self.driver.pk}/profile/").data["editable"])
        self.client.force_authenticate(self.driver)
        self.assertEqual(self.put_profile().status_code, 403)
        self.assertEqual(self.review().status_code, 200)
        self.driver.refresh_from_db()
        self.client.force_authenticate(self.driver)
        response = self.client.get("/api/auth/me/")
        self.assertTrue(response.data["driver_market_enabled"])
        self.assertTrue(Notification.objects.filter(user=self.driver, kind="document").exists())
        response = self.client.put("/api/vehicle/", {"available": False}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["plate"], "12ب34567")

    def test_credential_download_private(self):
        self.prepare()
        doc = self.driver.credentials.first()
        url = f"/api/credentials/{doc.pk}/download/"
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        b"".join(r.streaming_content)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_authenticate(self.operator)
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        b"".join(r.streaming_content)

    def test_bad_file_rejected(self):
        for name, body in [
            ("x.png", b"not image"),
            ("x.pdf", b"%PDF-1.4 invalid"),
            ("x.html", b"html"),
        ]:
            r = self.client.post(
                "/api/onboarding/documents/",
                {"kind": "license", "file": SimpleUploadedFile(name, body)},
                format="multipart",
            )
            self.assertEqual(r.status_code, 400)

    def test_invalid_document_kind(self):
        self.assertEqual(
            self.client.post(
                "/api/onboarding/documents/",
                {"kind": "unknown", "file": self.image()},
                format="multipart",
            ).status_code,
            400,
        )

    def test_crm_operator_only(self):
        for p in ["crm/leads/", "crm/followups/", "control-room/"]:
            self.assertEqual(self.client.get("/api/" + p).status_code, 403)

    def test_contact_creates_lead_once(self):
        r = self.post(
            "contact/",
            {
                "name": "Fictional contact",
                "phone": "09120000007",
                "message": "Need freight",
            },
        )
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Lead.objects.count(), 1)
        self.assertEqual(Lead.objects.get().source, "website")

    def test_lead_activity_and_stage_history(self):
        self.client.force_authenticate(self.operator)
        r = self.post("crm/leads/", {"name": "Client", "phone": "09120000007"})
        self.assertEqual(r.status_code, 201)
        pk = r.data["id"]
        self.assertEqual(
            self.post(
                f"crm/leads/{pk}/activity/",
                {"kind": "call", "body": "Contacted client"},
            ).status_code,
            201,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/crm/leads/{pk}/", {"stage": "qualified"}, format="json"
            ).status_code,
            200,
        )
        self.assertEqual(CRMActivity.objects.filter(lead_id=pk).count(), 2)

    def test_lead_assignment_to_customer_rejected(self):
        self.client.force_authenticate(self.operator)
        self.assertEqual(
            self.post(
                "crm/leads/",
                {
                    "name": "Client",
                    "phone": "09120000007",
                    "assigned_to": self.owner.pk,
                },
            ).status_code,
            400,
        )

    def test_followup_completion(self):
        self.client.force_authenticate(self.operator)
        r = self.post(
            "crm/followups/",
            {
                "title": "Call back",
                "assigned_to": self.operator.pk,
                "due_at": (timezone.now() + timedelta(hours=1)).isoformat(),
            },
        )
        self.assertEqual(r.status_code, 201)
        pk = r.data["id"]
        r = self.client.patch(
            f"/api/crm/followups/{pk}/", {"done": True}, format="json"
        )
        self.assertIsNotNone(r.data["completed_at"])
        r = self.client.patch(
            f"/api/crm/followups/{pk}/", {"done": False}, format="json"
        )
        self.assertIsNone(r.data["completed_at"])

    def test_address_book_isolation(self):
        self.client.force_authenticate(self.owner)
        r = self.post(
            "addresses/",
            {
                "label": "Test",
                "city": "A",
                "address": "Address",
                "recipient_name": "R",
                "phone": "09120000008",
            },
        )
        self.assertEqual(r.status_code, 201)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get("/api/addresses/").data["count"], 0)
        self.assertEqual(
            self.client.patch(
                f"/api/addresses/{r.data['id']}/", {"label": "hack"}, format="json"
            ).status_code,
            404,
        )

    def test_incident_scope_and_resolution(self):
        s = self.shipment(status="in_transit")
        self.client.force_authenticate(self.other)
        self.assertEqual(
            self.post(
                "incidents/",
                {"shipment": s.pk, "kind": "damage", "description": "Damaged cargo"},
            ).status_code,
            400,
        )
        self.client.force_authenticate(self.owner)
        r = self.post(
            "incidents/",
            {
                "shipment": s.pk,
                "kind": "damage",
                "description": "Damaged cargo",
                "severity": "critical",
            },
        )
        self.assertEqual(r.status_code, 201)
        pk = r.data["id"]
        self.assertEqual(
            self.post(
                f"incidents/{pk}/resolve/", {"resolution": "Resolved damage"}
            ).status_code,
            403,
        )
        self.client.force_authenticate(self.operator)
        self.assertEqual(
            self.post(
                f"incidents/{pk}/resolve/",
                {"resolution": "Restored and inspected by team"},
            ).status_code,
            200,
        )

    def test_critical_incident_blocks_movement(self):
        s = self.shipment(status="loading")
        Inspection.objects.create(
            shipment=s,
            inspector=self.inspector,
            stage="loading",
            packaging_ok=True,
            weight_ok=True,
            vehicle_ok=True,
            seal_number="TEST",
            passed=True,
        )
        Incident.objects.create(
            shipment=s,
            reporter=self.owner,
            kind="damage",
            severity="critical",
            description="Test issue",
        )
        self.client.force_authenticate(self.driver)
        self.assertEqual(
            self.post(
                f"shipments/{s.pk}/transition/", {"status": "in_transit"}
            ).status_code,
            400,
        )

    def test_partial_payment_and_overpayment(self):
        s = self.shipment(status="completed")
        i = Invoice.objects.create(shipment=s, amount=10000)
        self.client.force_authenticate(self.operator)
        self.assertEqual(
            self.post(
                f"invoices/{i.pk}/payments/",
                {"amount": 4000, "reference": "TEST-PART-1"},
            ).status_code,
            201,
        )
        self.assertEqual(
            self.post(
                f"invoices/{i.pk}/payments/",
                {"amount": 4000, "reference": "TEST-PART-1"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                f"invoices/{i.pk}/payments/",
                {"amount": 7000, "reference": "TEST-PART-2"},
            ).status_code,
            400,
        )
        d = self.client.get("/api/dashboard/").data
        self.assertEqual(d["revenue"], 4000)
        self.assertEqual(d["unpaid"], 6000)
        self.assertEqual(
            self.post(
                f"invoices/{i.pk}/payments/",
                {"amount": 6000, "reference": "TEST-PART-2"},
            ).status_code,
            201,
        )
        i.refresh_from_db()
        self.assertEqual(i.status, "paid")

    def test_owner_cannot_record_payment(self):
        i = Invoice.objects.create(
            shipment=self.shipment(status="completed"), amount=10000
        )
        self.client.force_authenticate(self.owner)
        self.assertEqual(
            self.post(
                f"invoices/{i.pk}/payments/",
                {"amount": 4000, "reference": "TEST-PART-1"},
            ).status_code,
            403,
        )

    def test_control_room_stale_and_missing(self):
        s = self.shipment(status="in_transit")
        s2 = self.shipment(status="in_transit")
        p = LocationPing.objects.create(
            shipment=s, driver=self.driver, latitude=36, longitude=50, accuracy=20
        )
        LocationPing.objects.filter(pk=p.pk).update(
            created_at=timezone.now() - timedelta(minutes=8),
            observed_at=timezone.now() - timedelta(minutes=8),
        )
        self.client.force_authenticate(self.operator)
        r = self.client.get("/api/control-room/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["positions"][0]["stale"])
        self.assertIn(s2.pk, [v["id"] for v in r.data["moving_without_location"]])

    def test_owner_replaces_only_the_rejected_image(self):
        self.owner.first_name, self.owner.last_name = "Owner", "Test"
        self.owner.national_id, self.owner.postal_code = "0000000019", "1234567890"
        self.owner.save()
        identity = OwnerIdentity.objects.create(user=self.owner, id_type="national_card")
        endpoint = f"owner-identity/{identity.pk}/"
        self.client.force_authenticate(self.owner)
        for slot in ("document", "selfie"):
            result = self.client.post("/api/" + endpoint + "files/", {"slot": slot, "file": self.image()}, format="multipart")
            self.assertEqual(result.status_code, 200, result.data)
        self.client.force_authenticate(self.operator)
        reviewed = self.post(endpoint + "review/", {
            "status": "rejected",
            "files": {"document": {"status": "rejected", "note": "تصویر کارت ناخواناست"}, "selfie": {"status": "approved"}},
        })
        self.assertEqual(reviewed.status_code, 200, reviewed.data)
        images = {file["slot"]: file for file in reviewed.data["files"]}
        self.assertEqual(images["document"]["review_note"], "تصویر کارت ناخواناست")
        self.assertEqual(images["selfie"]["review_status"], "approved")
        self.client.force_authenticate(self.owner)
        disallowed = self.client.post("/api/" + endpoint + "files/", {"slot": "selfie", "file": self.image()}, format="multipart")
        self.assertEqual(disallowed.status_code, 403)
        allowed = self.client.post("/api/" + endpoint + "files/", {"slot": "document", "file": self.image()}, format="multipart")
        self.assertEqual(allowed.status_code, 200, allowed.data)
        self.assertTrue(allowed.data["replacement_ready"])
        resubmitted = self.post(endpoint + "submit/", {})
        self.assertEqual(resubmitted.data["status"], "pending")
        self.assertEqual(next(file for file in resubmitted.data["files"] if file["slot"] == "selfie")["url"], images["selfie"]["url"])
