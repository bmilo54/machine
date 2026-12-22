"""Company / leadership admin views and leadership-scoped desktop views."""
import base64

from django.contrib import messages
from django.contrib.auth.models import Group, User
from django.db.models import Count
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse, reverse_lazy
from django.views.generic import DetailView, ListView, View
from django.views.generic.edit import CreateView, DeleteView, FormView, UpdateView

from apps.profiles.models import Leadership, Profile
from apps.profiles.org import (
    LOCKED_PERMISSIONS,
    PERMISSION_MODULES,
    default_company,
    leadership_activity,
    leadership_allows,
    leadership_desktops,
    normalize_permissions,
)
from apps.virtuals.choices import spec_summary
from apps.virtuals.models import CloudRegion, OfficeNetwork, VMProfile, VirtualMachine
from core.mixins import DashboardMixin, GroupRequiredMixin, LeadershipRequiredMixin
from view_api.views import (
    AlibabaApiError,
    BUSY_STATUSES,
    apply_desktop,
    apply_due_scheduled_stops,
    assign_desktop_user,
    connection_ticket,
    create_cloud_desktop,
    leadership_desktop_policy_id,
    delete_cloud_desktop,
    describe_desktops,
    mark_desktop_released,
    migrate_desktop_to_network,
    operate_desktop,
    refresh_desktop,
    rename_desktop,
    write_log,
)
from view_dashboards.desktops.forms import DesktopCreateForm, VirtualMachineForm
from view_dashboards.forms_common import leadership_office_network_queryset
from view_dashboards.helpers import (
    POWER_ACTIONS,
    DashboardFormMixin,
    clear_desktop_speed_caches,
    log_desktop,
    pop_leadership_password,
    quote_desktop,
    region_names,
    stash_leadership_password,
    sync_desktops_if_stale,
)
from view_dashboards.leadership.forms import (
    LeadershipCreateForm,
    LeadershipUpdateForm,
    permissions_from_post,
)

class CompanyListView(GroupRequiredMixin, DashboardMixin, ListView):
    group_required = ['superadmin']
    model = Leadership
    template_name = "view_dashboards/_group_dashboard/superadmin/company_list.html"
    context_object_name = "leaderships"

    def get_queryset(self):
        return Leadership.objects.select_related("user").prefetch_related("regions").annotate(
            desktop_count=Count("virtual_machines", distinct=True),
        ).order_by("display_name", "user__username")

    def get_context_data(self, **kwargs):
        context = super(CompanyListView, self).get_context_data(**kwargs)
        context["page_title"] = "Leadership"
        context["main_nav"] = "companies"
        context["selected_page"] = "companies"
        context["leadership_password_once"] = pop_leadership_password(self.request)
        return context


class CompanyCreateView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def get(self, request, *args, **kwargs):
        return HttpResponseRedirect(reverse("view_dashboards:company_list"))

    def post(self, request, *args, **kwargs):
        return HttpResponseRedirect(reverse("view_dashboards:company_list"))


class LeadershipCreateView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ['superadmin']
    form_class = LeadershipCreateForm
    cancel_url_name = "view_dashboards:company_list"
    page_subtitle = (
        "Creates a dashboard login in the leadership group. "
        "You can set what they may view, create, update, and delete after this."
    )

    def get_context_data(self, **kwargs):
        context = super(LeadershipCreateView, self).get_context_data(**kwargs)
        context["page_title"] = "Create leadership"
        context["main_nav"] = "companies"
        context["submit_label"] = "Create leadership"
        return context

    def form_valid(self, form):
        company = default_company()
        username = form.cleaned_data["username"]
        password = form.cleaned_data["password"]
        display_name = (form.cleaned_data.get("display_name") or username).strip()
        group, _ = Group.objects.get_or_create(name="leadership")
        user = User.objects.create_user(username=username, password=password)
        user.groups.add(group)
        Profile.objects.get_or_create(user=user, defaults={"created_by": self.request.user})
        leadership = Leadership.objects.create(
            company=company,
            user=user,
            display_name=display_name,
            is_active=True,
            permissions=normalize_permissions(None),
            created_by=self.request.user,
        )
        # Start with the superadmin's regions. The leadership can change them afterwards.
        leadership.regions.set(CloudRegion.objects.filter(enabled=True))
        stash_leadership_password(self.request, display_name, username, password)
        log_desktop(
            self.request,
            None,
            "Create user",
            details="Created leadership {}.".format(username),
            desktop_name=display_name,
        )
        messages.success(
            self.request,
            "Leadership {} created. Set their permissions next.".format(username),
        )
        return HttpResponseRedirect(reverse("view_dashboards:leadership_update", args=[leadership.pk]))


