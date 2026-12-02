from unittest.mock import patch
from django.test import TestCase, override_settings
from logistics.sms import send_pattern_sms


class PatternSmsTests(TestCase):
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
        body = request.data.decode()
        self.assertIn("bodyId=577506", body)
        self.assertIn("text=4321", body)
        self.assertIn("to=09120000000", body)
        self.assertNotIn("panel-secret", result["provider_id"])
