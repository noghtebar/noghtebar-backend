from django import template
from django.utils.html import format_html

register = template.Library()
PERSIAN_DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")


@register.filter
def persian_amount(value):
    return f"{value:,.0f}".translate(PERSIAN_DIGITS) if value is not None else "—"


@register.filter
def admin_time(value):
    if not value:
        return "—"
    return format_html('<time data-jalali datetime="{}">{}</time>', value.isoformat(), value.strftime("%Y/%m/%d %H:%M").translate(PERSIAN_DIGITS))
