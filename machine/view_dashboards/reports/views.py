"""Recordings, work reports, sign-in history, and activity log views."""
import re
from django.utils.timezone import localtime
from datetime import timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.contrib import messages
from django.utils import timezone
from django.views.generic import ListView, View
from django.views.generic.base import TemplateView

from apps.profiles.models import Profile
from apps.profiles.org import cloud_id_from_user_param
from apps.virtuals.models import ActivityLog, VirtualMachine
from apps.virtuals.screen_summary import (
    display_date,
    parse_date_range,
    job_key,
    pending_count,
    reading_status,
    recording_rows,
    start_reading,
    work_notes,
)
from core.mixins import DashboardMixin, GroupRequiredMixin
from view_api.views import (
    AlibabaApiError,
    SIGNIN_EVENT_LABELS,
    describe_recordings,
    describe_signin_events,
    parse_alibaba_time,
    recording_signed_url,
)
from view_dashboards.helpers import log_desktop

class SignInHistoryView(GroupRequiredMixin, DashboardMixin, TemplateView):
    group_required = ['superadmin']
    template_name = "view_dashboards/_group_dashboard/superadmin/signin_history.html"

    def get_context_data(self, **kwargs):
        context = super(SignInHistoryView, self).get_context_data(**kwargs)
        context["page_title"] = "Sign-in"
        context["main_nav"] = "signin"
        days = self.request.GET.get("days", "7")
        if days not in ("7", "30"):
            days = "7"
        profiles = list(
            Profile.objects.exclude(eds_end_user_id__isnull=True)
            .exclude(eds_end_user_id="")
            .select_related("user")
            .order_by("user__username")
        )
        selected_user_pk, selected_user = cloud_id_from_user_param(self.request.GET.get("user"), profiles)
        known_ids = {profile.eds_end_user_id for profile in profiles}
        context["days"] = days
        context["selected_user"] = selected_user
        context["selected_user_pk"] = selected_user_pk
        context["wuying_users"] = profiles
        context["signin_error"] = ""
        context["signin_events"] = []

        end = timezone.now()
        start = end - timedelta(days=int(days))
        try:
            raw_events = describe_signin_events(start, end, selected_user)
        except AlibabaApiError as exc:
            context["signin_error"] = str(exc)
            return context

        names = {profile.eds_end_user_id: profile.user.username for profile in profiles}
        rows = []
        for event in raw_events:
            event_type = event.get("EventType") or ""
            if event_type not in SIGNIN_EVENT_LABELS:
                continue
            rows.append({
                "when": parse_alibaba_time(event.get("EventTime")),
                "label": SIGNIN_EVENT_LABELS[event_type],
                "end_user_id": event.get("EndUserId") or "",
                "username": names.get(event.get("EndUserId") or "", ""),
                "desktop_name": event.get("DesktopName") or "",
                "desktop_id": event.get("DesktopId") or "",
                "client_ip": event.get("ClientIp") or "",
            })
        rows.sort(key=lambda row: row["when"] or start, reverse=True)
        context["signin_events"] = rows
        return context


