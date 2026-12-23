"""Worker my-computer start/stop/connect views."""
from django.contrib import messages
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.generic import View
from django.views.generic.base import TemplateView

from apps.virtuals.models import VirtualMachine
from core.mixins import WorkerRequiredMixin
from view_api.views import (
    AlibabaApiError,
    BUSY_STATUSES,
    desktop_auth_code,
    operate_desktop,
    refresh_desktop,
    write_log,
)
from view_dashboards.helpers import POWER_ACTIONS, WEB_SDK_CONTAINER, WEB_SDK_SCRIPT, web_sdk_installed

WORKER_STATUS_LABELS = {
    "Running": "Ready",
    "Stopped": "Turned off",
    "Starting": "Turning on",
    "Stopping": "Turning off",
    "Creating": "Being prepared",
    "Upgrading": "Being updated",
    "Updating": "Being updated",
}


def worker_desktops(user):
    return VirtualMachine.objects.filter(user=user).exclude(vm_id="").order_by("name")


class MyComputerView(WorkerRequiredMixin, TemplateView):
    template_name = "view_dashboards/_group_dashboard/worker/my_computer.html"

    def get_context_data(self, **kwargs):
        context = super(MyComputerView, self).get_context_data(**kwargs)
        rows = []
        for vm in worker_desktops(self.request.user):
            try:
                vm = refresh_desktop(vm) or vm
            except AlibabaApiError:
                pass
            rows.append({
                "vm": vm,
                "label": WORKER_STATUS_LABELS.get(vm.status, "Not available"),
                "busy": vm.status in BUSY_STATUSES,
            })
        context["page_title"] = "My computer"
        context["main_nav"] = "my_computer"
        context["computers"] = rows
        context["any_busy"] = any(row["busy"] for row in rows)
        return context


class MyComputerStartView(WorkerRequiredMixin, View):
    def post(self, request, pk):
        vm = get_object_or_404(worker_desktops(request.user), pk=pk)
        back = reverse("view_dashboards:my_computer")
        try:
            refresh_desktop(vm)
        except AlibabaApiError:
            pass
        if vm.status == "Running":
            messages.info(request, "Your computer is already on.")
            return HttpResponseRedirect(back)
        if vm.status in ("Upgrading", "Updating"):
            messages.info(request, "Your computer is being updated. Wait until that finishes.")
            return HttpResponseRedirect(back)
        if vm.status != "Stopped":
            messages.info(request, "Your computer is busy. Wait a moment and try again.")
            return HttpResponseRedirect(back)
        try:
            operate_desktop(request, vm, *POWER_ACTIONS["start"])
        except AlibabaApiError:
            messages.error(request, "Your computer could not be turned on. Ask your administrator.")
        else:
            messages.success(request, "Turning on your computer. This takes about a minute.")
        return HttpResponseRedirect(back)


class MyComputerStopView(WorkerRequiredMixin, View):
    def post(self, request, pk):
        vm = get_object_or_404(worker_desktops(request.user), pk=pk)
        back = reverse("view_dashboards:my_computer")
        try:
            refresh_desktop(vm)
        except AlibabaApiError:
            pass
        if vm.status == "Stopped":
            messages.info(request, "Your computer is already off.")
            return HttpResponseRedirect(back)
        if vm.status in ("Upgrading", "Updating"):
            messages.info(request, "Your computer is being updated. Wait until that finishes.")
            return HttpResponseRedirect(back)
        if vm.status != "Running":
            messages.info(request, "Your computer is busy. Wait a moment and try again.")
            return HttpResponseRedirect(back)
        try:
            operate_desktop(request, vm, *POWER_ACTIONS["stop"])
        except AlibabaApiError as exc:
            if "not running" in str(exc).lower():
                vm.status = "Stopped"
                vm.save(update_fields=["status", "modified"])
                messages.info(request, "Your computer is already off.")
            else:
                messages.error(request, "Your computer could not be turned off. Ask your administrator.")
        else:
            messages.success(
                request,
                "Turning off your computer. Next time, leave it on about 5 minutes after you disconnect "
                "so the screen recording can upload.",
            )

        return HttpResponseRedirect(back)


class MyComputerStatusView(WorkerRequiredMixin, View):
    def get(self, request):
        rows = []
        for vm in worker_desktops(request.user):
            try:
                vm = refresh_desktop(vm) or vm
            except AlibabaApiError:
                pass
            rows.append({
                "id": vm.pk,
                "status": vm.status,
                "label": WORKER_STATUS_LABELS.get(vm.status, "Not available"),
                "busy": vm.status in BUSY_STATUSES,
                "running": vm.status == "Running",
                "stopped": vm.status == "Stopped",
            })
        return JsonResponse({
            "computers": rows,
            "any_busy": any(row["busy"] for row in rows),
        })


class MyComputerConnectView(WorkerRequiredMixin, TemplateView):
    template_name = "view_dashboards/_group_dashboard/worker/connect.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.groups.exists():
            self.vm = get_object_or_404(worker_desktops(request.user), pk=kwargs["pk"])
        return super(MyComputerConnectView, self).dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        try:
            refreshed = refresh_desktop(self.vm)
        except AlibabaApiError:
            refreshed = self.vm
        if refreshed is None or self.vm.status != "Running":
            messages.info(request, "Turn on your computer first.")
            return HttpResponseRedirect(reverse("view_dashboards:my_computer"))
        return super(MyComputerConnectView, self).get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(MyComputerConnectView, self).get_context_data(**kwargs)
        context["page_title"] = self.vm.name or "My computer"
        context["computer"] = self.vm
        context["sdk_ready"] = web_sdk_installed()
        context["sdk_script"] = WEB_SDK_SCRIPT
        context["sdk_container"] = WEB_SDK_CONTAINER
        context["session_config"] = {
            "desktopId": self.vm.vm_id,
            "regionId": self.vm.region,
            "overseas": not (self.vm.region or "").startswith("cn-"),
            "codeUrl": reverse("view_dashboards:my_computer_code", args=[self.vm.pk]),
            "backUrl": reverse("view_dashboards:my_computer"),
        }
        return context


class MyComputerCodeView(WorkerRequiredMixin, View):
    def post(self, request, pk):
        vm = get_object_or_404(worker_desktops(request.user), pk=pk)
        try:
            vm = refresh_desktop(vm) or vm
        except AlibabaApiError:
            pass
        if vm is None or vm.status != "Running":
            return JsonResponse({"detail": "Turn on your computer first."}, status=409)
        try:
            ticket = desktop_auth_code(vm)
        except AlibabaApiError as exc:
            write_log(request, vm, "API Error", str(exc))
            return JsonResponse(
                {"detail": "Your computer could not be opened. Ask your administrator."},
                status=502,
            )
        write_log(request, vm, "Connect", "Opened in the browser")
        response = JsonResponse({"ticket": ticket})
        response["Cache-Control"] = "no-store"
        return response