class LeadershipUpdateView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ['superadmin']
    form_class = LeadershipUpdateForm
    cancel_url_name = "view_dashboards:company_list"

    def dispatch(self, request, *args, **kwargs):
        self.leadership = get_object_or_404(
            Leadership.objects.select_related("company", "user"),
            pk=kwargs["pk"],
        )
        return super(LeadershipUpdateView, self).dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super(LeadershipUpdateView, self).get_form_kwargs()
        kwargs["leadership"] = self.leadership
        return kwargs

    def get_initial(self):
        return {
            "display_name": self.leadership.display_name,
            "is_active": self.leadership.is_active,
        }

    def get_context_data(self, **kwargs):
        context = super(LeadershipUpdateView, self).get_context_data(**kwargs)
        perms = normalize_permissions(self.leadership.permissions)
        permission_rows = []
        for module, label, actions in PERMISSION_MODULES:
            cells = []
            for action in ("view", "create", "update", "delete"):
                if action not in actions:
                    cells.append(None)
                    continue
                locked = (LOCKED_PERMISSIONS.get(module) or {}).get(action)
                checked = locked if locked is not None else bool((perms.get(module) or {}).get(action))
                cells.append({
                    "name": "perm_{}_{}".format(module, action),
                    "checked": checked,
                    "disabled": locked is not None,
                })
            permission_rows.append({
                "label": label,
                "cells": cells,
                "locked_update": module in ("specs", "networking"),
            })
        context["page_title"] = "Edit leadership"
        context["main_nav"] = "companies"
        context["leadership"] = self.leadership
        context["permission_rows"] = permission_rows
        context["submit_label"] = "Save leadership"
        context["page_subtitle"] = (
            "Choose what {} may do. Specs and premium bandwidth stay with the superadmin; "
            "leadership may still assign VMs to office networks when desktops.update is on.".format(
                self.leadership.display_name or self.leadership.user.username
            )
        )
        return context

    def form_valid(self, form):
        leadership = self.leadership
        leadership.display_name = (form.cleaned_data.get("display_name") or leadership.user.username).strip()
        leadership.is_active = bool(form.cleaned_data.get("is_active"))
        leadership.permissions = permissions_from_post(self.request.POST, leadership.permissions)
        leadership.modified_by = self.request.user
        leadership.save()
        password = form.cleaned_data.get("password") or ""
        if password:
            leadership.user.set_password(password)
            leadership.user.save(update_fields=["password"])
            stash_leadership_password(
                self.request,
                leadership.display_name,
                leadership.user.username,
                password,
            )
        log_desktop(
            self.request,
            None,
            "Update",
            details="Updated leadership {} permissions.".format(leadership.user.username),
            desktop_name=leadership.display_name,
        )
        messages.success(self.request, "Saved leadership {}.".format(leadership.user.username))
        return HttpResponseRedirect(reverse("view_dashboards:company_list"))

class LeadershipDesktopListView(LeadershipRequiredMixin, ListView):
    """Leadership sees only their own desktops."""

    leadership_permission = ("desktops", "view")
    template_name = "view_dashboards/_group_dashboard/leadership/desktop_list.html"
    context_object_name = "desktops"
    paginate_by = 20

    def get_queryset(self):
        return leadership_desktops(self.request.user).order_by("-created")

    def get(self, request, *args, **kwargs):
        try:
            apply_due_scheduled_stops()
        except Exception:
            pass
        try:
            sync_desktops_if_stale()
        except AlibabaApiError:
            pass
        return super(LeadershipDesktopListView, self).get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(LeadershipDesktopListView, self).get_context_data(**kwargs)
        context["page_title"] = "My desktops"
        context["selected_page"] = "desktops"
        context["main_nav"] = "desktops"
        context["busy_statuses"] = BUSY_STATUSES
        names = region_names()
        networks = {
            network.directory_id: network
            for network in OfficeNetwork.objects.select_related("region")
        }
        for desktop in context["desktops"]:
            desktop.region_label = names.get(desktop.region) or desktop.region
            network = networks.get(desktop.directory_id)
            desktop.network_label = network.display_name if network else ""
            desktop.price = quote_desktop(desktop)
        return context