class RecordingListView(GroupRequiredMixin, DashboardMixin, TemplateView):
    group_required = ['superadmin']
    template_name = "view_dashboards/_group_dashboard/superadmin/recording_list.html"

    def get_context_data(self, **kwargs):
        context = super(RecordingListView, self).get_context_data(**kwargs)
        context["page_title"] = "Recordings"
        context["main_nav"] = "recordings"
        days = self.request.GET.get("days", "7")
        if days not in ("7", "30"):
            days = "7"
        selected_desktop = (self.request.GET.get("desktop") or "").strip()
        profiles = list(
            Profile.objects.exclude(eds_end_user_id__isnull=True)
            .exclude(eds_end_user_id="")
            .select_related("user")
            .order_by("user__username")
        )
        desktops = list(VirtualMachine.objects.exclude(vm_id__isnull=True).exclude(vm_id="").order_by("name"))
        selected_user_pk, selected_user = cloud_id_from_user_param(self.request.GET.get("user"), profiles)
        known_desktops = {desktop.vm_id for desktop in desktops}
        if selected_desktop and selected_desktop not in known_desktops:
            selected_desktop = ""
        context["days"] = days
        context["selected_user"] = selected_user
        context["selected_user_pk"] = selected_user_pk
        context["selected_desktop"] = selected_desktop
        context["wuying_users"] = profiles
        context["desktops"] = desktops
        context["recording_error"] = ""
        context["recordings"] = []

        end = timezone.now()
        start = end - timedelta(days=int(days))
        try:
            raw_recordings = describe_recordings(start, end, selected_desktop)
        except AlibabaApiError as exc:
            context["recording_error"] = str(exc)
            raw_recordings = []

        names = {profile.eds_end_user_id: profile.user.username for profile in profiles}
        desktop_links = {desktop.vm_id: desktop for desktop in desktops}
        rows = []
        for item in raw_recordings:
            end_user_ids = item.get("EndUserIds") or []
            if isinstance(end_user_ids, str):
                end_user_ids = [end_user_ids]
            end_user_id = end_user_ids[0] if end_user_ids else ""
            if selected_user and selected_user not in end_user_ids:
                continue
            started = parse_alibaba_time(item.get("StartTime"))
            if started is not None and (started < start or started > end):
                continue
            finished = parse_alibaba_time(item.get("EndTime"))
            size = int(item.get("RecordingSize") or 0)
            if size >= 1024 * 1024:
                size_label = "{:.1f} MB".format(size / (1024 * 1024))
            elif size >= 1024:
                size_label = "{:.0f} KB".format(size / 1024)
            else:
                size_label = "{} B".format(size)
            desktop_id = item.get("DesktopId") or ""
            rows.append({
                "started": started,
                "finished": finished,
                "end_user_id": end_user_id,
                "username": names.get(end_user_id, ""),
                "desktop_name": item.get("DesktopName") or "",
                "desktop_id": desktop_id,
                "desktop": desktop_links.get(desktop_id),
                "size_label": size_label,
                "file_path": item.get("FilePath") or "",
            })
        rows.sort(key=lambda row: row["started"] or start, reverse=True)
        context["recordings"] = rows
        return context


class ReportListView(GroupRequiredMixin, DashboardMixin, TemplateView):
    group_required = ['superadmin']
    template_name = "view_dashboards/_group_dashboard/shared/report_list.html"

    def get_context_data(self, **kwargs):
        context = super(ReportListView, self).get_context_data(**kwargs)
        context["page_title"] = "Report"
        context["main_nav"] = "report"
        today = localtime(timezone.now()).date()
        raw_from = (self.request.GET.get("from") or "").strip()
        raw_to = (self.request.GET.get("to") or "").strip()
        if not raw_from and not raw_to:
            raw_from = display_date(today - timedelta(days=6))
            raw_to = display_date(today)
        selected_range, range_error = parse_date_range(raw_from, raw_to)
        profiles = list(
            Profile.objects.exclude(eds_end_user_id__isnull=True)
            .exclude(eds_end_user_id="")
            .select_related("user")
            .order_by("user__username")
        )
        report_user_pk, report_user = cloud_id_from_user_param(self.request.GET.get("report_user"), profiles)
        context["date_from"] = selected_range[2] if selected_range else display_date(raw_from) or raw_from
        context["date_to"] = selected_range[3] if selected_range else display_date(raw_to) or raw_to
        context["range_start"] = selected_range[0] if selected_range else None
        context["range_end"] = selected_range[1] if selected_range else None
        context["range_ready"] = selected_range is not None
        context["range_error"] = range_error
        context["report_user"] = report_user
        context["report_user_pk"] = report_user_pk
        context["wuying_users"] = profiles
        context["work_notes"] = []
        context["summaries_waiting"] = 0
        context["report_error"] = ""
        if selected_range is not None:
            try:
                report_rows = recording_rows(selected_range[0], selected_range[1], report_user)
            except AlibabaApiError as exc:
                context["report_error"] = str(exc)
            else:
                context["work_notes"] = work_notes(report_rows)
                context["summaries_waiting"] = pending_count(report_rows)
        return context


