from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("logistics", "0026_merge_shipment_defaults_and_dossier")]

    operations = [
        migrations.AddField(
            model_name="inspection",
            name="item_reviews",
            field=models.JSONField(
                blank=True, db_default=models.Func(function="JSON_OBJECT", output_field=models.JSONField()),
                default=dict, verbose_name="تصمیم‌های موردی بازرسی",
            ),
        ),
    ]
