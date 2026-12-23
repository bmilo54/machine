"""Leadership-scoped recordings and work reports."""
from datetime import timedelta

from django.contrib import messages
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.timezone import localtime
from django.views.generic import View
from django.views.generic.base import TemplateView

from django.contrib.auth.models import User

from apps.profiles.org import cloud_id_from_user_param, leadership_desktops, leadership_for, leadership_worker_users
from apps.virtuals.screen_summary import (
    display_date,
    job_key,
    parse_date_range,
    pending_count,
    reading_status,
    recording_rows,
    start_reading,
    work_notes,
)
from core.mixins import LeadershipRequiredMixin
from view_api.views import AlibabaApiError, describe_recordings, parse_alibaba_time
from view_dashboards.reports.views import format_work_report_download


def _allowed_end_user_ids(leadership):
    return set(
        leadership_worker_users(leadership)
        .exclude(profile__eds_end_user_id__isnull=True)
        .exclude(profile__eds_end_user_id="")
        .values_list("profile__eds_end_user_id", flat=True)
    )


def _allowed_desktop_ids(user):
    return set(
        leadership_desktops(user)
        .exclude(vm_id__isnull=True)
        .exclude(vm_id="")
        .values_list("vm_id", flat=True)
    )


def _scoped_recording_rows(user, leadership, start, end, end_user_id="", desktop_id=""):
    allowed_desktops = _allowed_desktop_ids(user)
    allowed_users = _allowed_end_user_ids(leadership)
    if desktop_id and desktop_id not in allowed_desktops:
        return []
    if end_user_id and end_user_id not in allowed_users:
        return []
    rows = recording_rows(start, end, end_user_id, desktop_id)
    return [
        row
        for row in rows
        if (row.get("desktop_id") or "") in allowed_desktops
        and (not row.get("end_user_id") or row.get("end_user_id") in allowed_users)
    ]


class LeadershipRecordingListView(LeadershipRequiredMixin, TemplateView):
    leadership_permission = ("recordings", "view")
    template_name = "view_dashboards/_group_dashboard/leadership/recording_list.html"

    def get_context_data(self, **kwargs):
        context = super(LeadershipRecordingListView, self).get_context_data(**kwargs)
        context["page_title"] = "Recordings"
        context["main_nav"] = "recordings"
        days = self.request.GET.get("days", "7")
        if days not in ("7", "30"):
            days = "7"
        selected_desktop = (self.request.GET.get("desktop") or "").strip()
        profiles = list(
            leadership_worker_users(self.leadership)
            .exclude(profile__eds_end_user_id__isnull=True)
            .exclude(profile__eds_end_user_id="")
        )
        # profiles from User queryset with select_related profile
        profile_rows = [account.profile for account in profiles if hasattr(account, "profile")]
        desktops = list(
            leadership_desktops(self.request.user)
            .exclude(vm_id__isnull=True)
            .exclude(vm_id="")
            .order_by("name")
        )
        selected_user_pk, selected_user = cloud_id_from_user_param(self.request.GET.get("user"), profile_rows)
        known_ids = {profile.eds_end_user_id for profile in profile_rows}
        known_desktops = {desktop.vm_id for desktop in desktops}
        if selected_desktop and selected_desktop not in known_desktops:
            selected_desktop = ""
        context["days"] = days
        context["selected_user"] = selected_user
        context["selected_user_pk"] = selected_user_pk
        context["selected_desktop"] = selected_desktop
        context["wuying_users"] = profile_rows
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

        names = {profile.eds_end_user_id: profile.user.username for profile in profile_rows}
        desktop_links = {desktop.vm_id: desktop for desktop in desktops}
        rows = []
        for item in raw_recordings:
            desktop_id = item.get("DesktopId") or ""
            if desktop_id not in known_desktops:
                continue
            end_user_ids = item.get("EndUserIds") or []
            if isinstance(end_user_ids, str):
                end_user_ids = [end_user_ids]
            end_user_id = end_user_ids[0] if end_user_ids else ""
            if selected_user and selected_user not in end_user_ids:
                continue
            if end_user_id and end_user_id not in known_ids:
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


class LeadershipReportListView(LeadershipRequiredMixin, TemplateView):
    leadership_permission = ("reports", "view")
    template_name = "view_dashboards/_group_dashboard/shared/report_list.html"

    def get_context_data(self, **kwargs):
        context = super(LeadershipReportListView, self).get_context_data(**kwargs)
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
            leadership_worker_users(self.leadership)
            .exclude(profile__eds_end_user_id__isnull=True)
            .exclude(profile__eds_end_user_id="")
        )
        profile_rows = [account.profile for account in profiles if hasattr(account, "profile")]
        report_user_pk, report_user = cloud_id_from_user_param(self.request.GET.get("report_user"), profile_rows)
        context["date_from"] = selected_range[2] if selected_range else display_date(raw_from) or raw_from
        context["date_to"] = selected_range[3] if selected_range else display_date(raw_to) or raw_to
        context["range_start"] = selected_range[0] if selected_range else None
        context["range_end"] = selected_range[1] if selected_range else None
        context["range_ready"] = selected_range is not None
        context["range_error"] = range_error
        context["report_user"] = report_user
        context["report_user_pk"] = report_user_pk
        context["wuying_users"] = profile_rows
        context["work_notes"] = []
        context["summaries_waiting"] = 0
        context["report_error"] = ""
        if selected_range is not None:
            try:
                report_rows = _scoped_recording_rows(
                    self.request.user,
                    self.leadership,
                    selected_range[0],
                    selected_range[1],
                    report_user,
                )
            except AlibabaApiError as exc:
                context["report_error"] = str(exc)
            else:
                context["work_notes"] = work_notes(report_rows)
                context["summaries_waiting"] = pending_count(report_rows)
        return context


