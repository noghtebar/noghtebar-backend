from django import forms

from .input_validation import PERSONAL_NAME_ERROR, personal_name_ok


class FullNameField(forms.CharField):
    def __init__(self, *, required=True):
        super().__init__(
            label="نام و نام خانوادگی",
            required=required,
            max_length=301,
            widget=forms.TextInput(attrs={"autocomplete": "name"}),
        )


def name_parts(value, user=None, *, required=True):
    original = (getattr(user, "first_name", ""), getattr(user, "last_name", ""))
    first, last = (" ".join(part.split()) for part in original)
    name = " ".join(value.split())
    if name == " ".join(part for part in (first, last) if part) and (not required or first and last):
        return dict(zip(("first_name", "last_name"), original))
    if first and name.startswith(first + " "):
        first, last = first, name[len(first) + 1:]
    elif last and name.endswith(" " + last):
        first, last = name[:-(len(last) + 1)], last
    else:
        first, _, last = name.partition(" ")
    if required and not (first and last):
        raise forms.ValidationError("نام و نام خانوادگی را کامل وارد کنید.")
    if max(len(first), len(last)) > 150:
        raise forms.ValidationError("نام و نام خانوادگی هر کدام باید حداکثر ۱۵۰ نویسه باشند.")
    if any(part and part != previous and not personal_name_ok(part) for part, previous in zip((first, last), original)):
        raise forms.ValidationError(PERSONAL_NAME_ERROR)
    return {"first_name": first, "last_name": last}


def combine_posted_name(data, prefix="", user=None):
    first, last, full = (prefix + field for field in ("first_name", "last_name", "full_name"))
    if data is not None and full not in data and (user is not None or first in data or last in data):
        data = data.copy()
        data[full] = " ".join(filter(None, (
            data.get(first, getattr(user, "first_name", "")),
            data.get(last, getattr(user, "last_name", "")),
        )))
    return data
