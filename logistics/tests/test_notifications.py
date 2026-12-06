from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from logistics.models import Notification, User


@override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
class NotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="notice-owner", phone="09120000671")
        cls.other = User.objects.create_user(username="notice-other", phone="09120000672")
        cls.earlier = Notification.objects.create(
            user=cls.owner, title="وضعیت بار به‌روزرسانی شد", body="بارگیری تأیید شد."
        )
        cls.latest = Notification.objects.create(user=cls.owner, title="صورتحساب جدید")
        Notification.objects.filter(pk=cls.latest.pk).update(created_at=cls.earlier.created_at)
        cls.private = Notification.objects.create(user=cls.other, title="اعلان حساب دیگر")

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def test_list_shows_only_current_account_newest_first(self):
        response = self.client.get("/api/notifications/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(
            [item["id"] for item in response.data["results"]],
            [self.latest.pk, self.earlier.pk],
        )
        self.assertFalse(response.data["results"][0]["read"])
        self.assertEqual(response.data["results"][1]["body"], self.earlier.body)

    def test_read_one_updates_unread_count_and_is_idempotent(self):
        path = f"/api/notifications/{self.latest.pk}/read/"
        for _ in range(2):
            response = self.client.post(path)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data["read"])

        self.earlier.refresh_from_db()
        self.assertFalse(self.earlier.read)
        self.assertEqual(self.client.get("/api/dashboard/").data["notifications"], 1)

    def test_read_all_marks_every_page_without_touching_other_accounts(self):
        Notification.objects.bulk_create(
            [Notification(user=self.owner, title=f"اعلان آزمایشی {i}") for i in range(30)]
        )
        first_page = self.client.get("/api/notifications/").data
        self.assertEqual(first_page["count"], 32)
        self.assertEqual(len(first_page["results"]), 30)
        self.assertIsNotNone(first_page["next"])

        response = self.client.post("/api/notifications/read_all/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Notification.objects.filter(user=self.owner, read=False).exists())
        self.private.refresh_from_db()
        self.assertFalse(self.private.read)
        self.assertEqual(self.client.get("/api/dashboard/").data["notifications"], 0)

    def test_private_notifications_cannot_be_viewed_or_marked_read(self):
        detail = f"/api/notifications/{self.private.pk}/"
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.post(detail + "read/").status_code, 404)

        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get("/api/notifications/").status_code, 403)
        self.assertEqual(self.client.post("/api/notifications/read_all/").status_code, 403)
        self.private.refresh_from_db()
        self.assertFalse(self.private.read)
