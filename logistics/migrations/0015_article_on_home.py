from django.db import migrations, models

HOME_SLUGS = [
    "inspection-delivery",
    "location-privacy",
    "driver-document-guide",
    "freight-request-checklist",
]


def mark_home(apps, schema_editor):
    Article = apps.get_model("logistics", "Article")
    Article.objects.filter(slug__in=HOME_SLUGS).update(on_home=True)


class Migration(migrations.Migration):
    dependencies = [
        ("logistics", "0014_unified_panels_inspector"),
    ]

    operations = [
        migrations.AddField(
            model_name="article",
            name="on_home",
            field=models.BooleanField(default=False, verbose_name="نمایش در صفحه اول"),
        ),
        migrations.RunPython(mark_home, migrations.RunPython.noop),
    ]
