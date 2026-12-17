from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("logistics", "0027_inspection_item_reviews")]

    operations = [
        migrations.AddField(
            model_name="shipment",
            name="recipient_is_self",
            field=models.BooleanField(blank=True, null=True, verbose_name="گیرنده صاحب بار است"),
        ),
    ]
