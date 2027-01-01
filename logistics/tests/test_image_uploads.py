from io import BytesIO
from tempfile import TemporaryDirectory

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from PIL import Image
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from logistics.models import User
from logistics.uploads import IMAGE_UPLOAD_MAX_BYTES, validate_image_upload


def image_bytes(format_name, size=(20, 12)):
    buffer = BytesIO()
    with Image.new("RGB", size, "red") as image:
        image.save(buffer, format_name)
    return buffer.getvalue()


class ImageFormatTests(SimpleTestCase):
    def test_browser_formats_are_kept_and_other_photos_have_a_preview(self):
        for suffix, format_name, stored_format in (
            ("png", "PNG", "PNG"),
            ("gif", "GIF", "GIF"),
            ("webp", "WEBP", "WEBP"),
            ("avif", "AVIF", "AVIF"),
            ("heic", "HEIF", "WEBP"),
            ("tiff", "TIFF", "WEBP"),
            ("bmp", "BMP", "WEBP"),
        ):
            with self.subTest(format_name=format_name):
                file = SimpleUploadedFile(f"photo.{suffix}", image_bytes(format_name))
                stored = validate_image_upload(file)
                with Image.open(stored) as image:
                    self.assertEqual((image.format, image.size), (stored_format, (20, 12)))

    def test_svg_is_rasterized_and_linked_images_are_rejected(self):
        def svg(content):
            return SimpleUploadedFile(
                "image.svg",
                (f'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="10">{content}</svg>').encode(),
            )

        stored = validate_image_upload(svg('<rect width="20" height="10" fill="red"/>'))
        self.assertEqual(stored.name, "image.png")
        with Image.open(stored) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.getpixel((1, 1)), (255, 0, 0, 255))
        with self.assertRaises(ValidationError):
            validate_image_upload(svg('<image href="external-photo.png" width="20" height="10"/>'))


class ImageUploadLimitTests(TestCase):
    def test_profile_accepts_twenty_megabytes_but_rejects_larger_files(self):
        user = User.objects.create_user(username="photo-owner", role="owner", phone="09120000420")
        client = APIClient()
        client.force_authenticate(user)
        path = "/api/auth/avatar/"
        image = image_bytes("PNG")
        image = image.ljust(IMAGE_UPLOAD_MAX_BYTES, b"\x00")
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            accepted = client.post(path, {"file": SimpleUploadedFile("profile.png", image)}, format="multipart")
            self.assertEqual(accepted.status_code, 200, accepted.data)
            preview = client.get(path)
            self.assertEqual(preview["Content-Type"], "image/png")
            preview.close()
            too_large = client.post(
                path, {"file": SimpleUploadedFile("profile.png", image + b"\x00")}, format="multipart",
            )
            self.assertEqual(too_large.status_code, 400, too_large.data)
            self.assertIn("۲۰ مگابایت", str(too_large.data))
