from django import template
from django.utils.timezone import localtime

register = template.Library()


@register.filter
def dash_datetime(value):
    if not value:
        return ""
    text = localtime(value).strftime("%d/%m/%y %I:%M %p")
    return text[:-2] + text[-2:].lower()


@register.filter
def dash_duration(value):
    """A timedelta as 2h 05m, 12m or 40s."""
    seconds = int(value.total_seconds()) if value else 0
    if seconds < 60:
        return "{}s".format(seconds)
    hours, minutes = divmod(seconds // 60, 60)
    return "{}h {:02d}m".format(hours, minutes) if hours else "{}m".format(minutes)