class ReportSummarizeView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def post(self, request, *args, **kwargs):
        selected_range, range_error = parse_date_range(request.POST.get("from"), request.POST.get("to"))
        if selected_range is None:
            return JsonResponse({"ok": False, "error": range_error or "Choose a start date and an end date first."}, status=400)
        profiles = list(Profile.objects.exclude(eds_end_user_id__isnull=True).exclude(eds_end_user_id="").select_related("user"))
        _report_user_pk, report_user = cloud_id_from_user_param(request.POST.get("report_user"), profiles)
        try:
            rows = recording_rows(selected_range[0], selected_range[1], report_user)
        except AlibabaApiError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=502)
        remaining = pending_count(rows)
        if remaining == 0:
            return JsonResponse({"ok": True, "remaining": 0, "done": True})
        key = job_key(request.user.pk, selected_range[2], selected_range[3], report_user)
        start, end = selected_range[0], selected_range[1]
        start_reading(key, lambda: recording_rows(start, end, report_user))
        return JsonResponse({"ok": True, "remaining": remaining, "started": True})


class ReportStatusView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ["superadmin"]

    def get(self, request, *args, **kwargs):
        selected_range, range_error = parse_date_range(request.GET.get("from"), request.GET.get("to"))
        if selected_range is None:
            return JsonResponse({"ok": False, "error": range_error or "Choose a start date and an end date first."}, status=400)
        profiles = list(Profile.objects.exclude(eds_end_user_id__isnull=True).exclude(eds_end_user_id="").select_related("user"))
        _report_user_pk, report_user = cloud_id_from_user_param(request.GET.get("report_user"), profiles)
        status = reading_status(job_key(request.user.pk, selected_range[2], selected_range[3], report_user))
        if status.get("state") == "error":
            return JsonResponse({"ok": False, "error": status.get("error") or "The report could not be written."})
        if status.get("state") == "running" and status.get("remaining") is not None:
            remaining = status["remaining"]
        else:
            try:
                remaining = pending_count(recording_rows(selected_range[0], selected_range[1], report_user))
            except AlibabaApiError as exc:
                return JsonResponse({"ok": False, "error": str(exc)}, status=502)
        return JsonResponse({
            "ok": True,
            "remaining": remaining,
            "running": status.get("state") == "running",
            "done": remaining == 0,
        })


