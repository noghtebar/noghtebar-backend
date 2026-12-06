from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("logistics", "0019_merge_driver_identity_and_realtime")]

    operations = [
        migrations.AddField(
            model_name="shipment",
            name="driver_chat_started_after_id",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
    ]
