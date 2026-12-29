"""What each computer has open now, and active / idle time per day."""
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.decorators import method_decorator
from django.views.generic import View
from django.views.generic.base import TemplateView

from apps.virtuals.agent import (
    agent_script,
    agent_token,
    app_label,
    day_spans,
    day_totals,
    idle_devices,
    idle_since,
    is_online,
)
from apps.virtuals.models import AgentDevice, VirtualMachine
from apps.virtuals.templatetags.dashboard_time import dash_duration
from core.mixins import DashboardMixin, GroupRequiredMixin, MonitoringAccessMixin
from view_api.views import AlibabaApiError, powershell_result, refresh_desktop, start_powershell, write_log
from view_dashboards.helpers import sync_desktops_if_stale

JOB_LIMIT = timedelta(minutes=10)
TIMELINE_ROWS = 200


def chosen_day(request):
    today = timezone.localdate()
    try:
        day = parse_date(request.GET.get("day") or "") or today
    except ValueError:
        day = today
    return min(day, today)


def check_job(device):
    """Finish a started install or remove once the computer has answered. Returns None when removed."""
    if not device.job_id:
        return device
    if device.job_kind == "install" and device.last_seen and device.last_seen > device.job_started:
        finished, error = True, ""
    elif not cache.add("agent-job-{}".format(device.pk), 1, 5):
        return device
    else:
        try:
            finished, error = powershell_result(device.virtual_machine, device.job_id)
        except AlibabaApiError:
            finished, error = False, ""
        if not finished and timezone.now() - device.job_started > JOB_LIMIT:
            finished, error = True, "The computer did not answer. Try again."
    if not finished:
        return device
    if device.job_kind == "remove" and not error:
        device.delete()
        return None
    if device.job_kind == "install" and not error:
        device.installed = timezone.now()
    device.job_id, device.job_kind, device.job_error = "", "", error[:300]
    device.save(update_fields=["installed", "job_id", "job_kind", "job_error", "modified"])
    return device


class ProductivityView(MonitoringAccessMixin, TemplateView):
    template_name = "view_dashboards/_group_dashboard/shared/productivity.html"

    def get(self, request, *args, **kwargs):
        # The buttons depend on whether each computer is on, so keep the saved status fresh.
        try:
            sync_desktops_if_stale()
        except AlibabaApiError:
            pass
        return super(ProductivityView, self).get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(ProductivityView, self).get_context_data(**kwargs)
        day = chosen_day(self.request)
        desktops = list(self.monitor_queryset.order_by("name", "id"))
        devices = {
            device.virtual_machine_id: device
            for device in AgentDevice.objects.filter(virtual_machine__in=desktops).select_related("virtual_machine")
        }
        totals = day_totals(desktops, day)
        rows = []
        for vm in desktops:
            device = devices.get(vm.pk)
            if device is not None:
                device = check_job(device)
            total = totals.get(vm.pk) or {}
            rows.append({
                "vm": vm,
                "device": device,
                "online": is_online(device),
                "app": app_label(device.app) if device else "",
                "active": total.get("active"),
                "idle": total.get("idle"),
                "apps": (total.get("apps") or [])[:3],
            })
        context["page_title"] = "Productivity"
        context["main_nav"] = "productivity"
        context["rows"] = rows
        context["day"] = day
        context["is_today"] = day == timezone.localdate()
        return context


class IdleWorkersView(MonitoringAccessMixin, View):
    """Workers idle right now, for the notice in the corner of every dashboard page."""

    def get(self, request):
        now = timezone.now()
        rows = []
        for device in idle_devices(self.monitor_queryset, now):
            vm = device.virtual_machine
            since = idle_since(device)
            rows.append((since, {
                "id": vm.pk,
                "key": "{}:{}".format(vm.pk, int(since.timestamp())),
                "worker": str(vm.user) if vm.user_id else "Unassigned",
                "computer": vm.name or "Untitled",
                "app": app_label(device.app),
                "idle": dash_duration(max(now - since, timedelta())),
                "seconds": int(max(now - since, timedelta()).total_seconds()),
                "since": timezone.localtime(since).strftime("%H:%M"),
                "url": reverse("view_dashboards:productivity_detail", args=[vm.pk]),
            }))
        rows.sort(key=lambda row: row[0])
        return JsonResponse({"idle": [row for _since, row in rows]})


class ProductivityDetailView(MonitoringAccessMixin, TemplateView):
    template_name = "view_dashboards/_group_dashboard/shared/productivity_detail.html"

    def get_context_data(self, **kwargs):
        context = super(ProductivityDetailView, self).get_context_data(**kwargs)
        vm = get_object_or_404(self.monitor_queryset, pk=self.kwargs["pk"])
        day = chosen_day(self.request)
        spans = day_spans([vm], day)
        titles = (
            spans.filter(is_idle=False).exclude(title="").order_by()
            .values("app", "title").annotate(total=Sum("length")).order_by("-total")[:15]
        )
        timeline = list(spans.select_related("user").order_by("-started")[:TIMELINE_ROWS])
        for span in timeline:
            span.label = app_label(span.app)
        context["page_title"] = "Productivity · {}".format(vm.name or "Computer")
        context["main_nav"] = "productivity"
        context["desktop"] = vm
        context["day"] = day
        context["is_today"] = day == timezone.localdate()
        context["total"] = day_totals([vm], day).get(vm.pk)
        context["titles"] = [dict(row, label=app_label(row["app"])) for row in titles]
        context["timeline"] = timeline
        context["timeline_limit"] = TIMELINE_ROWS
        return context


# Not one long transaction: the computer may call back before this request ends,
# and it has to find its row already saved.
@method_decorator(transaction.non_atomic_requests, name="dispatch")
class AgentJobView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ["superadmin"]
    kind = ""

    def post(self, request, pk):
        vm = get_object_or_404(VirtualMachine, pk=pk)
        back = HttpResponseRedirect(reverse("view_dashboards:productivity"))
        try:
            vm = refresh_desktop(vm) or vm
        except AlibabaApiError:
            pass
        if vm.status != "Running":
            messages.error(request, "Start this computer first.")
            return back
        script = self.script(request, vm)
        if not script:
            return back
        device, _created = AgentDevice.objects.get_or_create(virtual_machine=vm)
        started = timezone.now()
        try:
            job_id = start_powershell(vm, script)
        except AlibabaApiError as exc:
            write_log(request, vm, "API Error", str(exc))
            AgentDevice.objects.filter(pk=device.pk).update(job_error=str(exc)[:300])
            return back
        AgentDevice.objects.filter(pk=device.pk).update(
            job_id=job_id, job_kind=self.kind, job_started=started, job_error=""
        )
        write_log(request, vm, "Update", self.log_text)
        return back


class AgentInstallView(AgentJobView):
    kind = "install"
    log_text = "Installed the monitoring program"

    def script(self, request, vm):
        server = (getattr(settings, "AGENT_SERVER_URL", "") or request.build_absolute_uri("/")).rstrip("/")
        if not server.startswith("https://"):
            messages.error(
                request,
                "Install this from the live website. The cloud computer cannot reach a dashboard on your own PC.",
            )
            return ""
        return agent_script("install.ps1", server=server, desktop=vm.vm_id or "", token=agent_token(vm))


class AgentRemoveView(AgentJobView):
    kind = "remove"
    log_text = "Removed the monitoring program"

    def script(self, request, vm):
        return agent_script("remove.ps1")
