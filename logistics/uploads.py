import re
from io import BytesIO
from pathlib import PurePath
from struct import error as StructError
from xml.etree.ElementTree import tostring

import resvg_py
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from django.core.files.uploadedfile import InMemoryUploadedFile
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener
from rest_framework.exceptions import ValidationError

MIB = 1024 * 1024
IMAGE_UPLOAD_MAX_BYTES = 20 * MIB
IMAGE_UPLOAD_ACCEPT = "image/*,.heic,.heif,.avif,.tif,.tiff,.svg,.ico,.jp2,.psd,.tga,.qoi,.pcx,.pnm,.ppm,.pgm,.pbm"
MAX_IMAGE_PIXELS = 64_000_000

BROWSER_IMAGE_FORMATS = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "GIF": (".gif", "image/gif"),
    "WEBP": (".webp", "image/webp"),
    "AVIF": (".avif", "image/avif"),
}
BROWSER_IMAGE_TYPES = {suffix: mime for suffix, mime in BROWSER_IMAGE_FORMATS.values()}
BROWSER_IMAGE_TYPES.update({".jpeg": "image/jpeg", ".apng": "image/png", ".avifs": "image/avif"})
register_heif_opener(thumbnails=False)
Image.init()

RASTER_FORMATS = tuple(name for name in (
    *BROWSER_IMAGE_FORMATS, "HEIF", "BMP", "DIB", "TIFF", "ICO", "ICNS",
    "JPEG2000", "PSD", "TGA", "PCX", "PPM", "QOI", "DDS", "SGI", "SUN",
    "XBM", "XPM", "CUR", "DCX", "FLI", "IM", "MSP", "PIXAR", "BLP", "FTEX",
) if name in Image.OPEN)
SVG_TAG = "{http://www.w3.org/2000/svg}svg"
PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

def image_content_type(name):
    return BROWSER_IMAGE_TYPES.get(PurePath(name).suffix.lower())


def _image_name(name, suffix):
    return PurePath(name).stem[: 180 - len(suffix)] + suffix


def _converted_image(file, stream, suffix, mime_type):
    size = stream.getbuffer().nbytes
    stream.seek(0)
    return InMemoryUploadedFile(
        stream, None, _image_name(file.name, suffix), mime_type, size, None,
    )


def _svg_upload(file):
    root = fromstring(file.read(), forbid_dtd=True)
    if root.tag == "svg":
        root.set("xmlns", "http://www.w3.org/2000/svg")
    elif root.tag != SVG_TAG:
        raise ValueError("Not SVG")
    # Render only local fragments. Do not hand linked files to the renderer.
    for element in root.iter():
        for key, value in element.attrib.items():
            if key.rsplit("}", 1)[-1] in ("href", "src") and not value.strip().startswith("#"):
                raise ValidationError("تصویر SVG باید مستقل باشد و به فایل دیگری پیوند نداشته باشد.")
        if element.tag.rsplit("}", 1)[-1] == "style" and re.search(r"@import", element.text or "", re.I):
            raise ValidationError("تصویر SVG باید مستقل باشد و به فایل دیگری پیوند نداشته باشد.")
    stream = BytesIO(resvg_py.svg_to_bytes(
        svg_string=tostring(root, encoding="unicode"), width=2200, height=2200,
        max_depth=128,
    ))
    return _converted_image(file, stream, ".png", "image/png")


def validate_image_upload(file):
    if not file or not file.size:
        raise ValidationError("یک فایل تصویر انتخاب کنید.")
    if file.size > IMAGE_UPLOAD_MAX_BYTES:
        raise ValidationError("حجم هر تصویر حداکثر ۲۰ مگابایت است.")

    suffix = PurePath(file.name).suffix.lower()
    try:
        if suffix == ".svg" or getattr(file, "content_type", None) == "image/svg+xml":
            return _svg_upload(file)
        # Keep the caller's upload open when Pillow closes its image object.
        with Image.open(BytesIO(file.read()), formats=RASTER_FORMATS) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValidationError("ابعاد تصویر بیش از حد مجاز است.")
            if image.format in BROWSER_IMAGE_FORMATS:
                canonical_suffix, mime_type = BROWSER_IMAGE_FORMATS[image.format]
                image.verify()
                if image_content_type(file.name) != mime_type:
                    file.name = _image_name(file.name, canonical_suffix)
                return file

            # Other raster formats are stored in a format browsers can preview.
            ImageOps.exif_transpose(image, in_place=True)
            image.thumbnail((4096, 4096))
            mode = "RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB"
            stream = BytesIO()
            with image.convert(mode) as converted:
                converted.save(stream, format="WEBP", quality=92)
                if stream.tell() > IMAGE_UPLOAD_MAX_BYTES:
                    stream.seek(0)
                    stream.truncate()
                    converted.thumbnail((2000, 2000))
                    converted.save(stream, format="WEBP", quality=92)
            return _converted_image(file, stream, ".webp", "image/webp")
    except Image.DecompressionBombError as error:
        raise ValidationError("ابعاد تصویر بیش از حد مجاز است.") from error
    except (OSError, ValueError, SyntaxError, EOFError, StructError, RecursionError, DefusedXmlException) as error:
        raise ValidationError("فایل تصویر نامعتبر است یا فرمت آن پشتیبانی نمی‌شود.") from error
    finally:
        file.seek(0)


def validate_document_upload(file, *, pdf_max_mb=10, require_pdf_eof=True):
    if not file or PurePath(file.name).suffix.lower() != ".pdf":
        return validate_image_upload(file)
    if file.size > pdf_max_mb * MIB:
        limit = str(pdf_max_mb).translate(PERSIAN_DIGITS)
        raise ValidationError(f"حجم فایل PDF حداکثر {limit} مگابایت است.")

    if require_pdf_eof:
        data = file.read()
        valid = data.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]
    else:
        valid = file.read(5) == b"%PDF-"
    file.seek(0)
    if not valid:
        raise ValidationError("ساختار PDF معتبر نیست.")
    return file