def format_work_report_download(notes, range_start, range_end, report_user=""):
    lines = [
        "Work report",
        "From: {}".format(localtime(range_start).strftime("%d/%m/%Y")),
        "To: {}".format(localtime(range_end).strftime("%d/%m/%Y")),
    ]
    if report_user:
        lines.append("User: {}".format(report_user))
    lines.append("")
    if not notes:
        lines.append("No report in this date range.")
        return "\n".join(lines)
    for note in notes:
        day = note["day"].strftime("%d/%m/%Y") if note.get("day") else "-"
        lines.append("{} · {}".format(note.get("person") or "Unknown person", day))
        if note.get("report"):
            lines.append(note["report"])
        detail_lines = note.get("lines") or []
        if detail_lines:
            for line in detail_lines:
                start_at = line.get("at") or ""
                until = line.get("until") or start_at
                span = start_at if until == start_at else "{}-{}".format(start_at, until)
                lines.append("  - {} · {}".format(span, line.get("text") or "Screen is idle"))
        else:
            lines.append("  - No picture in this recording.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


class ReportDownloadView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def get(self, request, *args, **kwargs):
        selected_range, range_error = parse_date_range(request.GET.get("from"), request.GET.get("to"))
        if selected_range is None:
            messages.error(request, range_error or "Choose a start date and an end date first.")
            return HttpResponseRedirect(reverse("view_dashboards:report_list"))
        profiles = list(Profile.objects.exclude(eds_end_user_id__isnull=True).exclude(eds_end_user_id="").select_related("user"))
        report_user_pk, report_user = cloud_id_from_user_param(request.GET.get("report_user"), profiles)
        try:
            notes = work_notes(recording_rows(selected_range[0], selected_range[1], report_user))
        except AlibabaApiError as exc:
            messages.error(request, str(exc))
            return HttpResponseRedirect(
                "{}?from={}&to={}&report_user={}".format(
                    reverse("view_dashboards:report_list"),
                    selected_range[2],
                    selected_range[3],
                    report_user_pk,
                )
            )
        names = {profile.eds_end_user_id: profile.user.username for profile in profiles}
        body = format_work_report_download(notes, selected_range[0], selected_range[1], names.get(report_user, ""))
        filename = "work-report-{}-to-{}.txt".format(
            localtime(selected_range[0]).strftime("%Y-%m-%d"),
            localtime(selected_range[1]).strftime("%Y-%m-%d"),
        )
        response = HttpResponse(body.encode("utf-8-sig"), content_type="text/plain; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="{}"'.format(filename)
        return response


# Old recordings summarize URL kept so an open Recordings tab still works.
RecordingSummarizeView = ReportSummarizeView


RECORDING_PATH = re.compile(r"^[A-Za-z0-9_./+-]+\.mp4$")


class RecordingMediaView(DashboardMixin, View):
    """Superadmin, or leadership with recordings.view."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super(RecordingMediaView, self).dispatch(request, *args, **kwargs)
        from django.core.exceptions import PermissionDenied
        from apps.profiles.org import leadership_allows, leadership_for

        if request.user.groups.filter(name="superadmin").exists():
            return super(RecordingMediaView, self).dispatch(request, *args, **kwargs)
        if request.user.groups.filter(name="leadership").exists():
            leadership = leadership_for(request.user)
            if leadership_allows(leadership, "recordings", "view"):
                return super(RecordingMediaView, self).dispatch(request, *args, **kwargs)
        raise PermissionDenied

    def get(self, request, *args, **kwargs):
        file_path = (request.GET.get("path") or "").strip()
        if not RECORDING_PATH.match(file_path) or ".." in file_path:
            raise Http404
        signed_url = recording_signed_url(file_path)
        parsed = urlparse(signed_url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not (
            host.endswith(".aliyuncs.com") or host.endswith(".alibabacloud.com")
        ):
            raise Http404

        headers = {"User-Agent": "machine-dashboard"}
        range_header = request.META.get("HTTP_RANGE")
        if range_header:
            headers["Range"] = range_header
        try:
            upstream = urlopen(Request(signed_url, headers=headers), timeout=60)
        except (HTTPError, URLError):
            return HttpResponse(
                "The recording could not be opened. Refresh Recordings and try again.",
                status=502,
                content_type="text/plain",
            )

        filename = file_path.rsplit("/", 1)[-1].replace('"', "")
        disposition = "attachment" if request.GET.get("download") == "1" else "inline"

        def chunks():
            try:
                while True:
                    block = upstream.read(64 * 1024)
                    if not block:
                        break
                    yield block
            finally:
                upstream.close()

        response = StreamingHttpResponse(chunks(), status=upstream.status, content_type="video/mp4")
        response["Content-Disposition"] = '{}; filename="{}"'.format(disposition, filename)
        response["Accept-Ranges"] = "bytes"
        response["Cache-Control"] = "private, no-store"
        content_length = upstream.headers.get("Content-Length")
        content_range = upstream.headers.get("Content-Range")
        if content_length:
            response["Content-Length"] = content_length
        if content_range:
            response["Content-Range"] = content_range
        return response


class ActivityLogListView(GroupRequiredMixin, DashboardMixin, ListView):
    group_required = ['superadmin']
    model = ActivityLog
    template_name = "view_dashboards/_group_dashboard/superadmin/activity_list.html"
    context_object_name = "activity_logs"
    paginate_by = 30

    def get_queryset(self):
        return ActivityLog.objects.select_related("actor", "virtual_machine").order_by("-created")

    def get_context_data(self, **kwargs):
        context = super(ActivityLogListView, self).get_context_data(**kwargs)
        context["page_title"] = "Activity"
        context["selected_page"] = "activity"
        context["main_nav"] = "activity"

        return context
