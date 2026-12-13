import re


DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
MOBILE_PATTERN = r"^09[0-9]{9}$"


def ascii_digits(value):
    return str(value or "").strip().translate(DIGITS)


def ten_digits(value):
    return re.fullmatch(r"[0-9]{10}", ascii_digits(value)) is not None


def national_id_ok(value):
    value = ascii_digits(value)
    if not ten_digits(value) or len(set(value)) == 1:
        return False
    remainder = sum(int(digit) * (10 - index) for index, digit in enumerate(value[:9])) % 11
    return int(value[-1]) == (remainder if remainder < 2 else 11 - remainder)


def normalize_phone(value):
    value = ascii_digits(value)
    if re.search(r"[^0-9+().\s-]", value):
        return ""
    digits = re.sub(r"[^0-9]", "", value)
    if digits.startswith("989") and len(digits) == 12:
        return "0" + digits[2:]
    if digits.startswith("9") and len(digits) == 10:
        return "0" + digits
    return digits


def mobile_ok(value):
    return re.fullmatch(MOBILE_PATTERN, value) is not None