class LeadershipDesktopDetailView(LeadershipRequiredMixin, DetailView):
    leadership_permission = ("desktops", "view")
    template_name = "view_dashboards/_group_dashboard/leadership/desktop_detail.html"
    context_object_name = "desktop"

    def get_queryset(self):
        return leadership_desktops(self.request.user)

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.vm_id:
            try:
                refreshed = refresh_desktop(self.object)
            except AlibabaApiError as exc:
                messages.warning(request, "Could not refresh the status from Alibaba: {}".format(exc))
            else:
                if refreshed is None:
                    messages.info(
                        request,
                        "This computer was released on Alibaba, so it is no longer on your list.",
                    )
                    return HttpResponseRedirect(reverse("view_dashboards:lead_desktop_list"))
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super(LeadershipDesktopDetailView, self).get_context_data(**kwargs)
        context["page_title"] = self.object.name or "Desktop"
        self.object.refresh_from_db()
        context["desktop_price"] = quote_desktop(self.object)
        context["desktop_busy"] = self.object.status in BUSY_STATUSES
        context["selected_page"] = "desktops"
        context["main_nav"] = "desktops"
        context["activity_logs"] = (
            leadership_activity(self.leadership)
            .filter(virtual_machine=self.object)
            .select_related("actor")
            .order_by("-created")[:30]
        )
        office = OfficeNetwork.objects.select_related("region").filter(
            directory_id=self.object.directory_id
        ).first()
        context["office_network"] = office
        context["region_label"] = region_names().get(self.object.region) or self.object.region
        return context


class LeadershipDesktopCreateView(LeadershipRequiredMixin, DashboardFormMixin, CreateView):
    leadership_permission = ("desktops", "create")
    model = VirtualMachine
    form_class = DesktopCreateForm
    page_subtitle = (
        "Purchases a Windows 11 Pro computer under your leadership account. "
        "Alibaba bills it pay-as-you-go."
    )
    cancel_url_name = "view_dashboards:lead_desktop_list"

    def get_form_kwargs(self):
        kwargs = super(LeadershipDesktopCreateView, self).get_form_kwargs()
        kwargs["leadership"] = self.leadership
        return kwargs

    def get_context_data(self, **kwargs):
        context = super(LeadershipDesktopCreateView, self).get_context_data(**kwargs)
        context["page_title"] = "Create virtual machine"
        context["main_nav"] = "desktops"
        context["submit_label"] = "Create virtual machine"
        context["profile_networks"] = {
            str(pk): str(network_id or "")
            for pk, network_id in VMProfile.objects.values_list("pk", "office_network_id")
        }
        return context

    def form_valid(self, form):
        vm = form.save(commit=False)
        vm.leadership = self.leadership
        end_user_id = ""
        if vm.user_id:
            profile = Profile.objects.filter(user_id=vm.user_id).first()
            if profile and profile.eds_end_user_id:
                end_user_id = profile.eds_end_user_id
        try:
            network = form.cleaned_data.get("office_network")
            if vm.current_profile is not None and vm.current_profile.office_network_id:
                network = vm.current_profile.office_network
            created = create_cloud_desktop(
                vm.name,
                vm.current_profile,
                end_user_id,
                network,
                leadership_desktop_policy_id(self.leadership, network),
            )
        except AlibabaApiError as exc:
            log_desktop(
                self.request,
                None,
                "API Error",
                details=str(exc),
                desktop_name=vm.name or "",
            )
            form.add_error(None, str(exc))
            return self.form_invalid(form)

        vm.vm_id = created["vm_id"]
        vm.cpu = created["cpu"]
        vm.ram = created["ram"]
        vm.desktop_type = created["desktop_type"]
        vm.system_disk = created["system_disk"]
        vm.data_disk = created["data_disk"]
        vm.status = "Creating"
        vm.region = created["region"]
        vm.directory_id = created["directory_id"]
        vm.created_by = self.request.user
        vm.leadership = self.leadership
        vm.save()
        self.object = vm
        log_desktop(
            self.request,
            vm,
            "Create",
            new_value=spec_summary(vm.desktop_type, vm.system_disk, vm.data_disk),
            details="Created Windows 11 Pro desktop on Alibaba, pay-as-you-go",
        )
        if vm.user_id:
            log_desktop(
                self.request,
                vm,
                "Assign",
                new_value=str(vm.user),
                details="Assigned when the desktop was created",
            )
        messages.success(
            self.request,
            "Alibaba is creating this Windows 11 Pro desktop. This page updates the status on its own.",
        )
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse("view_dashboards:lead_desktop_detail", args=[self.object.pk])


