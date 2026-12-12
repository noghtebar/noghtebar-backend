from datetime import timedelta

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group, Permission
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from logistics.models import (
    AdminPhoneLoginCode,
    AuditLog,
    DriverProfile,
    InspectorAccount,
    OwnerIdentity,
    PhoneLoginCode,
    Shipment,
    User,
)


@override_settings(MULTI_APP=False, SECURE_SSL_REDIRECT=False)
class UserManagementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = User.objects.create_superuser(
            username="root", phone="09120001101", role=User.Role.OPERATOR
        )
        cls.staff = User.objects.create_user(
            username="staff",
            phone="09120001102",
            role=User.Role.OPERATOR,
            is_staff=True,
        )
        cls.viewer = User.objects.create_user(
            username="viewer",
            phone="09120001103",
            role=User.Role.OPERATOR,
            is_staff=True,
            capabilities=[],
        )
        group = Group.objects.create(name="Account directory readers")
        group.permissions.add(
            Permission.objects.get(
                content_type__app_label="logistics", codename="view_user"
            )
        )
        cls.viewer.groups.add(group)
        cls.owner = User.objects.create_user(
            username="owner",
            phone="09120001104",
            role=User.Role.OWNER,
            first_name="مریم",
            last_name="رضایی",
            company="ترابر خزر",
        )
        cls.identity = OwnerIdentity.objects.create(
            user=cls.owner,
            id_type=OwnerIdentity.Kind.NATIONAL,
            status=OwnerIdentity.Status.APPROVED,
        )
        cls.driver = User.objects.create_user(
            username="driver",
            phone="09120001105",
            role=User.Role.DRIVER,
            is_active=False,
        )
        cls.driver_profile = DriverProfile.objects.create(
            user=cls.driver, status="submitted"
        )
        cls.inspector = User.objects.create_user(
            username="inspector", phone="09120001106", role=User.Role.INSPECTOR
        )
        cls.inspector_account = InspectorAccount.objects.create(user=cls.inspector)

    def setUp(self):
        self.client.force_login(self.root)
        self.list_url = reverse("admin:logistics_user_changelist")

    def account_url(self, user, field):
        return reverse("admin:logistics_user_account_operation", args=(user.pk, field))

    def change_url(self, user):
        return reverse("admin:logistics_user_change", args=(user.pk,))

    def change_account(self, user, field, value, **overrides):
        data = {
            "value": value,
            "reason": "اصلاح طبق درخواست کاربر",
            "confirm": "on",
            "revision": user.session_revision,
        }
        return self.client.post(self.account_url(user, field), data | overrides)

    def result_ids(self, **filters):
        response = self.client.get(self.list_url, filters)
        self.assertEqual(response.status_code, 200)
        return set(response.context["cl"].result_list.values_list("pk", flat=True))

    def test_directory_lists_all_accounts_and_combines_filters_with_search(self):
        self.assertContains(self.client.get(reverse("admin:index")), "مدیریت کاربران")
        self.assertEqual(
            self.result_ids(), set(User.objects.values_list("pk", flat=True))
        )
        self.assertEqual(
            self.result_ids(
                role__exact="driver",
                is_active__exact="0",
                verification="pending",
                q="۰۹۱۲۰۰۰۱۱۰۵",
            ),
            {self.driver.pk},
        )
        self.assertEqual(
            self.result_ids(verification="approved", q="ترابر خزر"), {self.owner.pk}
        )
        self.assertEqual(self.result_ids(q="+۹۸ ۹۱۲ ۰۰۰ ۱۱۰۴"), {self.owner.pk})
        self.assertEqual(self.result_ids(role__exact="inspector"), {self.inspector.pk})
        self.assertEqual(self.result_ids(q="مریم رضایی"), {self.owner.pk})

    def test_directory_viewer_is_read_only_and_dossier_access_is_separate(self):
        self.client.force_login(self.staff)
        self.assertNotContains(
            self.client.get(reverse("admin:index")), "مدیریت کاربران"
        )
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        self.client.force_login(self.viewer)
        self.assertContains(self.client.get(reverse("admin:index")), "مدیریت کاربران")
        self.assertContains(self.client.get(self.list_url), self.owner.phone)
        self.assertEqual(
            self.client.get(self.list_url, {"national_id": "1234567890"}).status_code,
            400,
        )
        profile = self.client.get(self.change_url(self.owner))
        self.assertContains(profile, self.owner.company)
        self.assertNotContains(profile, "پروندهٔ احراز صاحب بار")
        self.assertNotContains(profile, "تغییر شمارهٔ موبایل")
        self.assertNotContains(profile, "سطوح دسترسی")
        self.assertEqual(
            self.client.post(
                self.change_url(self.owner), {"company": "مقدار دیگر"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(self.account_url(self.owner, "phone")).status_code, 403
        )
        self.assertEqual(
            self.change_account(self.owner, "phone", "09120001107").status_code, 403
        )
        self.assertEqual(
            self.client.get(
                reverse("admin:auth_user_password_change", args=(self.owner.pk,))
            ).status_code,
            403,
        )

    def test_superuser_can_grant_directory_access_from_the_admin_form(self):
        permission = Permission.objects.get(
            content_type__app_label="logistics", codename="view_user"
        )
        response = self.client.post(
            self.change_url(self.staff),
            {
                "username": self.staff.username,
                "is_staff": "on",
                "capabilities": "[]",
                "user_permissions": [permission.pk],
            },
        )
        self.assertRedirects(response, self.list_url)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(self.list_url).status_code, 200)
        self.assertEqual(
            self.client.post(
                self.change_url(self.owner), {"first_name": "نام دیگر"}
            ).status_code,
            403,
        )

    def test_role_specific_dossiers_and_profile_edits_use_history(self):
        for user, link in (
            (
                self.owner,
                reverse(
                    "admin:logistics_owneridentity_change", args=(self.identity.pk,)
                ),
            ),
            (
                self.driver,
                reverse(
                    "admin:logistics_driverprofile_change",
                    args=(self.driver_profile.pk,),
                ),
            ),
            (
                self.inspector,
                reverse(
                    "admin:logistics_inspection_changelist",
                    query={"inspector__id__exact": self.inspector.pk},
                ),
            ),
        ):
            self.assertContains(self.client.get(self.change_url(user)), link)
            self.assertEqual(self.client.get(link).status_code, 200)
        old_phone = self.owner.phone
        response = self.client.post(
            self.change_url(self.owner),
            {
                "username": self.owner.username,
                "first_name": "مینا",
                "last_name": self.owner.last_name,
                "email": "me@example.test",
                "company": "ترابر شمال",
                "capabilities": "[]",
                "phone": "09120001107",
                "role": "operator",
                "is_active": "False",
            },
        )
        self.assertRedirects(response, self.list_url)
        self.owner.refresh_from_db()
        self.identity.refresh_from_db()
        self.assertEqual(self.owner.get_full_name(), "مینا رضایی")
        self.assertEqual(self.owner.email, "me@example.test")
        self.assertEqual(self.owner.company, "ترابر شمال")
        self.assertEqual(self.owner.phone, old_phone)
        self.assertEqual(self.owner.role, User.Role.OWNER)
        self.assertTrue(self.owner.is_active)
        self.assertEqual(self.identity.status, OwnerIdentity.Status.REJECTED)
        audit = AuditLog.objects.get(
            action="user.admin.profile", object_id=str(self.owner.pk)
        )
        self.assertEqual(audit.actor, self.root)
        self.assertIn("email", audit.detail["fields"])
        self.assertNotIn("phone", audit.detail["fields"])
        history = reverse("admin:logistics_user_history", args=(self.owner.pk,))
        self.assertContains(self.client.get(history), self.root.username)

    def test_phone_change_validates_and_expires_old_credentials(self):
        old_phone = self.owner.phone
        new_phone = "09120001107"
        owner_client = Client()
        owner_client.force_login(self.owner)
        self.assertEqual(owner_client.get("/api/auth/me/").status_code, 200)
        for records in (PhoneLoginCode, AdminPhoneLoginCode):
            for phone in (old_phone, new_phone):
                records.objects.create(
                    phone=phone,
                    code_hash="test",
                    expires_at=timezone.now() + timedelta(minutes=2),
                )
        self.assertEqual(
            self.change_account(self.owner, "phone", self.driver.phone).status_code, 200
        )
        self.assertEqual(
            self.change_account(self.owner, "phone", new_phone, confirm="").status_code,
            200,
        )
        self.assertEqual(
            self.change_account(self.owner, "phone", new_phone, reason="").status_code,
            200,
        )
        self.assertEqual(
            self.change_account(
                self.owner, "phone", "letters " + new_phone
            ).status_code,
            200,
        )
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.phone, old_phone)
        response = self.change_account(self.owner, "phone", "۰۹۱۲۰۰۰۱۱۰۷")
        self.assertRedirects(response, self.change_url(self.owner))
        self.assertEqual(
            self.change_account(self.owner, "phone", old_phone).status_code, 200
        )
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.phone, new_phone)
        self.assertEqual(self.owner.session_revision, 1)
        for records in (PhoneLoginCode, AdminPhoneLoginCode):
            self.assertFalse(
                records.objects.filter(
                    phone__in=(old_phone, new_phone), expires_at__gt=timezone.now()
                ).exists()
            )
        self.assertNotEqual(owner_client.get("/api/auth/me/").status_code, 200)
        history = LogEntry.objects.get(user=self.root, object_id=str(self.owner.pk))
        self.assertIn("اصلاح طبق درخواست کاربر", history.get_change_message())
        self.assertIn("تغییر شمارهٔ موبایل", history.get_change_message())

    def test_role_change_preserves_history_and_requires_open_shipments_resolved(self):
        shipment = Shipment.objects.create(
            owner=self.owner,
            title="بار آزمایشی",
            weight=1,
            price=1000,
            pickup_date=timezone.localdate(),
        )
        self.assertEqual(
            self.change_account(self.owner, "role", "inspector").status_code, 200
        )
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.role, User.Role.OWNER)
        shipment.status = Shipment.Status.COMPLETED
        shipment.save(update_fields=["status"])
        self.assertRedirects(
            self.change_account(self.owner, "role", "inspector"),
            self.change_url(self.owner),
        )
        self.owner.refresh_from_db()
        self.assertTrue(InspectorAccount.objects.filter(user=self.owner).exists())
        self.assertEqual(self.owner.capabilities, [])
        self.assertEqual(shipment.owner_id, self.owner.pk)
        self.assertTrue(OwnerIdentity.objects.filter(user=self.owner).exists())
        self.assertRedirects(
            self.change_account(self.owner, "role", "driver"),
            self.change_url(self.owner),
        )
        self.assertTrue(DriverProfile.objects.filter(user=self.owner).exists())
        inspector_ids = {
            row["id"] for row in self.client.get("/api/inspectors/").json()
        }
        self.assertNotIn(self.owner.pk, inspector_ids)
        self.assertContains(
            self.client.get(self.change_url(self.owner)), "پرونده و مدارک راننده"
        )

    def test_deactivation_releases_open_inspections_and_cannot_disable_superuser(self):
        shipment = Shipment.objects.create(
            owner=self.owner,
            inspector=self.inspector,
            title="بار آزمایشی",
            weight=1,
            price=1000,
            pickup_date=timezone.localdate(),
        )
        self.assertEqual(
            self.change_account(self.root, "is_active", "False").status_code, 403
        )
        self.assertEqual(
            self.change_account(self.root, "role", "driver").status_code, 403
        )
        self.assertRedirects(
            self.change_account(self.inspector, "is_active", "False"),
            self.change_url(self.inspector),
        )
        shipment.refresh_from_db()
        self.inspector.refresh_from_db()
        self.assertIsNone(shipment.inspector)
        self.assertFalse(self.inspector.is_active)
        self.assertRedirects(
            self.change_account(self.inspector, "is_active", "True"),
            self.change_url(self.inspector),
        )
        self.inspector.refresh_from_db()
        self.assertTrue(self.inspector.is_active)

    def test_sensitive_operations_require_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.root)
        response = client.post(
            self.account_url(self.owner, "phone"),
            {
                "value": "09120001107",
                "reason": "اصلاح شماره",
                "confirm": "on",
                "revision": 0,
            },
        )
        self.assertEqual(response.status_code, 403)
