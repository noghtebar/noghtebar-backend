from datetime import datetime, timedelta, timezone

from django.test import TestCase
from django.urls import reverse

from logistics.models import DriverProfile, OwnerIdentity, User


class VerificationOrderTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.operator = User.objects.create_superuser(
            "queue-operator", role="operator", phone="09120000150"
        )
        cls.owners = cls.make_dossiers("owner", OwnerIdentity, "pending", "missing", 160)
        cls.drivers = cls.make_dossiers("driver", DriverProfile, "submitted", "draft", 170)

    @classmethod
    def make_dossiers(cls, role, model, pending, incomplete, phone_start):
        base = datetime(2026, 12, 16, 8, 30, tzinfo=timezone.utc)
        cases = {}
        for offset, (key, status, minutes) in enumerate((
            ("approved_new", "approved", 420),
            ("pending_old", pending, 20),
            ("rejected_old", "rejected", 110),
            ("pending_new", pending, 55),
            ("draft", incomplete, 500),
            ("approved_old", "approved", 400),
            ("rejected_new", "rejected", 130),
            ("pending_tie", pending, 55),
        )):
            stamp = base + timedelta(minutes=minutes)
            user = User.objects.create_user(
                f"{role}-{key}", role=role, verified=status == "approved",
                phone=f"09120000{phone_start + offset}", date_joined=stamp,
            )
            fields = (
                {"id_type": OwnerIdentity.Kind.NATIONAL}
                if role == "owner"
                else {"submitted_at": None if key == "pending_tie" else stamp}
            )
            dossier = model.objects.create(user=user, status=status, **fields)
            model.objects.filter(pk=dossier.pk).update(
                updated_at=base if role == "driver" and dossier.submitted_at else stamp
            )
            cases[key] = dossier
        return cases

    def setUp(self):
        self.client.force_login(self.operator)

    order = (
        "pending_tie", "pending_new", "pending_old", "rejected_new", "rejected_old",
        "draft", "approved_new", "approved_old",
    )

    def test_dossier_pages_sort_by_state_and_full_timestamp(self):
        for model, records, pending in (
            ("owneridentity", self.owners, "pending"),
            ("driverprofile", self.drivers, "submitted"),
        ):
            url = reverse(f"admin:logistics_{model}_changelist")
            expected = [records[key].pk for key in self.order]
            for params in ({}, {"o": "2"}):
                with self.subTest(model=model, params=params):
                    result = self.client.get(url, params).context["cl"].result_list
                    self.assertEqual([row.pk for row in result], expected)
            result = self.client.get(url, {"status__exact": pending}).context["cl"].result_list
            self.assertEqual([row.pk for row in result], expected[:3])

    def test_verification_queues_in_operations_and_api(self):
        dashboard = self.client.get(reverse("admin:alamut_operations"))
        self.assertEqual(
            [row.pk for row in dashboard.context["queue"]],
            [self.drivers[key].pk for key in self.order[:3]],
        )
        control_room = self.client.get("/api/control-room/").json()["driver_queue"]
        self.assertEqual(
            [row["id"] for row in control_room],
            [self.drivers[key].user_id for key in self.order[:5]],
        )
        self.assertIsNotNone(control_room[0]["case_at"])
        owners = self.client.get("/api/owner-identity/", {"page": 1}).json()["results"]
        self.assertEqual([row["id"] for row in owners], [self.owners[key].pk for key in self.order])

    def test_account_directory_and_team_preserve_grouped_order(self):
        listing = self.client.get(reverse("admin:logistics_user_changelist"), {"role__exact": "driver"})
        self.assertEqual(
            [row.id for row in listing.context["cl"].result_list],
            [self.drivers[key].user_id for key in self.order],
        )
        team = self.client.get("/api/team/").json()
        self.assertEqual(
            [row["id"] for row in team if row["role"] == "driver"],
            [self.drivers[key].user_id for key in self.order],
        )
