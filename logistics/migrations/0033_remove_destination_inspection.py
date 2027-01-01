from django.db import migrations, models
from django.db.models import Exists, OuterRef, Q, Subquery


def remove_destination_inspection(apps, schema_editor):
    alias = schema_editor.connection.alias
    Shipment = apps.get_model("logistics", "Shipment")
    Inspection = apps.get_model("logistics", "Inspection")
    ShipmentEvent = apps.get_model("logistics", "ShipmentEvent")
    Article = apps.get_model("logistics", "Article")

    # Preserve historical reports and operator holds. Resume only holds created by destination inspections.
    stopped_at_destination = Inspection.objects.using(alias).filter(
        shipment_id=OuterRef("pk"), stage="delivery", decision="stopped",
    )
    last_hold_note = (
        ShipmentEvent.objects.using(alias).filter(shipment_id=OuterRef("pk"), status="on_hold")
        .order_by("-pk").values("note")[:1]
    )
    inspection_holds = (
        Shipment.objects.using(alias).filter(Exists(stopped_at_destination), status="on_hold")
        .annotate(last_hold_note=Subquery(last_hold_note))
        .filter(
            Q(last_hold_note__startswith="توقف به‌خاطر مغایرت:")
            | Q(last_hold_note="بازرسی نیاز به اصلاح دارد")
        )
    )
    for status in ("near_destination", "delivered"):
        inspection_holds.filter(hold_resume=status).update(status=status, hold_resume="")

    updates = {
        "freight-request-checklist": (
            (
                "پس از رسیدن و بازرسی موفق مقصد، صاحب بار تحویل نهایی را تأیید می‌کند.",
                "پس از ثبت تحویل توسط راننده، صاحب بار تحویل نهایی را تأیید می‌کند.",
            ),
        ),
        "inspection-delivery": (
            ("## بازرسی مقصد", "## ثبت تحویل"),
            (
                "پس از اعلام رسیدن توسط راننده، متصدی گزارش تحویل را ثبت می‌کند. تحویل نهایی به آخرین بازرسی موفق مقصد نیاز دارد.",
                "پس از رسیدن به مقصد، راننده تحویل را ثبت می‌کند و صاحب بار آن را تأیید می‌کند.",
            ),
        ),
        "inspector-on-site": (
            (
                "راننده رسیدن را اعلام می‌کند و متصدی تحویل را جداگانه بررسی می‌کند. تأیید نهایی صاحب بار بعد از بازرسی موفق مقصد انجام می‌شود.",
                "راننده پس از رسیدن، تحویل را ثبت می‌کند و صاحب بار دریافت محموله را تأیید می‌کند.",
            ),
        ),
    }
    for article in Article.objects.using(alias).filter(slug__in=updates):
        body = article.body
        for old, new in updates[article.slug]:
            body = body.replace(old, new)
        fields = {}
        if body != article.body:
            fields["body"] = body
        if article.slug == "inspector-on-site" and article.title == "متصدی در مبدأ و مقصد چه چیزی را ثبت می‌کند؟":
            fields["title"] = "بازرسی بارگیری و ثبت تحویل چگونه انجام می‌شود؟"
        if fields:
            Article.objects.using(alias).filter(pk=article.pk).update(**fields)


class Migration(migrations.Migration):
    dependencies = [("logistics", "0032_shipment_optional_freight")]

    operations = [
        migrations.AlterField(
            model_name="inspection",
            name="stage",
            field=models.CharField(choices=[("loading", "بارگیری")], max_length=12, verbose_name="مرحله"),
        ),
        migrations.RunPython(remove_destination_inspection, migrations.RunPython.noop),
    ]
