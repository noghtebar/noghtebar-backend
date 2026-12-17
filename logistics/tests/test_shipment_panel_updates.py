from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from logistics.models import RealtimeEvent, Shipment, User
from logistics.serializers import ShipmentSerializer
from logistics.services import transition


class ShipmentPanelUpdatesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            "schedule-owner", phone="09120000185", role="owner",
            first_name="  علی   رضا  ", last_name="  احمدی  نژاد ",
        )
        cls.driver = User.objects.create_user("schedule-driver", phone="09120000186", role="driver")
        cls.shipment = Shipment.objects.create(
            owner=cls.owner, driver=cls.driver, status="assigned", title="آزمون",
            origin="قزوین", destination="تهران", weight=2, price=10000, vehicle_type="truck",
            pickup_date=datetime(2026, 12, 17).date(),
        )

    def test_schedule_rejects_started_windows_today_but_allows_future_days(self):
        now = datetime(2026, 12, 17, 10, 30, tzinfo=timezone.utc)
        with patch("django.utils.timezone.now", return_value=now):
            for day, window, valid in (
                (self.shipment.pickup_date, "08-12", False),
                (self.shipment.pickup_date, "12-16", False),
                (self.shipment.pickup_date, "16-20,20-24", True),
                (self.shipment.pickup_date + timedelta(days=1), "08-12", True),
            ):
                with self.subTest(day=day, window=window):
                    serializer = ShipmentSerializer(
                        self.shipment,
                        data={"pickup_date": day.isoformat(), "pickup_window": window},
                        partial=True,
                    )
                    self.assertEqual(serializer.is_valid(), valid, serializer.errors)
                    if not valid:
                        self.assertIn("pickup_window", serializer.errors)

    def test_driver_can_report_arrival_without_starting_pickup(self):
        result = transition(self.shipment.pk, self.driver, "arrived_pickup")
        self.assertEqual(result.status, "arrived_pickup")
        self.assertEqual(result.events.last().status, "arrived_pickup")
        for user_id in (self.owner.pk, self.driver.pk, None):
            self.assertTrue(RealtimeEvent.objects.filter(kind="shipment.changed", user_id=user_id).exists())

    def test_profile_changes_invalidate_the_account_and_operations(self):
        client = APIClient()
        client.force_authenticate(self.owner)
        response = client.patch("/api/auth/me/", {"first_name": "محمد   علی"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["name"], "محمد علی احمدی نژاد")
        for user_id in (self.owner.pk, None):
            self.assertTrue(RealtimeEvent.objects.filter(kind="profile.changed", user_id=user_id).exists())

    def test_account_full_name_and_vehicle_standards_are_consistent(self):
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, "علی رضا")
        self.assertEqual(str(self.owner), "علی رضا احمدی نژاد")
        client = APIClient()
        client.force_authenticate(self.driver)
        response = client.get("/api/vehicle-standards/")
        self.assertEqual(response.status_code, 200)
        standard = response.json()["tractors"]["trailer"]
        self.assertEqual(standard["capacityTons"], 27)
        self.assertIn("widthCm", standard["trailers"]["flatbed"])
