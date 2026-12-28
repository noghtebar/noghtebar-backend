import re
from unicodedata import category


DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
MOBILE_PATTERN = r"^09\d{9}$"
SMART_CARD_PATTERN = r"^$|^\d{7}$"
SMS_CODE_LENGTH = 4
AUTHENTICATOR_CODE_LENGTH = 6
AUTHENTICATOR_INPUT_PATTERN = f"[0-9۰-۹٠-٩]{{{AUTHENTICATOR_CODE_LENGTH}}}"
MOBILE_ERROR = "شماره موبایل معتبر وارد کنید."
NATIONAL_ID_ERROR = "کد ملی معتبر وارد کنید."
POSTAL_CODE_ERROR = "کد پستی معتبر وارد کنید."
LICENSE_NUMBER_ERROR = "شماره گواهینامه باید ۱۰ رقم باشد."
PERSONAL_NAME_ERROR = "نام باید فقط شامل حروف و جداکننده‌های نام باشد."


def personal_name_ok(value):
    categories = [category(char) for char in value]
    return any(kind.startswith("L") for kind in categories) and all(
        kind[0] in "LM" or char in " \u200c\u200d'’-"
        for char, kind in zip(value, categories)
    )


def normalize_digits(value):
    return value.translate(DIGITS).strip() if isinstance(value, str) else ""


def digits_ok(value, length):
    return len(value) == length and value.isascii() and value.isdecimal()


def mobile_ok(value):
    return value.isascii() and re.fullmatch(MOBILE_PATTERN, value) is not None


def normalize_phone(value):
    phone = normalize_digits(value)
    if any(char not in "+-().0123456789" and not char.isspace() for char in phone):
        return ""
    digits = "".join(char for char in phone if char.isdecimal())
    if digits.startswith("989") and len(digits) == 12:
        return "0" + digits[2:]
    if digits.startswith("9") and len(digits) == 10:
        return "0" + digits
    return digits


def national_id_ok(value):
    digits = normalize_digits(value)
    if not digits_ok(digits, 10) or len(set(digits)) == 1:
        return False
    rest = sum(int(digit) * (10 - index) for index, digit in enumerate(digits[:9])) % 11
    return int(digits[9]) == (rest if rest < 2 else 11 - rest)


def postal_code_ok(value):
    digits = normalize_digits(value)
    return (
        digits_ok(digits, 10)
        and not {"0", "2"}.intersection(digits[:5])
        and digits[4] != "5"
        and len(set(digits[:4])) > 1
    )
