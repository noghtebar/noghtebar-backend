import json
import tempfile
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image

from logistics.driver_flow import notify_matching_drivers
from logistics.models import Invoice, Notification, Shipment, SmsOutbox, User, Vehicle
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

    @override_settings(ROAD_ROUTING_URL="https://routing.example", ROAD_ROUTING_PROFILE="truck")
    @patch("logistics.road_routing.urlopen")
    def test_driver_detail_uses_cached_road_distance_and_duration(self, request_route):
        request_route.return_value.__enter__.return_value = BytesIO(
            b'{"code":"Ok","routes":[{"distance":907340,"duration":30600}]}'
        )
        shipment = self.shipment(status="assigned", driver=self.users["driver"])
        self.as_role("driver")
        path = f"/api/shipments/{shipment.pk}/"
        detail = self.client.get(path)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["route_km"], 907.3)
        self.assertEqual(detail.data["eta_minutes"], 510)
        self.assertEqual(self.client.get(path).data["eta_minutes"], 510)
        request_route.assert_called_once()
        self.assertIn("/route/v1/truck/", request_route.call_args.args[0])

    def test_pre_release_application_can_insert_after_shipment_migrations(self):
        previous_apps = MigrationLoader(None).project_state(
            [("logistics", "0023_merge_admin_sms_and_user_session")]
        ).apps
        PreviousShipment = previous_apps.get_model("logistics", "Shipment")
        created = PreviousShipment.objects.create(
            owner_id=self.users["owner"].pk, **self.payload(),
        )

        shipment = Shipment.objects.get(pk=created.pk)
        self.assertEqual(shipment.tractor_type, "")
        self.assertEqual(shipment.trailer_variants, [])
        self.assertEqual((shipment.origin_province, shipment.destination_province), ("", ""))
        self.assertEqual((shipment.origin_city_id, shipment.destination_city_id), (None, None))

    def test_pre_release_application_can_insert_owner_photos_after_migrations(self):
        apps = MigrationLoader(None).project_state(
            [("logistics", "0026_merge_shipment_defaults_and_dossier")]
        ).apps
        old_file = apps.get_model("logistics", "OwnerKycFile")
        identity = self.users["owner"].owner_identity
        row = old_file.objects.create(identity_id=identity.pk, slot="document", file="test.png")
        current = identity.files.get(pk=row.pk)
        self.assertEqual((current.review_status, current.review_note), ("", ""))

    def test_owner_can_register_a_shipment_for_their_own_account(self):
        owner = self.users["owner"]
        payload = self.payload(
            tractor_type="trailer",
            trailer_variants=["flatbed"],
            origin_province="تهران",
            origin_zone="غرب و شمال غرب",
            origin_lat=35.71,
            origin_lng=51.33,
            destination_province="خراسان رضوی",
        )
        payload.pop("recipient_name")
        payload.pop("recipient_phone")

        other = self.post("shipments/", {**payload, "recipient_is_self": False})
        self.assertEqual(other.status_code, 400, other.data)
        self.assertIn("recipient_name", other.data)
        self.assertIn("recipient_phone", other.data)

        own = self.post("shipments/", {**payload, "recipient_is_self": True})
        self.assertEqual(own.status_code, 201, own.data)
        shipment = Shipment.objects.get(pk=own.data["id"])
        self.assertEqual(shipment.recipient_name, owner.get_full_name() or owner.phone)
        self.assertEqual(shipment.recipient_phone, owner.phone)
        self.assertEqual(shipment.recipient_national_id, owner.national_id)
        self.assertEqual(shipment.recipient_postal_code, owner.postal_code)

    def test_self_recipient_name_must_fit_the_shipment_field(self):
        owner = self.users["owner"]
        payload = self.payload(recipient_is_self=True)
        payload.pop("recipient_name")
        payload.pop("recipient_phone")
        max_length = Shipment._meta.get_field("recipient_name").max_length

        owner.first_name = "ا" * max_length
        owner.last_name = ""
        owner.save(update_fields=["first_name", "last_name"])
        accepted = self.post("shipments/", payload)
        self.assertEqual(accepted.status_code, 201, accepted.data)
        self.assertEqual(
            Shipment.objects.get(pk=accepted.data["id"]).recipient_name, owner.first_name
        )

        owner.first_name += "ا"
        owner.save(update_fields=["first_name"])
        shipment_count = Shipment.objects.count()
        rejected = self.post("shipments/", payload)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertIn(f"بیش از {max_length} کاراکتر", rejected.data["recipient_name"][0])
        self.assertEqual(Shipment.objects.count(), shipment_count)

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

    def test_matching_unverified_driver_can_preview_but_cannot_accept(self):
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
        self.assertEqual(self.client.get("/api/shipments/?tab=offered").data["count"], 0)
        self.assertEqual(self.client.get(f"/api/shipments/{offer.pk}/").status_code, 404)
        Vehicle.objects.create(driver=driver, kind="trailer", plate="preview", capacity=24)
        driver.refresh_from_db()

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

    def test_market_requires_tractor_trailer_dimensions_and_capacity(self):
        driver = self.users["driver"]
        Vehicle.objects.filter(driver=driver).update(
            kind="truck", tractor_type="کامیون تک", trailer_type="روباز",
            specs={"length": "۵٫۸-۶٫۲", "width": "2.5m", "roomHeight": "2.8-3"},
        )
        driver.refresh_from_db()

        def offer(**overrides):
            return self.shipment(**{
                "status": "approved", "vehicle_type": "truck",
                "tractor_type": "single_truck", "trailer_variants": ["covered", "open"],
                "length_m": "6.20", "width_m": "2.50", "height_m": "4.00",
                **overrides,
            })

        created = self.post("shipments/", self.payload(
            tractor_type="single_truck", trailer_variants=["covered", "open"],
            length_m="6.20", width_m="2.50", height_m="4.00",
            origin_province="تهران", origin_city_id=1230001001576,
            origin_zone="غرب و شمال غرب", origin_lat=35.71, origin_lng=51.33,
            destination_province="خراسان رضوی", destination_city_id=10900016001392,
        ))
        self.assertEqual(created.status_code, 201, created.data)
        shipment_id = created.data["id"]
        self.as_role("operator")
        approved = self.post(f"shipments/{shipment_id}/transition/", {"status": "approved"})
        self.assertEqual(approved.status_code, 200, approved.data)
        mismatches = [
            offer(tractor_type="tandem_truck"), offer(trailer_variants=["covered"]),
            offer(length_m="6.21"), offer(width_m="2.51"), offer(weight="10.01"),
        ]
        for shipment in mismatches:
            notify_matching_drivers(shipment)
        self.assertEqual(
            list(Notification.objects.filter(user=driver, kind="offer").values_list("shipment_id", flat=True)),
            [shipment_id],
        )
        self.as_role("driver")
        for path in (
            "/api/shipments/?tab=offered",
            "/api/shipments/route-search/?origin=تهران",
            "/api/shipments/nearby/?lat=35.7&lng=51.4&band=50",
        ):
            with self.subTest(path=path):
                result = self.client.get(path)
                self.assertEqual(result.status_code, 200, result.data)
                rows = result.data["results"] if isinstance(result.data, dict) else result.data
                self.assertEqual([row["id"] for row in rows], [shipment_id])
        for shipment in mismatches:
            self.assertEqual(self.post(f"shipments/{shipment.pk}/accept/", {}).status_code, 404)
        accepted = self.post(f"shipments/{shipment_id}/accept/", {})
        self.assertEqual(accepted.status_code, 200, accepted.data)

    def test_market_filters_legacy_vehicle_specs_and_explicit_trailer_types(self):
        driver = self.users["driver"]
        Vehicle.objects.filter(driver=driver).update(
            kind="truck",
            tractor_type="single_truck",
            trailer_type="covered",
            specs=json.dumps({"length": "۵٫۸-۶٫۲", "roomHeight": "2.8-3"}),
        )
        driver.refresh_from_db()
        matching = self.shipment(
            status="approved", vehicle_type="truck", tractor_type="single_truck",
            trailer_variants=["covered"], length_m="6.20", height_m="3.00",
        )
        legacy = self.shipment(status="approved", vehicle_type="truck", trailer_type="مسقف")
        mismatches = [
            self.shipment(
                status="approved", vehicle_type="truck", tractor_type="single_truck",
                trailer_variants=["covered"], height_m="3.01",
            ),
            self.shipment(
                status="approved", vehicle_type="truck", tractor_type="single_truck",
                trailer_variants=["covered"], length_m="6.21",
            ),
            self.shipment(status="approved", vehicle_type="truck", trailer_type="مدل ناشناخته"),
            self.shipment(
                status="approved", vehicle_type="truck", tractor_type="single_truck",
                trailer_variants=["covered"], weight="10.01",
            ),
        ]
        self.as_role("driver")
        response = self.client.get("/api/shipments/?tab=offered")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({row["id"] for row in response.data["results"]}, {matching.pk, legacy.pk})
        for shipment in mismatches:
            with self.subTest(shipment=shipment.pk):
                self.assertEqual(self.client.get(f"/api/shipments/{shipment.pk}/").status_code, 404)

    def test_market_uses_a_khavar_drivers_registered_weight_band(self):
        driver = self.users["driver"]
        Vehicle.objects.filter(driver=driver).update(
            kind="truck", tractor_type="khavar", trailer_type="covered", capacity=8,
            specs={"weight": "۳-۵"},
        )
        driver.refresh_from_db()
        self.shipment(
            status="approved", vehicle_type="truck", tractor_type="khavar",
            trailer_variants=["covered"], weight="5.01",
        )
        matching = self.shipment(
            status="approved", vehicle_type="truck", tractor_type="khavar",
            trailer_variants=["covered"], weight="5.00",
        )

        self.as_role("driver")
        response = self.client.get("/api/shipments/?tab=offered")
        self.assertEqual([row["id"] for row in response.data["results"]], [matching.pk])

    def test_owner_registration_validates_legacy_limits_and_recipient(self):
        payload = self.payload(
            tractor_type="trailer", trailer_variants=["flatbed", "edged"],
            cargo_type="سایر", cargo_note="قطعات صنعتی",
            origin_province="تهران", origin_zone="غرب و شمال غرب",
            origin_lat=35.71, origin_lng=51.33, destination_province="خراسان رضوی",
            length_m="20.00", recipient_is_self=False,
            recipient_national_id="۱۲۳۴۵۶۷۸۹۱", recipient_postal_code="۱۳۴۷۶۹۸۲۱۴",
        )
        for field, invalid in (
            ("length_m", "20.01"), ("width_m", 0), ("height_m", -1),
            ("origin_zone", "نامعتبر"), ("origin_lat", 30.1),
            ("trailer_variants", ["covered"]), ("recipient_postal_code", "1234567890"),
            ("recipient_national_id", "1234567890"),
        ):
            with self.subTest(field=field):
                response = self.post("shipments/", {**payload, field: invalid})
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(field, response.data)
        created = self.post("shipments/", payload)
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["trailer_variants"], ["flatbed", "edged"])
        self.assertEqual(created.data["recipient_national_id"], "1234567891")
        self.assertEqual(created.data["recipient_postal_code"], "1347698214")
        self.assertIsNone(created.data["package_count"])
        self.assertEqual(created.data["packaging"], "")
        own = self.post("shipments/", {**payload, "recipient_is_self": True})
        self.assertEqual(own.status_code, 201, own.data)
        self.assertEqual(own.data["recipient_phone"], self.users["owner"].phone)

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

    def test_driver_places_use_old_project_spellings_and_distinguish_same_named_cities(self):
        target = self.shipment(status="approved", destination="بهارستان", destination_province="بوشهر")
        self.shipment(status="approved", destination="شهر بهارستان", destination_province="اصفهان")
        self.shipment(status="approved", destination="شهر بهارستان")
        self.as_role("driver")
        places = self.client.get("/api/places/", {"catalog": "driver"}).data
        self.assertEqual(len(places["provinces"]), 31)
        self.assertEqual(len(places["cities"]), 1458)
        self.assertIn(("تهران", "رباطکریم"), {(city["province"], city["name"]) for city in places["cities"]})
        results = self.client.get(
            "/api/shipments/route-search/", {"destination": "بهارستان", "destination_province": "بوشهر"}
        )
        self.assertEqual([row["id"] for row in results.data], [target.pk])

    def test_route_search_finds_legacy_city_prefix_for_a_unique_city(self):
        target = self.shipment(status="approved", destination="شهر ساری")
        self.shipment(status="approved", destination="شهر ساری", destination_province="بوشهر")
        self.shipment(status="approved", destination="شهر ساری آزمایشی")
        self.as_role("driver")
        results = self.client.get(
            "/api/shipments/route-search/", {"destination": "ساری", "destination_province": "مازندران"}
        )
        self.assertEqual(results.status_code, 200, results.data)
        self.assertEqual([row["id"] for row in results.data], [target.pk])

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

    def test_pod_with_code_and_no_photos_releases_driver(self):
        shipment = self.shipment(
            status="near_destination",
            driver=self.users["driver"],
            inspector=self.users["inspector"],
        )
        next_offer = self.shipment(status="approved", vehicle_type="trailer")
        self.as_role("driver")
        early = self.post(f"shipments/{shipment.pk}/pod/", {"code": "0000"})
        self.assertEqual(early.status_code, 400)
        self.assertIn("کد تحویل نادرست است", str(early.data))
        blocked = self.post(f"shipments/{next_offer.pk}/accept/", {})
        self.assertEqual(blocked.status_code, 400, blocked.data)
        self.assertIn("یک بار فعال", str(blocked.data))
        self.post(f"shipments/{shipment.pk}/delivery-code/", {})
        sms = SmsOutbox.objects.filter(phone="09120000008").latest("id")
        code = sms.body.rsplit(":", 1)[-1].strip()
        done = self.post(f"shipments/{shipment.pk}/pod/", {"code": code})
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(done.data["status"], "delivered")
        self.assertTrue(done.data["pod"]["verified"])
        self.assertEqual(done.data["pod"]["photo_count"], 0)

        dashboard = self.client.get("/api/dashboard/")
        self.assertEqual(dashboard.status_code, 200, dashboard.data)
        self.assertEqual((dashboard.data["active"], dashboard.data["delivered"]), (0, 1))
        summary = dashboard.data["driver"]
        self.assertEqual((summary["active"], summary["completed"]), (0, 1))
        active = self.client.get("/api/shipments/?tab=active").data["results"]
        history = self.client.get("/api/shipments/?tab=history").data["results"]
        self.assertEqual(active, [])
        self.assertEqual([row["id"] for row in history], [shipment.pk])

        accepted = self.post(f"shipments/{next_offer.pk}/accept/", {})
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(accepted.data["status"], "assigned")
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "delivered")

    def test_pod_with_reason_succeeds_without_code_or_photos(self):
        shipment = self.shipment(status="near_destination", driver=self.users["driver"])
        self.as_role("driver")
        path = f"shipments/{shipment.pk}/pod/"

        rejected = self.post(path, {"reason": "  "})
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertIn("ذکر دلیل تحویل بدون کد الزامی است", str(rejected.data))

        reason = "گیرنده پیامک را دریافت نکرد."
        delivered = self.post(path, {"reason": reason})
        self.assertEqual(delivered.status_code, 200, delivered.data)
        self.assertEqual(delivered.data["status"], "delivered")
        self.assertEqual(delivered.data["pod"]["exception_reason"], reason)
        self.assertEqual(delivered.data["pod"]["photo_count"], 0)
        self.as_role("owner")
        completed = self.post(f"shipments/{shipment.pk}/transition/", {"status": "completed"})
        self.assertEqual(completed.status_code, 200, completed.data)
        self.assertEqual(completed.data["status"], "completed")
        self.assertEqual(Invoice.objects.get(shipment=shipment).amount, shipment.price)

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
