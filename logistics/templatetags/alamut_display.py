from django import template

from logistics.admin_localization import (
    admin_time, detail_table, field_formatter, quantity_label, shipment_status_label,
    tractor_label, trailer_label, vehicle_capacity_label,
)
from logistics.inspector_flow import inspection_review_rows
from logistics.uploads import IMAGE_UPLOAD_ACCEPT, image_content_type

register = template.Library()
register.filter("jalali_time", admin_time)
register.filter("tractor_label", tractor_label)
register.filter("trailer_label", trailer_label)
register.filter("quantity_label", quantity_label)
register.filter("shipment_status_label", shipment_status_label)
register.filter("vehicle_capacity", vehicle_capacity_label)
register.filter("image_content_type", image_content_type)


@register.simple_tag
def image_upload_accept():
    return IMAGE_UPLOAD_ACCEPT


@register.filter
def localized_readonly(field):
    instance = field.form.instance
    name = field.field["field"]
    if instance._meta.model_name == "inspection" and name in {"checklist", "item_reviews"}:
        rows = inspection_review_rows(instance)
        if name == "checklist":
            return detail_table(
                (row["label"], "تأیید شد" if row["value"] else "تأیید نشد")
                for row in rows if row["key"].startswith("check_")
            ) if instance.checklist else "—"
        decisions = {"approved": "تأیید شد", "rejected": "رد شد"}
        return detail_table(
            (row["label"], decisions.get(row["decision"], "بررسی نشده"))
            for row in rows if row["decision"]
        ) if instance.item_reviews else "—"
    formatter = field_formatter(type(instance), name)
    if formatter:
        return formatter(getattr(instance, name))
    return field.contents()


@register.filter
def inspection_value(row, report):
    formatter = field_formatter(type(report), row["key"].removeprefix("field_"))
    return formatter(row["value"]) if formatter else row["value"]