class LeadershipReportSummarizeView(LeadershipRequiredMixin, View):
    leadership_permission = ("reports", "view")

    def post(self, request, *args, **kwargs):
        selected_range, range_error = parse_date_range(request.POST.get("from"), request.POST.get("to"))
        if selected_range is None:
            return JsonResponse(
                {"ok": False, "error": range_error or "Choose a start date and an end date first."},
                status=400,
            )
        profile_rows = [
            account.profile
            for account in leadership_worker_users(self.leadership)
            .exclude(profile__eds_end_user_id__isnull=True)
            .exclude(profile__eds_end_user_id="")
        ]
        _report_user_pk, report_user = cloud_id_from_user_param(request.POST.get("report_user"), profile_rows)
        allowed_users = _allowed_end_user_ids(self.leadership)
        allowed_desktops = list(_allowed_desktop_ids(request.user))
        if report_user and report_user not in allowed_users:
            return JsonResponse({"ok": False, "error": "That user is not under this leadership account."}, status=403)
        if not allowed_desktops:
            return JsonResponse({"ok": True, "remaining": 0, "done": True, "processed": 0})

        try:
            rows = _scoped_recording_rows(
                request.user, self.leadership, selected_range[0], selected_range[1], report_user
            )
        except AlibabaApiError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=502)
        remaining = pending_count(rows)
        if remaining == 0:
            return JsonResponse({"ok": True, "remaining": 0, "done": True})
        key = job_key(request.user.pk, selected_range[2], selected_range[3], report_user)
        user_id = request.user.pk
        start, end = selected_range[0], selected_range[1]

        def load_rows():
            user = User.objects.get(pk=user_id)
            leadership = leadership_for(user)
            return _scoped_recording_rows(user, leadership, start, end, report_user)

        start_reading(key, load_rows)
        return JsonResponse({"ok": True, "remaining": remaining, "started": True})


class LeadershipReportStatusView(LeadershipRequiredMixin, View):
    leadership_permission = ("reports", "view")

    def get(self, request, *args, **kwargs):
        selected_range, range_error = parse_date_range(request.GET.get("from"), request.GET.get("to"))
        if selected_range is None:
            return JsonResponse({"ok": False, "error": range_error or "Choose a start date and an end date first."}, status=400)
        profile_rows = [
            account.profile
            for account in leadership_worker_users(self.leadership)
            .exclude(profile__eds_end_user_id__isnull=True)
            .exclude(profile__eds_end_user_id="")
        ]
        _report_user_pk, report_user = cloud_id_from_user_param(request.GET.get("report_user"), profile_rows)
        status = reading_status(job_key(request.user.pk, selected_range[2], selected_range[3], report_user))
        if status.get("state") == "error":
            return JsonResponse({"ok": False, "error": status.get("error") or "The report could not be written."})
        if status.get("state") == "running" and status.get("remaining") is not None:
            remaining = status["remaining"]
        else:
            try:
                rows = _scoped_recording_rows(
                    request.user, self.leadership, selected_range[0], selected_range[1], report_user
                )
            except AlibabaApiError as exc:
                return JsonResponse({"ok": False, "error": str(exc)}, status=502)
            remaining = pending_count(rows)
        return JsonResponse({
            "ok": True,
            "remaining": remaining,
            "running": status.get("state") == "running",
            "done": remaining == 0,
        })


class LeadershipReportDownloadView(LeadershipRequiredMixin, View):
    leadership_permission = ("reports", "view")

    def get(self, request, *args, **kwargs):
        selected_range, range_error = parse_date_range(request.GET.get("from"), request.GET.get("to"))
        if selected_range is None:
            messages.error(request, range_error or "Choose a start date and an end date first.")
            return HttpResponseRedirect(reverse("view_dashboards:lead_report_list"))
        profile_rows = [
            account.profile
            for account in leadership_worker_users(self.leadership)
            .exclude(profile__eds_end_user_id__isnull=True)
            .exclude(profile__eds_end_user_id="")
        ]
        report_user_pk, report_user = cloud_id_from_user_param(request.GET.get("report_user"), profile_rows)
        allowed_users = _allowed_end_user_ids(self.leadership)
        if report_user and report_user not in allowed_users:
            report_user = ""
        try:
            notes = work_notes(
                _scoped_recording_rows(
                    request.user,
                    self.leadership,
                    selected_range[0],
                    selected_range[1],
                    report_user,
                )
            )
        except AlibabaApiError as exc:
            messages.error(request, str(exc))
            return HttpResponseRedirect(
                "{}?from={}&to={}&report_user={}".format(
                    reverse("view_dashboards:lead_report_list"),
                    selected_range[2],
                    selected_range[3],
                    report_user_pk,
                )
            )
        names = {profile.eds_end_user_id: profile.user.username for profile in profile_rows}
        body = format_work_report_download(notes, selected_range[0], selected_range[1], names.get(report_user, ""))
        filename = "work-report-{}-to-{}.txt".format(
            localtime(selected_range[0]).strftime("%Y-%m-%d"),
            localtime(selected_range[1]).strftime("%Y-%m-%d"),
        )
        response = HttpResponse(body.encode("utf-8-sig"), content_type="text/plain; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="{}"'.format(filename)
        return response
