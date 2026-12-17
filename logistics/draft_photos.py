from datetime import timedelta

from django.core.files.base import ContentFile
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from .models import DraftPhoto

PHOTO_LIMIT = 10
PHOTO_LIFETIME = timedelta(days=1)


def draft_photo_deadline():
    return timezone.now() - PHOTO_LIFETIME


def draft_photo_records(owner, purpose):
    return DraftPhoto.objects.select_for_update().filter(
        owner=owner, purpose=purpose, created_at__gte=draft_photo_deadline()
    )


def consume_photos(owner, purpose, values, attach):
    if not values:
        return
    tokens = serializers.ListField(
        child=serializers.UUIDField(), max_length=PHOTO_LIMIT
    ).run_validation(values)
    if len(set(tokens)) != len(tokens):
        raise ValidationError("هر تصویر را فقط یک بار انتخاب کنید.")
    records = draft_photo_records(owner, purpose).filter(pk__in=tokens)
    if len(list(records.values_list("pk", flat=True))) != len(tokens):
        raise ValidationError("مهلت یکی از تصاویر پایان یافته است. آن تصویر را دوباره انتخاب کنید.")
    for token in tokens:
        record = records.get(pk=token)
        attach(ContentFile(bytes(record.content), name=record.name))
    records.delete()