class LeadershipDesktopUpdateView(LeadershipRequiredMixin, DashboardFormMixin, UpdateView):
    leadership_permission = ("desktops", "update")
    model = VirtualMachine
    form_class = VirtualMachineForm
    page_subtitle = (
        "Update the name, assigned worker, profile, and office network. "
        "Premium bandwidth and Mbps stay with the superadmin."
    )
    cancel_url_name = "view_dashboards:lead_desktop_list"

    def get_queryset(self):
        return leadership_desktops(self.request.user)

    def get_form_kwargs(self):
        kwargs = super(LeadershipDesktopUpdateView, self).get_form_kwargs()
        kwargs["leadership"] = self.leadership
        # Network assign is allowed with desktops.update; bandwidth stays locked via networking.update.
        kwargs["allow_network_move"] = True
        return kwargs

    def get_context_data(self, **kwargs):
        context = super(LeadershipDesktopUpdateView, self).get_context_data(**kwargs)
        context["page_title"] = "Edit desktop"
        context["main_nav"] = "desktops"
        context["cancel_url"] = reverse("view_dashboards:lead_desktop_detail", args=[self.object.pk])
        context["profile_networks"] = {
            str(pk): str(network_id or "")
            for pk, network_id in VMProfile.objects.values_list("pk", "office_network_id")
        }
        return context

    def form_valid(self, form):
        previous = VirtualMachine.objects.select_related("user", "current_profile", "leadership").get(pk=self.object.pk)
        vm = form.save(commit=False)
        vm.leadership = self.leadership
        renamed_in_alibaba = False
        migrated_network = None
        target_network = form.cleaned_data.get("office_network") if "office_network" in form.cleaned_data else None
        previous_network_id = previous.directory_id or ""
        target_network_id = target_network.directory_id if target_network is not None else previous_network_id

        if previous.name != vm.name and vm.vm_id:
            try:
                rename_desktop(vm.vm_id, vm.name, vm.region or None)
            except AlibabaApiError as exc:
                log_desktop(self.request, vm, "API Error", details=str(exc))
                form.add_error("name", "Alibaba could not rename this computer: {}".format(exc))
                return self.form_invalid(form)
            renamed_in_alibaba = True

        assigned_in_alibaba = False
        if previous.user_id != vm.user_id and vm.vm_id:
            end_user_id = ""
            if vm.user_id:
                profile = Profile.objects.filter(user_id=vm.user_id).first()
                end_user_id = profile.eds_end_user_id if profile else ""
                if not end_user_id:
                    form.add_error("user", "This user has no Wuying username. Ask the administrator to add one.")
                    return self.form_invalid(form)
            try:
                assign_desktop_user(vm.vm_id, end_user_id, vm.region or None)
            except AlibabaApiError as exc:
                log_desktop(self.request, vm, "API Error", details=str(exc))
                form.add_error(None, "Alibaba could not change the user: {} The computer must be Running.".format(exc))
                return self.form_invalid(form)
            assigned_in_alibaba = True

        if (
            vm.vm_id
            and target_network is not None
            and previous_network_id != target_network_id
        ):
            allowed = leadership_office_network_queryset(
                self.leadership,
                include_directory_id=previous_network_id or None,
            )
            if not allowed.filter(pk=target_network.pk).exists():
                form.add_error(
                    "office_network",
                    "That office network is outside your selected regions.",
                )
                return self.form_invalid(form)
            try:
                migrate_desktop_to_network(vm, target_network)
            except AlibabaApiError as exc:
                log_desktop(self.request, vm, "API Error", details=str(exc))
                form.add_error("office_network", "Alibaba could not move this computer: {}".format(exc))
                return self.form_invalid(form)
            migrated_network = target_network
            vm.directory_id = target_network.directory_id
            vm.region = target_network.region.region_id

        vm.modified_by = self.request.user
        vm.save()
        self.object = vm

        if migrated_network is not None:
            action = "Update"
            old_value = previous_network_id
            new_value = target_network_id
            details = "Moved desktop to office network {}".format(migrated_network)
        elif previous.user_id != vm.user_id:
            action = "Assign" if vm.user_id else "Unassign"
            old_value = str(previous.user or "")
            new_value = str(vm.user or "")
            details = "Changed assigned user"
        elif previous.name != vm.name:
            action = "Update"
            old_value = previous.name or ""
            new_value = vm.name or ""
            details = "Renamed desktop in Alibaba" if renamed_in_alibaba else "Renamed desktop"
        elif previous.current_profile_id != vm.current_profile_id:
            action = "Update"
            old_value = ""
            new_value = ""
            details = "Updated desktop assignment"
        else:
            action = "Update"
            old_value = ""
            new_value = ""
            details = "Updated desktop"

        log_desktop(self.request, vm, action, old_value, new_value, details)
        if migrated_network is not None:
            messages.success(
                self.request,
                "Desktop assigned to {}. Bandwidth for that network stays as set by the superadmin.".format(
                    migrated_network
                ),
            )
        elif assigned_in_alibaba and vm.user_id:
            messages.success(
                self.request,
                "Desktop assigned to {} in Alibaba. They will see it after signing in.".format(vm.user),
            )
        elif assigned_in_alibaba:
            messages.success(self.request, "Desktop unassigned in Alibaba.")
        elif renamed_in_alibaba:
            messages.success(self.request, "Desktop renamed in Alibaba. Sync will keep this name.")
        else:
            messages.success(self.request, "Desktop updated.")
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse("view_dashboards:lead_desktop_detail", args=[self.object.pk])


