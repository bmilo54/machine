"""Leadership-scoped sign-in history and activity."""
from datetime import timedelta

from django.utils import timezone
from django.views.generic import ListView
from django.views.generic.base import TemplateView

from apps.profiles.org import cloud_id_from_user_param, leadership_activity, leadership_desktops, leadership_worker_users
from apps.virtuals.models import ActivityLog
from core.mixins import LeadershipRequiredMixin
from view_api.views import (
    AlibabaApiError,
    SIGNIN_EVENT_LABELS,
    describe_signin_events,
    parse_alibaba_time,
)


class LeadershipSignInHistoryView(LeadershipRequiredMixin, TemplateView):
    leadership_permission = ("users", "view")
    template_name = "view_dashboards/_group_dashboard/leadership/signin_history.html"

    def get_context_data(self, **kwargs):
        context = super(LeadershipSignInHistoryView, self).get_context_data(**kwargs)
        context["page_title"] = "Sign-in"
        context["main_nav"] = "signin"
        days = self.request.GET.get("days", "7")
        if days not in ("7", "30"):
            days = "7"
        workers = list(
            leadership_worker_users(self.leadership)
            .exclude(profile__eds_end_user_id__isnull=True)
            .exclude(profile__eds_end_user_id="")
            .select_related("profile")
            .order_by("username")
        )
        selected_user_pk, selected_user = cloud_id_from_user_param(
            self.request.GET.get("user"),
            [account.profile for account in workers],
        )
        known_ids = {account.profile.eds_end_user_id for account in workers}
        context["days"] = days
        context["selected_user"] = selected_user
        context["selected_user_pk"] = selected_user_pk
        context["wuying_users"] = workers
        context["signin_error"] = ""
        context["signin_events"] = []

        end = timezone.now()
        start = end - timedelta(days=int(days))
        try:
            raw_events = describe_signin_events(start, end, selected_user)
        except AlibabaApiError as exc:
            context["signin_error"] = str(exc)
            return context

        names = {account.profile.eds_end_user_id: account.username for account in workers}
        desktop_ids = set(
            leadership_desktops(self.request.user)
            .exclude(vm_id__isnull=True)
            .exclude(vm_id="")
            .values_list("vm_id", flat=True)
        )
        rows = []
        for event in raw_events:
            event_type = event.get("EventType") or ""
            if event_type not in SIGNIN_EVENT_LABELS:
                continue
            end_user_id = event.get("EndUserId") or ""
            if end_user_id not in known_ids:
                continue
            if selected_user and end_user_id != selected_user:
                continue
            desktop_id = event.get("DesktopId") or ""
            if desktop_id and desktop_id not in desktop_ids:
                continue
            rows.append({
                "when": parse_alibaba_time(event.get("EventTime")),
                "label": SIGNIN_EVENT_LABELS[event_type],
                "end_user_id": end_user_id,
                "username": names.get(end_user_id, ""),
                "desktop_name": event.get("DesktopName") or "",
                "desktop_id": desktop_id,
                "client_ip": event.get("ClientIp") or "",
            })
        rows.sort(key=lambda row: row["when"] or start, reverse=True)
        context["signin_events"] = rows
        return context


class LeadershipActivityListView(LeadershipRequiredMixin, ListView):
    leadership_permission = ("desktops", "view")
    model = ActivityLog
    template_name = "view_dashboards/_group_dashboard/leadership/activity_list.html"
    context_object_name = "activity_logs"
    paginate_by = 30

    def get_queryset(self):
        return (
            leadership_activity(self.leadership)
            .select_related("actor", "virtual_machine")
            .order_by("-created")
        )

    def get_context_data(self, **kwargs):
        context = super(LeadershipActivityListView, self).get_context_data(**kwargs)
        context["page_title"] = "Activity"
        context["main_nav"] = "activity"
        owned = set(leadership_desktops(self.request.user).values_list("pk", flat=True))
        for log in context["activity_logs"]:
            log.owned_desktop = bool(log.virtual_machine_id and log.virtual_machine_id in owned)
        return context
