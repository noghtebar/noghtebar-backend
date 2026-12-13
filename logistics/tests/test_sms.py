import json
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from logistics.models import User
from logistics.sms import send_pattern_sms


@override_settings(SMS_PROVIDER="melipayamak", SMS_USERNAME="", SMS_PASSWORD="")
class PatternSmsTests(SimpleTestCase):
    def test_skips_when_panel_is_not_configured(self):
        self.assertEqual(send_pattern_sms("09120000000", "1234")["skipped"], True)

    @override_settings(SMS_USERNAME="panel-user", SMS_PASSWORD="panel-secret", SMS_BODY_ID="577506")
    def test_posts_the_metatest_pattern(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'<string xmlns="http://tempuri.org/">1234567890123456</string>'

        with patch("logistics.sms.urllib.request.urlopen", return_value=Response()) as opened:
            result = send_pattern_sms("09120000000", "4321")
        self.assertTrue(result["sent"])
        request = opened.call_args.args[0]
        self.assertEqual(request.type, "https")
        body = request.data.decode()
        self.assertIn("bodyId=577506", body)
        self.assertIn("text=4321", body)
        self.assertIn("to=09120000000", body)
        self.assertNotIn("panel-secret", result["provider_id"])


@override_settings(
    DEMO_ENABLED=False,
    MULTI_APP=False,
    SMS_PROVIDER="smsir",
    SMS_IR_API_KEY="test-api-key",
    SMS_IR_TEMPLATE_ID="12345",
    SMS_IR_CODE_PARAMETER="OTP",
)
class SmsIrLoginTests(APITestCase):
    phone = "09120000000"

    @classmethod
    def setUpTestData(cls):
        User.objects.create_user(username="test-driver", phone=cls.phone, role=User.Role.DRIVER)

    @override_settings(SMS_WEB_OTP_TEMPLATES={"driver.noghtebar.ir": 24680}, ALLOWED_HOSTS=["driver.noghtebar.ir"])
    @patch("logistics.sms.urllib.request.urlopen")
    def test_https_panel_uses_its_domain_bound_template(self, opened):
        opened.return_value.__enter__.return_value.read.return_value = b'{"status":1,"data":{"messageId":123}}'
        response = self.client.post(
            "/api/auth/otp/request/",
            {"phone": self.phone},
            format="json",
            secure=True,
            HTTP_HOST="driver.noghtebar.ir",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(json.loads(opened.call_args.args[0].data)["templateId"], 24680)

    @patch("logistics.driver_flow.secrets.randbelow", return_value=42)
    @patch("logistics.sms.urllib.request.urlopen")
    def test_login_sends_the_code_through_sms_ir(self, opened, random_code):
        opened.return_value.__enter__.return_value.read.return_value = (
            b'{"status":1,"data":{"messageId":123456789}}'
        )
        response = self.client.post("/api/auth/otp/request/", {"phone": self.phone}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn("demo_code", response.data)

        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.sms.ir/v1/send/verify")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("X-api-key"), "test-api-key")
        self.assertEqual(
            json.loads(request.data),
            {
                "mobile": self.phone,
                "templateId": 12345,
                "parameters": [{"name": "OTP", "value": "0042"}],
            },
        )

        response = self.client.post(
            "/api/auth/otp/verify/",
            {"phone": self.phone, "code": "0042", "role": "driver"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

    @patch("logistics.sms.urllib.request.urlopen")
    def test_login_reports_a_rejected_send(self, opened):
        opened.return_value.__enter__.return_value.read.return_value = (
            b'{"status":115,"data":null}'
        )
        response = self.client.post("/api/auth/otp/request/", {"phone": self.phone}, format="json")
        self.assertEqual(response.status_code, 400, response.data)

    @patch("logistics.sms.urllib.request.urlopen")
    def test_sms_ir_requires_a_valid_template_id(self, opened):
        with self.settings(SMS_IR_TEMPLATE_ID=""):
            result = send_pattern_sms(self.phone, "0042")
        self.assertEqual(result, {"sent": False, "error": "not_configured"})
        opened.assert_not_called()

    @patch("logistics.sms.urllib.request.urlopen")
    def test_sms_ir_requires_a_message_id(self, opened):
        opened.return_value.__enter__.return_value.read.return_value = b'{"status":1,"data":null}'
        result = send_pattern_sms(self.phone, "0042")
        self.assertEqual(result, {"sent": False, "error": "invalid_response"})