class LeadershipDesktopDeleteView(LeadershipRequiredMixin, DashboardMixin, DeleteView):
    leadership_permission = ("desktops", "delete")
    model = VirtualMachine
    template_name = "view_dashboards/_group_dashboard/leadership/desktop_delete.html"
    context_object_name = "desktop"
    success_url = reverse_lazy("view_dashboards:lead_desktop_list")

    def get_queryset(self):
        return leadership_desktops(self.request.user)

    def get_context_data(self, **kwargs):
        context = super(LeadershipDesktopDeleteView, self).get_context_data(**kwargs)
        context["page_title"] = "Delete desktop"
        context["main_nav"] = "desktops"
        return context

    def form_valid(self, form):
        vm = self.object
        removed_from_cloud = bool(vm.vm_id)
        if vm.vm_id:
            try:
                delete_cloud_desktop(vm.vm_id, vm.region or None)
                mark_desktop_released(vm.vm_id)
            except AlibabaApiError as exc:
                code = (exc.code or "").lower()
                message = str(exc).lower()
                missing = "notfound" in code or "not found" in message or "not exist" in message
                if not missing:
                    vm.status_detail = str(exc)[:255]
                    vm.save(update_fields=["status_detail", "modified"])
                    log_desktop(self.request, vm, "API Error", details=str(exc))
                    messages.error(self.request, str(exc))
                    return HttpResponseRedirect(reverse("view_dashboards:lead_desktop_detail", args=[vm.pk]))
                mark_desktop_released(vm.vm_id)
                removed_from_cloud = False
        if removed_from_cloud:
            details = "Released the computer on Alibaba and removed it from the dashboard."
            messages.success(self.request, "Desktop removed from Alibaba and this dashboard.")
        else:
            details = "Removed the dashboard record."
            messages.success(self.request, "Desktop removed from this dashboard.")
        log_desktop(
            self.request,
            vm,
            "Delete",
            old_value=spec_summary(vm.desktop_type, vm.system_disk, vm.data_disk),
            details=details,
        )
        clear_desktop_speed_caches()
        return super(LeadershipDesktopDeleteView, self).form_valid(form)


