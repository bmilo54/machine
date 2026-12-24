from apps.virtuals.alerts import unread_count


def alert_badge(request):
    return {"alert_unread": unread_count(getattr(request, "user", None))}