class LeadershipDesktopConnectView(LeadershipRequiredMixin, DashboardMixin, View):
    """Download a connection ticket for one of this leadership's computers."""

    leadership_permission = ("desktops", "view")

    def post(self, request, pk):
        vm = get_object_or_404(leadership_desktops(request.user).select_related("user"), pk=pk)
        detail_url = reverse("view_dashboards:lead_desktop_detail", args=[pk])
        try:
            ticket = connection_ticket(vm)
        except AlibabaApiError as exc:
            write_log(request, vm, "API Error", str(exc))
            messages.error(request, str(exc))
            return HttpResponseRedirect(detail_url)

        try:
            content = base64.b64decode(ticket, validate=True)
        except (ValueError, TypeError):
            content = ticket.encode("utf-8")
        filename = "{}.ica".format(vm.vm_id or "desktop")
        response = HttpResponse(content, content_type="application/octet-stream")
        response["Content-Disposition"] = 'attachment; filename="{}"'.format(filename)
        write_log(request, vm, "Connect", "Downloaded connection ticket")
        return response


class LeadershipDesktopPowerView(LeadershipRequiredMixin, DashboardMixin, View):
    leadership_permission = ("desktops", "update")

    def post(self, request, pk, action):
        spec = POWER_ACTIONS.get(action)
        vm = get_object_or_404(leadership_desktops(request.user), pk=pk)
        detail_url = reverse("view_dashboards:lead_desktop_detail", args=[pk])
        wants_json = "application/json" in (request.headers.get("Accept") or "")

        def fail(message, status=400):
            if wants_json:
                return JsonResponse({"ok": False, "detail": message}, status=status)
            messages.error(request, message)
            return HttpResponseRedirect(detail_url)

        def info(message):
            if wants_json:
                return JsonResponse({"ok": True, "detail": message})
            messages.info(request, message)
            return HttpResponseRedirect(detail_url)

        def ok(message):
            if wants_json:
                return JsonResponse({"ok": True, "detail": message})
            messages.success(request, message)
            return HttpResponseRedirect(detail_url)

        if spec is None:
            return fail("Unknown desktop action.")
        try:
            refresh_desktop(vm)
        except AlibabaApiError:
            pass
        if action == "stop" and vm.status == "Stopped":
            return info("This computer is already stopped.")
        if action == "start" and vm.status == "Running":
            return info("This computer is already running.")
        if vm.status in ("Upgrading", "Updating"):
            return info(
                vm.status_detail or "This computer is still updating. Wait until that finishes, then try again."
            )
        try:
            operate_desktop(request, vm, *spec)
        except AlibabaApiError as exc:
            if action == "stop" and "not running" in str(exc).lower():
                vm.status = "Stopped"
                vm.save(update_fields=["status", "modified"])
                return info("Alibaba already has this computer stopped. The status is updated.")
            return fail(str(exc), status=502)
        clear_desktop_speed_caches()
        return ok("{} requested.".format(spec[0]))


class LeadershipDesktopProgressView(LeadershipRequiredMixin, View):
    leadership_permission = ("desktops", "view")

    def get(self, request, *args, **kwargs):
        try:
            apply_due_scheduled_stops()
        except Exception:
            pass
        owned = leadership_desktops(request.user)
        busy = owned.filter(status__in=BUSY_STATUSES, vm_id__gt="").exists()
        if busy:
            try:
                for desktop in describe_desktops():
                    apply_desktop(desktop)
            except AlibabaApiError as exc:
                return JsonResponse({"detail": str(exc)}, status=502)
        rows = []
        for vm in owned:
            due = vm.scheduled_stop_at
            rows.append({
                "id": vm.pk,
                "status": vm.status,
                "label": vm.get_status_display(),
                "detail": vm.status_detail,
                "busy": vm.status in BUSY_STATUSES,
                "scheduled_stop_at": due.isoformat() if due else "",
            })
        return JsonResponse({
            "desktops": rows,
            "waiting_stop": owned.filter(scheduled_stop_at__isnull=False).exists(),
        })