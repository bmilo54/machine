"""Superadmin desktop, network, region, profile, and monitoring views."""
import base64
import logging
from datetime import timedelta

from django.contrib import messages
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.generic import DetailView, ListView, View
from django.views.generic.base import RedirectView, TemplateView
from django.views.generic.edit import CreateView, DeleteView, FormView, UpdateView

from apps.profiles.models import Profile
from apps.virtuals.choices import DESKTOP_TYPE_SPECS, desktop_type_label, spec_summary
from apps.virtuals.models import ActivityLog, CloudRegion, OfficeNetwork, VMProfile, VirtualMachine
from core.mixins import DashboardMixin, GroupRequiredMixin, MonitoringAccessMixin
from view_api.views import (
    AlibabaApiError,
    ACCESS_KEY_ID,
    ACCESS_KEY_SECRET,
    BUSY_STATUSES,
    apply_desktop,
    apply_due_scheduled_stops,
    assign_desktop_user,
    bandwidth_state,
    cancel_scheduled_desktop_stop,
    connection_ticket,
    create_cloud_desktop,
    create_simple_office_site,
    default_network,
    delete_cloud_desktop,
    describe_desktops,
    describe_policy,
    describe_policy_groups,
    desktop_auth_code,
    desktop_policy_id_from,
    enabled_networks,
    fetch_desktop,
    in_region,
    lock_browser_secure_dns,
    mark_desktop_released,
    migrate_desktop_to_network,
    modify_desktop_spec,
    monitor_ticket,
    operate_desktop,
    policy_is_shared,
    refresh_desktop,
    rename_desktop,
    save_desktop_websites,
    set_office_bandwidth,
    set_website_access,
    sync_region,
    sync_region_list,
    website_access,
    write_log,
)
from view_dashboards.desktops.forms import (
    DesktopCreateForm,
    DesktopSpecForm,
    DesktopWebsiteForm,
    OfficeNetworkCreateForm,
    OfficeNetworkForm,
    OfficeNetworkMigrateForm,
    RegionPolicyForm,
    RegionSelectForm,
    VMProfileForm,
    VirtualMachineForm,
    WebsiteRuleFormSet,
    display_websites,
    expand_websites,
    website_domains,
)
from view_dashboards.helpers import (
    COST_REPORT_CACHE,
    DESKTOP_SYNC_CACHE,
    DESKTOP_SYNC_SECONDS,
    MONITOR_MATRIX_MAX,
    POWER_ACTIONS,
    WEB_SDK_CONTAINER,
    WEB_SDK_SCRIPT,
    DashboardFormMixin,
    apply_profile_defaults,
    clear_desktop_speed_caches,
    ensure_desktop_types,
    log_desktop,
    monitoring_hub_url_for,
    network_banner,
    network_type_map,
    quote_desktop,
    region_names,
    sync_desktops_if_stale,
    web_sdk_installed,
)

class DesktopListView(GroupRequiredMixin, DashboardMixin, ListView):
    group_required = ['superadmin']
    model = VirtualMachine
    template_name = "view_dashboards/_group_dashboard/superadmin/desktop_list.html"
    context_object_name = "desktops"
    paginate_by = 20

    def get_queryset(self):
        return VirtualMachine.objects.select_related("user__profile", "current_profile").order_by("-created")

    def get(self, request, *args, **kwargs):
        try:
            apply_due_scheduled_stops()
        except Exception:
            pass
        try:
            sync_desktops_if_stale()
        except AlibabaApiError:
            pass
        return super(DesktopListView, self).get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(DesktopListView, self).get_context_data(**kwargs)
        context["page_title"] = "Desktops"
        context["selected_page"] = "desktops"
        context["main_nav"] = "desktops"
        context["busy_statuses"] = BUSY_STATUSES
        ensure_desktop_types()
        names = region_names()
        networks = {network.directory_id: network for network in OfficeNetwork.objects.select_related("region")}
        monthly_total = 0
        for desktop in context["desktops"]:
            desktop.refresh_from_db()
            desktop.price = quote_desktop(desktop)
            desktop.region_label = names.get(desktop.region) or desktop.region
            network = networks.get(desktop.directory_id)
            desktop.network_label = network.display_name if network else ""
            if desktop.price:
                monthly_total += desktop.price["monthly"]
        context["monthly_total"] = monthly_total
        context["network_banner"] = network_banner(enabled_networks())
        return context


class DesktopDetailView(GroupRequiredMixin, DashboardMixin, DetailView):
    group_required = ['superadmin']
    model = VirtualMachine
    template_name = "view_dashboards/_group_dashboard/superadmin/desktop_detail.html"
    context_object_name = "desktop"

    def get_queryset(self):
        return VirtualMachine.objects.select_related("user", "current_profile")

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.vm_id:
            try:
                refreshed = refresh_desktop(self.object)
            except AlibabaApiError as exc:
                messages.warning(request, "Could not refresh the status from Alibaba: {}".format(exc))
            else:
                if refreshed is None:
                    messages.info(request, "This computer was released on Alibaba, so it has been removed from the dashboard.")
                    return HttpResponseRedirect(reverse("view_dashboards:desktop_list"))
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super(DesktopDetailView, self).get_context_data(**kwargs)
        context["page_title"] = self.object.name or "Desktop"
        ensure_desktop_types()
        self.object.refresh_from_db()
        context["desktop_price"] = quote_desktop(self.object)
        context["desktop_busy"] = self.object.status in BUSY_STATUSES
        context["selected_page"] = "desktops"
        context["main_nav"] = "desktops"
        context["activity_logs"] = self.object.activity_logs.select_related("actor").order_by("-created")[:30]
        office = OfficeNetwork.objects.select_related("region").filter(directory_id=self.object.directory_id).first()
        context["office_network"] = office
        context["region_label"] = region_names().get(self.object.region) or self.object.region
        network = {}
        if office is not None:
            try:
                network = bandwidth_state(office)
            except AlibabaApiError:
                network = {}
        context["bandwidth_label"] = network.get("label") or ""
        context["network_updating"] = bool(network.get("updating"))
        context["network_status"] = network.get("status") or "Updating"
        return context


class DesktopCreateView(GroupRequiredMixin, DashboardFormMixin, CreateView):
    group_required = ['superadmin']
    model = VirtualMachine
    form_class = DesktopCreateForm
    page_subtitle = 'Purchases a Windows 11 Pro computer in the office network you pick. Alibaba bills it pay-as-you-go.'
    cancel_url_name = 'view_dashboards:desktop_list'

    def get_context_data(self, **kwargs):
        context = super(DesktopCreateView, self).get_context_data(**kwargs)
        context['page_title'] = 'Create virtual machine'
        context['main_nav'] = 'desktops'
        context['submit_label'] = 'Create virtual machine'
        context['page_subtitle'] = (
            'Purchases a Windows 11 Pro computer in the office network you pick, with that region\'s recording policy. '
            'Alibaba bills it pay-as-you-go.'
        )
        context['profile_networks'] = {
            str(pk): str(network_id or "")
            for pk, network_id in VMProfile.objects.values_list("pk", "office_network_id")
        }
        return context

    def form_valid(self, form):
        vm = form.save(commit=False)
        end_user_id = ""
        if vm.user_id:
            profile = Profile.objects.filter(user_id=vm.user_id).first()
            if profile and profile.eds_end_user_id:
                end_user_id = profile.eds_end_user_id
        try:
            created = create_cloud_desktop(
                vm.name,
                vm.current_profile,
                end_user_id,
                form.cleaned_data.get("office_network"),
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
            'Alibaba is creating this Windows 11 Pro desktop. This page updates the status on its own.',
        )
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse('view_dashboards:desktop_detail', args=[self.object.pk])


class DesktopUpdateView(GroupRequiredMixin, DashboardFormMixin, UpdateView):
    group_required = ['superadmin']
    model = VirtualMachine
    form_class = VirtualMachineForm
    page_subtitle = 'Update the user, leadership owner, and office network. Specs stay on the Specifications page.'
    cancel_url_name = 'view_dashboards:desktop_list'

    def get_context_data(self, **kwargs):
        context = super(DesktopUpdateView, self).get_context_data(**kwargs)
        context['page_title'] = 'Edit desktop'
        context['main_nav'] = 'desktops'
        context['cancel_url'] = reverse('view_dashboards:desktop_detail', args=[self.object.pk])
        return context

    def form_valid(self, form):
        previous = VirtualMachine.objects.select_related('user', 'current_profile', 'leadership').get(pk=self.object.pk)
        vm = form.save(commit=False)
        renamed_in_alibaba = False
        migrated_network = None
        target_network = form.cleaned_data.get("office_network")
        previous_network_id = previous.directory_id or ""
        target_network_id = target_network.directory_id if target_network is not None else previous_network_id

        if previous.name != vm.name and vm.vm_id:
            try:
                rename_desktop(vm.vm_id, vm.name, vm.region or None)
            except AlibabaApiError as exc:
                log_desktop(self.request, vm, "API Error", details=str(exc))
                form.add_error('name', 'Alibaba could not rename this computer: {}'.format(exc))
                return self.form_invalid(form)
            renamed_in_alibaba = True

        assigned_in_alibaba = False
        if previous.user_id != vm.user_id and vm.vm_id:
            end_user_id = ''
            if vm.user_id:
                profile = Profile.objects.filter(user_id=vm.user_id).first()
                end_user_id = profile.eds_end_user_id if profile else ''
                if not end_user_id:
                    form.add_error('user', 'This user is not ready to use a computer yet.')
                    return self.form_invalid(form)
            try:
                assign_desktop_user(vm.vm_id, end_user_id, vm.region or None)
            except AlibabaApiError as exc:
                log_desktop(self.request, vm, "API Error", details=str(exc))
                form.add_error(None, 'Alibaba could not change the user: {} The computer must be Running.'.format(exc))
                return self.form_invalid(form)
            assigned_in_alibaba = True

        if vm.vm_id and target_network is not None and previous_network_id != target_network_id:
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
            action = 'Assign' if vm.user_id else 'Unassign'
            old_value = str(previous.user or '')
            new_value = str(vm.user or '')
            details = 'Changed assigned user'
        elif previous.name != vm.name:
            action = "Update"
            old_value = previous.name or ''
            new_value = vm.name or ''
            details = 'Renamed desktop in Alibaba' if renamed_in_alibaba else 'Renamed desktop'
        elif previous.current_profile_id != vm.current_profile_id or previous.leadership_id != vm.leadership_id:
            action = "Update"
            old_value = ''
            new_value = ''
            details = 'Updated desktop assignment'
        else:
            action = "Update"
            old_value = ''
            new_value = ''
            details = 'Updated desktop'

        log_desktop(self.request, vm, action, old_value, new_value, details)
        if migrated_network is not None:
            messages.success(
                self.request,
                "Desktop moved to {}. It now uses that office network's bandwidth.".format(migrated_network),
            )
        elif assigned_in_alibaba and vm.user_id:
            messages.success(self.request, 'Desktop assigned to {} in Alibaba. They will see it after signing in.'.format(vm.user))
        elif assigned_in_alibaba:
            messages.success(self.request, 'Desktop unassigned in Alibaba.')
        elif renamed_in_alibaba:
            messages.success(self.request, 'Desktop renamed in Alibaba. Sync will keep this name.')
        else:
            messages.success(self.request, 'Desktop updated.')
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse('view_dashboards:desktop_detail', args=[self.object.pk])


class OfficeNetworkListView(GroupRequiredMixin, DashboardMixin, TemplateView):
    group_required = ['superadmin']
    template_name = "view_dashboards/_group_dashboard/superadmin/network_list.html"

    def get_context_data(self, **kwargs):
        context = super(OfficeNetworkListView, self).get_context_data(**kwargs)
        networks = enabled_networks()
        rows = []
        for network in networks:
            computers = (
                VirtualMachine.objects.exclude(vm_id="")
                .exclude(vm_id__isnull=True)
                .filter(directory_id=network.directory_id)
                .count()
            )
            try:
                bandwidth = bandwidth_state(network)
                bandwidth_error = ""
            except AlibabaApiError as exc:
                bandwidth = {"mode": "basic", "mbps": 10, "charge": "PayByTraffic", "label": "Unknown"}
                bandwidth_error = str(exc)
            rows.append({
                "network": network,
                "computers": computers,
                "bandwidth": bandwidth,
                "bandwidth_error": bandwidth_error,
            })
        context["page_title"] = "Network"
        context["main_nav"] = "network"
        context["selected_page"] = "network"
        context["network_rows"] = rows
        context["page_subtitle"] = "Office networks, bandwidth plans, and which computers share each plan."
        return context


class OfficeNetworkCreateView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ['superadmin']
    form_class = OfficeNetworkCreateForm
    cancel_url_name = "view_dashboards:office_network"
    page_subtitle = "Creates a convenience office network in the region you pick. Set bandwidth after it is ready."

    def get_context_data(self, **kwargs):
        context = super(OfficeNetworkCreateView, self).get_context_data(**kwargs)
        context["page_title"] = "Create office network"
        context["main_nav"] = "network"
        context["submit_label"] = "Create office network"
        return context

    def form_valid(self, form):
        region = form.cleaned_data["region"]
        try:
            network = create_simple_office_site(
                region,
                form.cleaned_data["name"],
                cidr_block=form.cleaned_data.get("cidr_block") or "",
                vpc_type=form.cleaned_data.get("vpc_type") or "standard",
                enable_internet=bool(form.cleaned_data.get("enable_internet")),
            )
        except AlibabaApiError as exc:
            log_desktop(
                self.request,
                None,
                "API Error",
                details=str(exc),
                desktop_name="Office network create",
                region=region.region_id,
            )
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        log_desktop(
            self.request,
            None,
            "Create",
            new_value=network.directory_id,
            details="Created office network {}".format(network),
            desktop_name="Office network {}".format(network.display_name),
            region=region.region_id,
        )
        messages.success(
            self.request,
            "Created {}. Set bandwidth here, then assign computers when you create or edit them.".format(network),
        )
        return HttpResponseRedirect(reverse("view_dashboards:office_network_detail", args=[network.pk]))


class OfficeNetworkView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ['superadmin']
    form_class = OfficeNetworkForm
    cancel_url_name = 'view_dashboards:office_network'
    template_name = "view_dashboards/_group_dashboard/superadmin/network_detail.html"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated or not request.user.groups.filter(name__in=self.group_required).exists():
            raise PermissionDenied
        self.networks = enabled_networks()
        pk = kwargs.get("pk")
        if pk is None:
            return HttpResponseRedirect(reverse("view_dashboards:office_network"))
        self.network = get_object_or_404(OfficeNetwork.objects.select_related("region"), pk=pk, region__enabled=True)
        try:
            self.bandwidth = bandwidth_state(self.network)
            self.bandwidth_error = ""
        except AlibabaApiError as exc:
            self.bandwidth = {"mode": "basic", "mbps": 10, "charge": "PayByTraffic", "label": "No premium"}
            self.bandwidth_error = str(exc)
        self.network_desktops = list(
            VirtualMachine.objects.exclude(vm_id="")
            .exclude(vm_id__isnull=True)
            .filter(directory_id=self.network.directory_id)
            .select_related("user")
            .order_by("name", "id")
        )
        return super(OfficeNetworkView, self).dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super(OfficeNetworkView, self).get_form_kwargs()
        kwargs["bandwidth"] = self.bandwidth
        return kwargs

    def get_context_data(self, **kwargs):
        context = super(OfficeNetworkView, self).get_context_data(**kwargs)
        context["page_title"] = self.network.display_name
        context["main_nav"] = "network"
        context["submit_label"] = "Save bandwidth"
        context["page_subtitle"] = "{} · {}".format(self.network.region, self.network.directory_id)
        sharing = len(self.network_desktops)
        peak = self.bandwidth.get("mbps") or 10
        context["network_choices"] = [
            {
                "label": network.display_name,
                "region": str(network.region),
                "url": reverse("view_dashboards:office_network_detail", args=[network.pk]),
                "active": network.pk == self.network.pk,
            }
            for network in self.networks
        ]
        context["network_info"] = {
            "name": self.network.display_name,
            "region": str(self.network.region),
            "directory_id": self.network.directory_id,
            "label": self.bandwidth["label"],
            "premium": self.bandwidth.get("mode") == "premium",
            "computers": sharing,
            "peak": peak,
            "half": round(peak / 2, 1),
            "status": self.network.status or "",
        }
        context["network"] = self.network
        context["network_desktops"] = self.network_desktops
        migrate_form = kwargs.get("migrate_form") or OfficeNetworkMigrateForm(source_network=self.network)
        context["migrate_form"] = migrate_form
        selected = []
        if migrate_form.is_bound:
            selected = [str(pk) for pk in (migrate_form.data.getlist("desktops") or [])]
        context["migrate_selected_ids"] = selected
        context["can_migrate"] = bool(self.network_desktops) and len(self.networks) > 1
        if self.bandwidth.get("updating"):
            context["form_locked"] = True
            context["page_subtitle"] = "Updating on Alibaba. Wait until the bar finishes before saving again."
            context["update_progress"] = {
                "title": "Updating network",
                "label": self.bandwidth.get("status") or "Updating",
                "detail": "Every computer in this office network uses this plan. Wait until the bar finishes before saving again.",
                "poll_url": reverse("view_dashboards:office_network_progress", args=[self.network.pk]),
                "poll_mode": "network",
            }
        return context

    def get(self, request, *args, **kwargs):
        if self.bandwidth_error:
            messages.warning(request, "Could not read the current bandwidth from Alibaba: {}".format(self.bandwidth_error))
        return super(OfficeNetworkView, self).get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.POST.get("form_name") == "migrate":
            migrate_form = OfficeNetworkMigrateForm(request.POST, source_network=self.network)
            if not migrate_form.is_valid():
                return self.render_to_response(self.get_context_data(migrate_form=migrate_form, form=self.get_form()))
            target = migrate_form.cleaned_data["target_network"]
            moved = 0
            errors = []
            for vm in migrate_form.cleaned_data["desktops"]:
                try:
                    migrate_desktop_to_network(vm, target)
                except AlibabaApiError as exc:
                    log_desktop(request, vm, "API Error", details=str(exc))
                    errors.append("{}: {}".format(vm.name or vm.vm_id, exc))
                else:
                    moved += 1
                    log_desktop(
                        request,
                        vm,
                        "Update",
                        old_value=self.network.directory_id,
                        new_value=target.directory_id,
                        details="Moved desktop to office network {}".format(target),
                    )
            if moved:
                messages.success(request, "Moved {} computer(s) to {}.".format(moved, target))
            for error in errors[:5]:
                messages.error(request, error)
            return HttpResponseRedirect(reverse("view_dashboards:office_network_detail", args=[self.network.pk]))
        return super(OfficeNetworkView, self).post(request, *args, **kwargs)

    def form_valid(self, form):
        old_label = self.bandwidth["label"]
        try:
            new_label = set_office_bandwidth(
                self.network,
                form.cleaned_data["bandwidth_mode"],
                form.cleaned_data["bandwidth_mbps"],
                form.cleaned_data["internet_charge_type"],
            )
        except AlibabaApiError as exc:
            log_desktop(
                self.request, None, "API Error", details=str(exc),
                desktop_name="Office network {}".format(self.network),
                region=self.network.region.region_id,
            )
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        log_desktop(
            self.request,
            None,
            "Update",
            old_value=old_label,
            new_value=new_label,
            details="Changed the office network bandwidth. Every computer in it uses it.",
            desktop_name="Office network {}".format(self.network),
            region=self.network.region.region_id,
        )
        messages.success(self.request, "Network is now {}. The progress bar stays until Alibaba finishes the update.".format(new_label))
        return HttpResponseRedirect(reverse("view_dashboards:office_network_detail", args=[self.network.pk]))


class OfficeNetworkProgressView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def get(self, request, *args, **kwargs):
        network = get_object_or_404(OfficeNetwork.objects.select_related("region"), pk=kwargs["pk"])
        try:
            state = bandwidth_state(network, clear_settled=True)
        except AlibabaApiError as exc:
            return JsonResponse({"detail": str(exc)}, status=502)
        return JsonResponse({
            "updating": bool(state.get("updating")),
            "label": state.get("status") or "Updating",
            "text": state.get("label") or "",
        })


class RegionListView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ['superadmin']
    form_class = RegionSelectForm
    template_name = 'view_dashboards/_group_dashboard/superadmin/region_list.html'
    cancel_url_name = 'view_dashboards:dashboard'

    def get(self, request, *args, **kwargs):
        if CloudRegion.objects.count() < 2:
            try:
                sync_region_list()
            except AlibabaApiError as exc:
                messages.warning(request, "Could not load the region list from Alibaba: {}".format(exc))
        return super(RegionListView, self).get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(RegionListView, self).get_context_data(**kwargs)
        context['page_title'] = 'Regions'
        context['main_nav'] = 'regions'
        rows = []
        for region in CloudRegion.objects.filter(enabled=True).order_by('name', 'region_id'):
            networks = list(region.office_networks.exclude(status='Missing').order_by('name', 'directory_id'))
            rows.append({
                'region': region,
                'networks': networks,
                'leaderships': list(region.leaderships.select_related('user').order_by('display_name', 'user__username')),
                'computers': VirtualMachine.objects.filter(region=region.region_id).exclude(vm_id='').count(),
                'profiles': VMProfile.objects.filter(office_network__region=region).count(),
            })
        context['enabled_rows'] = rows
        return context

    def form_valid(self, form):
        chosen = list(form.cleaned_data['regions'])
        before = set(CloudRegion.objects.filter(enabled=True).values_list('region_id', flat=True))
        CloudRegion.objects.exclude(pk__in=[region.pk for region in chosen]).update(enabled=False)
        failed = []
        for region in chosen:
            if not region.enabled:
                region.enabled = True
                region.save(update_fields=['enabled', 'modified'])
            try:
                sync_region(region)
            except AlibabaApiError as exc:
                failed.append('{}: {}'.format(region, exc))
        after = sorted(region.region_id for region in chosen)
        if set(after) != before:
            log_desktop(
                self.request, None, 'Update',
                old_value=', '.join(sorted(before)),
                new_value=', '.join(after),
                details='Changed the regions in use.',
                desktop_name='Regions',
            )
        if failed:
            messages.warning(self.request, 'Some regions could not be loaded from Alibaba. {}'.format(' '.join(failed)))
        else:
            messages.success(self.request, 'Regions saved. Office networks and desktop types are loaded from Alibaba.')
        return HttpResponseRedirect(reverse('view_dashboards:region_list'))


class RegionSyncView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def post(self, request, *args, **kwargs):
        failed = []
        try:
            sync_region_list()
        except AlibabaApiError as exc:
            failed.append('Region list: {}'.format(exc))
        for region in CloudRegion.objects.filter(enabled=True):
            try:
                sync_region(region)
            except AlibabaApiError as exc:
                failed.append('{}: {}'.format(region, exc))
        if failed:
            messages.warning(request, 'Some regions could not be loaded from Alibaba. {}'.format(' '.join(failed)))
        else:
            messages.success(request, 'Reloaded office networks and desktop types from Alibaba.')
        return HttpResponseRedirect(reverse('view_dashboards:region_list'))


class DesktopWebsiteView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ['superadmin']
    form_class = DesktopWebsiteForm
    cancel_url_name = 'view_dashboards:desktop_list'

    def dispatch(self, request, *args, **kwargs):
        self.desktop = get_object_or_404(VirtualMachine, pk=kwargs['pk'])
        self.current_access = {"mode": "off", "domains": [], "editable": False, "name": ""}
        self.shared_policy = True
        self._websites_loaded = False
        return super(DesktopWebsiteView, self).dispatch(request, *args, **kwargs)

    def _load_websites(self):
        if self._websites_loaded:
            return
        self._websites_loaded = True
        if not self.desktop.vm_id:
            return
        try:
            cloud = fetch_desktop(self.desktop)
            policy_id = desktop_policy_id_from(cloud)
            with in_region(self.desktop.region):
                policy = describe_policy(policy_id)
            self.current_access = website_access(policy)
            self.shared_policy = policy_is_shared(self.desktop, policy_id, policy)
        except AlibabaApiError as exc:
            messages.warning(self.request, "Could not load this computer's websites: {}".format(exc))

    def get_website_formset(self):
        initial = [{"domain": domain} for domain in display_websites(self.current_access["domains"])]
        if self.request.method == "POST":
            return WebsiteRuleFormSet(self.request.POST, prefix="websites")
        return WebsiteRuleFormSet(initial=initial, prefix="websites")

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        formset = self.get_website_formset()
        self.website_formset = formset
        if form.is_valid() and formset.is_valid() and self._apply_website_domains(form, formset):
            return self.form_valid(form)
        return self.render_to_response(self.get_context_data(form=form, website_formset=formset))

    def _apply_website_domains(self, form, formset):
        mode = form.cleaned_data.get("website_mode") or "off"
        domains = website_domains(formset)
        if domains is None:
            return False
        if mode == "off":
            form.cleaned_data["websites"] = []
            return True
        if not domains:
            form.add_error("website_mode", "Add at least one domain, or choose no restriction.")
            return False
        form.cleaned_data["websites"] = domains
        return True

    def get_form_kwargs(self):
        self._load_websites()
        kwargs = super(DesktopWebsiteView, self).get_form_kwargs()
        if not self.request.POST:
            kwargs["initial"] = {"website_mode": self.current_access["mode"]}
        return kwargs

    def get_context_data(self, **kwargs):
        context = super(DesktopWebsiteView, self).get_context_data(**kwargs)
        if "website_formset" not in context:
            context["website_formset"] = getattr(self, "website_formset", None) or self.get_website_formset()
        context["page_title"] = "Websites for {}".format(self.desktop.name or "this computer")
        context["main_nav"] = "desktops"
        context["submit_label"] = "Save websites"
        context["cancel_url"] = reverse("view_dashboards:desktop_detail", args=[self.desktop.pk])
        if self.shared_policy:
            context["page_subtitle"] = (
                "This computer still uses the shared list. Saving copies it and applies the change only here. "
                "Other computers stay as they are."
            )
        else:
            context["page_subtitle"] = (
                "This computer already has its own list. Saving changes only this computer."
            )
        return context

    def form_valid(self, form):
        if not self.desktop.vm_id:
            form.add_error(None, "Save an Alibaba desktop ID before setting websites.")
            return self.form_invalid(form)
        mode = form.cleaned_data["website_mode"]
        domains = form.cleaned_data["websites"]
        if mode == self.current_access["mode"] and domains == expand_websites(self.current_access["domains"]):
            messages.info(self.request, "No change to this computer's websites.")
            return HttpResponseRedirect(reverse("view_dashboards:desktop_detail", args=[self.desktop.pk]))
        try:
            save_desktop_websites(self.desktop, mode, domains)
        except AlibabaApiError as exc:
            log_desktop(self.request, self.desktop, "API Error", details=str(exc))
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        log_desktop(
            self.request,
            self.desktop,
            "Update",
            old_value=self.current_access["mode"],
            new_value="{} {}".format(mode, ", ".join(domains)),
            details="Changed which websites this computer can open.",
        )
        messages.success(self.request, "Saved the website list for this computer only.")
        if mode != "off":
            detail_url = reverse("view_dashboards:desktop_detail", args=[self.desktop.pk])
            try:
                refresh_desktop(self.desktop)
            except AlibabaApiError:
                pass
            if self.desktop.status == "Running":
                try:
                    lock_browser_secure_dns(self.desktop)
                except AlibabaApiError as exc:
                    log_desktop(self.request, self.desktop, "API Error", details=str(exc))
                    messages.warning(
                        self.request,
                        "Website list saved, but Secure DNS could not be locked: {}. "
                        "Open the computer and use Lock Secure DNS.".format(exc),
                    )
                else:
                    log_desktop(
                        self.request,
                        self.desktop,
                        "Update",
                        details="Locked Chrome and Edge Secure DNS so website lists cannot be bypassed.",
                    )
                    messages.success(
                        self.request,
                        "Secure DNS is locked on this computer. Close Chrome and Edge once, then open them again.",
                    )
            else:
                messages.warning(
                    self.request,
                    "Website list saved. Start the computer, then use Lock Secure DNS so Chrome and Edge cannot bypass the list.",
                )
            return HttpResponseRedirect(detail_url)
        return HttpResponseRedirect(reverse("view_dashboards:desktop_detail", args=[self.desktop.pk]))


class DesktopSecureDnsView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def post(self, request, pk):
        vm = get_object_or_404(VirtualMachine, pk=pk)
        detail_url = reverse("view_dashboards:desktop_detail", args=[pk])
        wants_json = "application/json" in (request.headers.get("Accept") or "")

        def fail(message):
            if wants_json:
                return JsonResponse({"ok": False, "detail": message}, status=400)
            messages.error(request, message)
            return HttpResponseRedirect(detail_url)

        if not vm.vm_id:
            return fail("Save an Alibaba desktop ID before locking Secure DNS.")
        try:
            lock_browser_secure_dns(vm)
        except AlibabaApiError as exc:
            log_desktop(request, vm, "API Error", details=str(exc))
            return fail(str(exc))
        log_desktop(
            request,
            vm,
            "Update",
            details="Locked Chrome and Edge Secure DNS so website lists cannot be bypassed.",
        )
        message = "Secure DNS is locked on this computer. Close Chrome and Edge once, then open them again."
        if wants_json:
            return JsonResponse({"ok": True, "detail": message})
        messages.success(request, message)
        return HttpResponseRedirect(detail_url)


class DesktopScheduleStopView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def post(self, request, pk):
        vm = get_object_or_404(VirtualMachine, pk=pk)
        detail_url = reverse("view_dashboards:desktop_detail", args=[pk])
        wants_json = "application/json" in (request.headers.get("Accept") or "")

        def fail(message, status=400):
            if wants_json:
                return JsonResponse({"ok": False, "detail": message}, status=status)
            messages.error(request, message)
            return HttpResponseRedirect(detail_url)

        def ok(message):
            if wants_json:
                return JsonResponse({"ok": True, "detail": message})
            messages.success(request, message)
            return HttpResponseRedirect(detail_url)

        try:
            refresh_desktop(vm)
        except AlibabaApiError:
            pass
        if not vm.vm_id:
            return fail("Save an Alibaba desktop ID before stopping this computer.")
        if vm.status == "Stopped":
            return fail("This computer is already stopped.")
        if vm.status == "Stopping":
            return ok("This computer is already stopping.")
        if vm.status in ("Upgrading", "Updating"):
            return fail(
                vm.status_detail or "This computer is still updating. Wait until that finishes, then try again."
            )
        try:
            operate_desktop(request, vm, *POWER_ACTIONS["stop"])
        except AlibabaApiError as exc:
            if "not running" in str(exc).lower():
                vm.status = "Stopped"
                vm.scheduled_stop_at = None
                vm.save(update_fields=["status", "scheduled_stop_at", "modified"])
                clear_desktop_speed_caches()
                return ok("This computer was already stopped.")
            return fail(str(exc), status=502)
        clear_desktop_speed_caches()
        return ok("Force stop requested. This computer is turning off now.")


class DesktopCancelScheduledStopView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def post(self, request, pk):
        vm = get_object_or_404(VirtualMachine, pk=pk)
        detail_url = reverse("view_dashboards:desktop_detail", args=[pk])
        wants_json = "application/json" in (request.headers.get("Accept") or "")

        def respond(ok_flag, message):
            if wants_json:
                return JsonResponse({"ok": ok_flag, "detail": message}, status=200 if ok_flag else 400)
            if ok_flag:
                messages.success(request, message)
            else:
                messages.info(request, message)
            return HttpResponseRedirect(detail_url)

        if not cancel_scheduled_desktop_stop(vm):
            return respond(True, "No force stop was waiting on this computer.")
        clear_desktop_speed_caches()
        log_desktop(
            request,
            vm,
            "Update",
            details="Cancelled the scheduled force stop.",
        )
        return respond(True, "Cancelled the scheduled force stop.")


class RegionPolicyView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ['superadmin']
    form_class = RegionPolicyForm
    cancel_url_name = 'view_dashboards:region_list'

    def dispatch(self, request, *args, **kwargs):
        self.region = get_object_or_404(CloudRegion, pk=kwargs['pk'], enabled=True)
        return super(RegionPolicyView, self).dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super(RegionPolicyView, self).get_form_kwargs()
        self.current_access = {"mode": "off", "domains": [], "editable": False, "name": ""}
        try:
            with in_region(self.region.region_id):
                self.policies = describe_policy_groups()
                if self.region.policy_group_id:
                    self.current_access = website_access(describe_policy(self.region.policy_group_id))
        except AlibabaApiError as exc:
            self.policies = []
            messages.warning(self.request, 'Could not load the policies for {}: {}'.format(self.region, exc))
        if self.region.policy_group_id and self.region.policy_group_id not in dict(self.policies):
            self.policies.append((self.region.policy_group_id, self.region.policy_group_name or self.region.policy_group_id))
        kwargs['policies'] = self.policies
        if not self.request.POST:
            kwargs['initial'] = {
                'policy_group_id': self.region.policy_group_id,
                'website_mode': self.current_access['mode'],
            }
        return kwargs

    def get_website_formset(self):
        initial = [{"domain": domain} for domain in display_websites(self.current_access["domains"])]
        if self.request.method == "POST":
            return WebsiteRuleFormSet(self.request.POST, prefix="websites")
        return WebsiteRuleFormSet(initial=initial, prefix="websites")

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        formset = self.get_website_formset()
        self.website_formset = formset
        if form.is_valid() and formset.is_valid() and self._apply_website_domains(form, formset):
            return self.form_valid(form)
        return self.render_to_response(self.get_context_data(form=form, website_formset=formset))

    def _apply_website_domains(self, form, formset):
        mode = form.cleaned_data.get("website_mode") or "off"
        domains = website_domains(formset)
        if domains is None:
            return False
        if mode == "off":
            form.cleaned_data["websites"] = []
            return True
        if not domains:
            form.add_error("website_mode", "Add at least one domain, or choose no restriction.")
            return False
        form.cleaned_data["websites"] = domains
        return True

    def get_context_data(self, **kwargs):
        context = super(RegionPolicyView, self).get_context_data(**kwargs)
        if "website_formset" not in context:
            context["website_formset"] = getattr(self, "website_formset", None) or self.get_website_formset()
        context['page_title'] = 'Policy for {}'.format(self.region)
        context['main_nav'] = 'regions'
        context['submit_label'] = 'Save policy'
        context['page_subtitle'] = (
            'The recording policy applies to new computers in {}. '
            'The website list is the shared list. A computer with its own list, set on that computer, is not changed.'
        ).format(self.region)
        return context

    def form_valid(self, form):
        policy_id = form.cleaned_data['policy_group_id']
        mode = form.cleaned_data['website_mode']
        domains = form.cleaned_data['websites']
        websites_changed = (
            mode != self.current_access['mode'] or domains != expand_websites(self.current_access['domains'])
        )
        if websites_changed:
            if not policy_id:
                form.add_error(
                    'website_mode',
                    'Choose a custom policy before setting websites. Alibaba\'s default policy cannot be changed.',
                )
                return self.form_invalid(form)
            try:
                with in_region(self.region.region_id):
                    set_website_access(policy_id, mode, domains)
            except AlibabaApiError as exc:
                log_desktop(
                    self.request, None, 'API Error', details=str(exc),
                    desktop_name='Region {}'.format(self.region), region=self.region.region_id,
                )
                form.add_error(None, str(exc))
                return self.form_invalid(form)
            log_desktop(
                self.request, None, 'Update',
                old_value=self.current_access['mode'],
                new_value='{} {}'.format(mode, ', '.join(domains)),
                details='Changed which websites computers can open.',
                desktop_name='Region {}'.format(self.region),
                region=self.region.region_id,
            )
        old_value = self.region.policy_group_name or self.region.policy_group_id or 'Alibaba default policy'
        return self._save_policy_choice(form, policy_id, websites_changed, old_value, mode)

    def _save_policy_choice(self, form, policy_id, websites_changed, old_value, mode="off"):
        stored_id = CloudRegion.objects.filter(pk=self.region.pk).values_list('policy_group_id', flat=True).first() or ''
        self.region.policy_group_id = policy_id
        self.region.policy_group_name = dict(self.policies).get(policy_id, '') if policy_id else ''
        self.region.save(update_fields=['policy_group_id', 'policy_group_name', 'modified'])
        if stored_id != (policy_id or ''):
            log_desktop(
                self.request, None, 'Update',
                old_value=old_value,
                new_value=self.region.policy_group_name or policy_id or 'Alibaba default policy',
                details='Changed the recording policy for new computers.',
                desktop_name='Region {}'.format(self.region),
                region=self.region.region_id,
            )
        if websites_changed:
            messages.success(
                self.request,
                'Website access saved. Every Windows computer on this policy uses it now.',
            )
            if mode != 'off':
                messages.warning(
                    self.request,
                    'On each Running computer, open its detail page and choose Lock Secure DNS '
                    'so Chrome and Edge cannot bypass this website list.',
                )
        else:
            messages.success(self.request, 'Policy saved for {}.'.format(self.region))
        return HttpResponseRedirect(reverse('view_dashboards:region_list'))


class DesktopBandwidthRedirectView(RedirectView):
    permanent = False

    def get_redirect_url(self, *args, **kwargs):
        vm = VirtualMachine.objects.filter(pk=kwargs.get("pk")).first()
        network = OfficeNetwork.objects.filter(directory_id=vm.directory_id).first() if vm else None
        if network is not None:
            return reverse("view_dashboards:office_network_detail", args=[network.pk])
        return reverse("view_dashboards:office_network")


class DesktopSpecView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ['superadmin']
    form_class = DesktopSpecForm
    cancel_url_name = 'view_dashboards:desktop_list'

    def dispatch(self, request, *args, **kwargs):
        self.desktop = get_object_or_404(VirtualMachine, pk=kwargs['pk'])
        if self.desktop.vm_id:
            try:
                refresh_desktop(self.desktop)
            except AlibabaApiError:
                pass
        return super(DesktopSpecView, self).dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super(DesktopSpecView, self).get_form_kwargs()
        kwargs['desktop'] = self.desktop
        return kwargs

    def get_context_data(self, **kwargs):
        context = super(DesktopSpecView, self).get_context_data(**kwargs)
        context['page_title'] = 'Change specifications'
        context['main_nav'] = 'desktops'
        context['submit_label'] = 'Change specifications'
        context['cancel_url'] = reverse('view_dashboards:desktop_detail', args=[self.desktop.pk])
        rules = (
            'The computer must be Stopped. CPU, memory, and GPU change together, and only inside the same family. '
            'Disks can only grow. Windows and files stay on the computer. Wait 5 minutes between changes.'
        )
        updating = self.desktop.status in ('Upgrading', 'Updating')
        if updating:
            context['form_locked'] = True
            context['page_subtitle'] = (
                'This computer is updating. Save stays off until Alibaba finishes, so a second change does not fail.'
            )
            context['update_progress'] = {
                'title': 'Updating specifications',
                'label': self.desktop.get_status_display(),
                'detail': 'Wait until the bar finishes before changing this computer again.',
                'poll_url': reverse('view_dashboards:desktop_progress'),
                'poll_mode': 'desktop',
                'poll_id': self.desktop.pk,
            }
        elif self.desktop.status != 'Stopped':
            context['page_subtitle'] = 'This computer is {}. Stop it before changing specifications. {}'.format(
                self.desktop.get_status_display(), rules,
            )
        else:
            context['page_subtitle'] = rules
        return context

    def form_valid(self, form):
        desktop = self.desktop
        type_id = form.cleaned_data['desktop_type']
        system_disk = form.cleaned_data['system_disk']
        data_disk = form.cleaned_data['data_disk']
        old_value = spec_summary(desktop.desktop_type, desktop.system_disk, desktop.data_disk)
        try:
            modify_desktop_spec(
                desktop.vm_id,
                type_id,
                system_disk if system_disk != desktop.system_disk else None,
                data_disk if data_disk != desktop.data_disk else None,
                desktop.region or None,
            )
        except AlibabaApiError as exc:
            log_desktop(self.request, desktop, 'API Error', details=str(exc))
            form.add_error(None, str(exc))
            return self.form_invalid(form)

        spec = DESKTOP_TYPE_SPECS.get(type_id) or {}
        desktop.desktop_type = type_id
        desktop.cpu = spec.get('cpu', desktop.cpu)
        desktop.ram = spec.get('ram', desktop.ram)
        desktop.system_disk = system_disk
        desktop.data_disk = data_disk
        desktop.current_profile = VMProfile.objects.filter(
            instance_type_code=type_id,
            system_disk=system_disk,
            data_disk=data_disk,
            office_network__directory_id=desktop.directory_id,
        ).first()
        desktop.status = 'Upgrading'
        desktop.modified_by = self.request.user
        desktop.save()
        log_desktop(
            self.request,
            desktop,
            'Resize',
            old_value=old_value,
            new_value=spec_summary(type_id, system_disk, data_disk),
            details='Changed specifications on Alibaba. The computer stays stopped until you start it.',
        )
        messages.success(
            self.request,
            'Alibaba is upgrading this computer. Files and Windows stay. The status shows Upgrading until it finishes, then you can start it.',
        )
        return HttpResponseRedirect(reverse('view_dashboards:desktop_detail', args=[desktop.pk]))


class VMProfileListView(GroupRequiredMixin, DashboardMixin, ListView):
    group_required = ['superadmin']
    model = VMProfile
    template_name = 'view_dashboards/_group_dashboard/superadmin/vm_profile_list.html'
    context_object_name = 'vm_profiles'
    paginate_by = 20

    def get_queryset(self):
        return VMProfile.objects.select_related('office_network__region').order_by('name')

    def get_context_data(self, **kwargs):
        context = super(VMProfileListView, self).get_context_data(**kwargs)
        context['page_title'] = 'VM Profiles'
        context['main_nav'] = 'vm_profiles'
        return context


class VMProfileCreateView(GroupRequiredMixin, DashboardFormMixin, CreateView):
    group_required = ['superadmin']
    model = VMProfile
    form_class = VMProfileForm
    page_subtitle = (
        'Hardware template for one office network. The desktop types listed are the ones Alibaba sells there. '
        'Internet is set on Network.'
    )
    cancel_url_name = 'view_dashboards:vm_profile_list'

    def get_context_data(self, **kwargs):
        context = super(VMProfileCreateView, self).get_context_data(**kwargs)
        context['page_title'] = 'Add VM profile'
        context['main_nav'] = 'vm_profiles'
        context['network_types'] = network_type_map()
        return context

    def form_valid(self, form):
        profile = form.save(commit=False)
        profile.created_by = self.request.user
        profile.save()
        self.object = profile
        log_desktop(
            self.request, None, "Create",
            new_value=spec_summary(profile.instance_type_code, profile.system_disk, profile.data_disk),
            details="Saved a profile.",
            desktop_name=profile.name or "VM profile",
        )
        messages.success(self.request, 'VM profile saved.')
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse('view_dashboards:vm_profile_list')


class VMProfileUpdateView(GroupRequiredMixin, DashboardFormMixin, UpdateView):
    group_required = ['superadmin']
    model = VMProfile
    form_class = VMProfileForm
    page_subtitle = (
        'Update this template. The desktop types listed are the ones Alibaba sells in the chosen office network. '
        'Internet is set on Network.'
    )
    cancel_url_name = 'view_dashboards:vm_profile_list'

    def get_context_data(self, **kwargs):
        context = super(VMProfileUpdateView, self).get_context_data(**kwargs)
        context['page_title'] = 'Edit VM profile'
        context['main_nav'] = 'vm_profiles'
        context['network_types'] = network_type_map()
        return context

    def form_valid(self, form):
        profile = form.save(commit=False)
        profile.modified_by = self.request.user
        profile.save()
        self.object = profile
        log_desktop(
            self.request, None, "Update",
            new_value=spec_summary(profile.instance_type_code, profile.system_disk, profile.data_disk),
            details="Updated a profile.",
            desktop_name=profile.name or "VM profile",
        )
        messages.success(self.request, 'VM profile updated.')
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse('view_dashboards:vm_profile_list')


class DesktopProgressView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def get(self, request, *args, **kwargs):
        try:
            apply_due_scheduled_stops()
        except Exception:
            pass
        busy = VirtualMachine.objects.filter(status__in=BUSY_STATUSES, vm_id__gt="").exists()
        waiting_stop = VirtualMachine.objects.filter(scheduled_stop_at__isnull=False).exists()
        if busy:
            try:
                for desktop in describe_desktops():
                    apply_desktop(desktop)
            except AlibabaApiError as exc:
                return JsonResponse({"detail": str(exc)}, status=502)
        rows = []
        for vm in VirtualMachine.objects.all():
            due = vm.scheduled_stop_at
            rows.append({
                "id": vm.pk,
                "status": vm.status,
                "label": vm.get_status_display(),
                "detail": vm.status_detail,
                "busy": vm.status in BUSY_STATUSES,
                "scheduled_stop_at": due.isoformat() if due else "",
            })

        return JsonResponse({"desktops": rows, "waiting_stop": waiting_stop})

class DesktopSyncView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']
    def post(self, request, *args, **kwargs):
        try:
            desktops = describe_desktops()
        except AlibabaApiError as exc:
            log_desktop(request, None, "API Error", details=str(exc), desktop_name="All desktops")
            messages.error(request, str(exc))
            return HttpResponseRedirect(reverse("view_dashboards:desktop_list"))

        saved = 0
        for desktop in desktops:
            if apply_desktop(desktop):
                saved += 1
        cache.set(DESKTOP_SYNC_CACHE, "1", DESKTOP_SYNC_SECONDS)
        cache.delete(COST_REPORT_CACHE)
        log_desktop(
            request, None, "Sync",
            details="Synced {} desktop(s) from Alibaba.".format(saved),
            desktop_name="All desktops",
        )
        messages.success(request, "Synced {} desktop(s) from Alibaba.".format(saved))
        return HttpResponseRedirect(reverse("view_dashboards:desktop_list"))


class DesktopDeleteView(GroupRequiredMixin, DashboardMixin, DeleteView):
    group_required = ['superadmin']
    model = VirtualMachine
    template_name = "view_dashboards/_group_dashboard/superadmin/desktop_delete.html"
    context_object_name = "desktop"
    success_url = reverse_lazy("view_dashboards:desktop_list")

    def get_queryset(self):
        return VirtualMachine.objects.select_related("user", "current_profile")

    def get_context_data(self, **kwargs):
        context = super(DesktopDeleteView, self).get_context_data(**kwargs)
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
                    return HttpResponseRedirect(reverse("view_dashboards:desktop_detail", args=[vm.pk]))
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
        return super(DesktopDeleteView, self).form_valid(form)


class DesktopPowerView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def post(self, request, pk, action):
        spec = POWER_ACTIONS.get(action)
        vm = get_object_or_404(VirtualMachine, pk=pk)
        detail_url = reverse("view_dashboards:desktop_detail", args=[pk])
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


class DesktopConnectView(GroupRequiredMixin, DashboardMixin, View):
    group_required = ['superadmin']

    def post(self, request, pk):
        vm = get_object_or_404(VirtualMachine.objects.select_related("user"), pk=pk)
        detail_url = reverse("view_dashboards:desktop_detail", args=[pk])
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


class DesktopMonitorView(MonitoringAccessMixin, TemplateView):
    """Live CCTV-style screen view for one running desktop (admin assist)."""

    template_name = "view_dashboards/_group_dashboard/shared/monitor.html"

    def get(self, request, *args, **kwargs):
        self.vm = get_object_or_404(self.monitor_queryset, pk=kwargs["pk"])
        if not self.vm.vm_id:
            messages.error(request, "Save an Alibaba desktop ID before monitoring.")
            return HttpResponseRedirect(monitoring_hub_url_for(request.user))
        if self.vm.status != "Running":
            try:
                refresh_desktop(self.vm)
            except AlibabaApiError:
                pass
        if self.vm.status != "Running":
            messages.info(request, "Start the computer first, then open Monitor.")
            return HttpResponseRedirect(monitoring_hub_url_for(request.user))
        return super(DesktopMonitorView, self).get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(DesktopMonitorView, self).get_context_data(**kwargs)
        context["page_title"] = "Monitor · {}".format(self.vm.name or "Desktop")
        context["desktop"] = self.vm
        context["sdk_ready"] = web_sdk_installed()
        context["sdk_script"] = WEB_SDK_SCRIPT
        context["sdk_container"] = WEB_SDK_CONTAINER
        context["back_url"] = monitoring_hub_url_for(self.request.user)
        context["session_config"] = {
            "desktopId": self.vm.vm_id,
            "regionId": self.vm.region,
            "overseas": not (self.vm.region or "").startswith("cn-"),
            "codeUrl": reverse("view_dashboards:desktop_monitor_code", args=[self.vm.pk]),
            "backUrl": context["back_url"],
            # Required by Wuying Web SDK admin assist for input control APIs.
            "accessKeyId": ACCESS_KEY_ID,
            "accessKeySecret": ACCESS_KEY_SECRET,
        }
        return context


class DesktopMonitorCodeView(MonitoringAccessMixin, View):
    def post(self, request, pk):
        vm = get_object_or_404(self.monitor_queryset, pk=pk)
        if not vm.vm_id:
            return JsonResponse({"detail": "This desktop has no Alibaba desktop ID yet."}, status=400)
        if vm.status != "Running":
            try:
                refresh_desktop(vm)
            except AlibabaApiError:
                pass
        if vm.status != "Running":
            return JsonResponse({"detail": "Start the computer first, then open Monitor."}, status=409)
        try:
            payload = monitor_ticket(vm)
        except AlibabaApiError as exc:
            write_log(request, vm, "API Error", str(exc))
            return JsonResponse({"detail": str(exc), "code": getattr(exc, "code", "")}, status=502)
        write_log(request, vm, "Monitor", "Opened live monitoring")
        response = JsonResponse({
            "ticket": payload["ticket"],
            "taskId": payload["task_id"],
            "coId": payload["co_id"],
        })
        response["Cache-Control"] = "no-store"
        return response


class MonitoringHubView(MonitoringAccessMixin, TemplateView):
    """Dedicated monitoring page: pick Running computers in the caller's scope."""

    template_name = "view_dashboards/_group_dashboard/shared/monitoring.html"

    def get_context_data(self, **kwargs):
        context = super(MonitoringHubView, self).get_context_data(**kwargs)
        rows = list(self.monitor_queryset.order_by("-status", "name", "id"))
        running = [vm for vm in rows if vm.status == "Running"]
        other = [vm for vm in rows if vm.status != "Running"]
        context["page_title"] = "Monitoring"
        context["selected_page"] = "monitoring"
        context["main_nav"] = "monitoring"
        context["desktops"] = running + other
        context["running_count"] = len(running)
        context["monitor_matrix_max"] = MONITOR_MATRIX_MAX
        context["live_url"] = reverse(
            "view_dashboards:monitoring_live"
            if self.is_superadmin
            else "view_dashboards:lead_monitoring_live"
        )
        context["single_monitor_name"] = "view_dashboards:desktop_monitor"
        if self.is_superadmin:
            context["page_subtitle"] = "Live screen view for every computer in this workspace."
        else:
            context["page_subtitle"] = "Live screen view for computers owned by this leadership account."
        return context


class MonitoringLiveView(MonitoringAccessMixin, TemplateView):
    """Watch one or more Running desktops in a simple grid (max 4)."""

    template_name = "view_dashboards/_group_dashboard/shared/monitoring_live.html"

    def get(self, request, *args, **kwargs):
        raw = (request.GET.get("ids") or "").strip()
        ids = []
        for part in raw.replace(" ", "").split(","):
            if not part:
                continue
            try:
                ids.append(int(part))
            except (TypeError, ValueError):
                continue
        # Preserve selection order, drop duplicates, cap the grid.
        seen = set()
        ordered = []
        for pk in ids:
            if pk in seen:
                continue
            seen.add(pk)
            ordered.append(pk)
            if len(ordered) >= MONITOR_MATRIX_MAX:
                break
        if not ordered:
            messages.info(request, "Choose at least one running computer to monitor.")
            return HttpResponseRedirect(monitoring_hub_url_for(request.user))
        desktops = list(self.monitor_queryset.filter(pk__in=ordered))
        by_id = {vm.pk: vm for vm in desktops}
        self.desktops = []
        for pk in ordered:
            vm = by_id.get(pk)
            if not vm:
                continue
            if vm.status != "Running":
                try:
                    refresh_desktop(vm)
                except AlibabaApiError:
                    pass
            if vm.status == "Running":
                self.desktops.append(vm)
        if not self.desktops:
            messages.info(request, "Start the computer first, then open Monitor.")
            return HttpResponseRedirect(monitoring_hub_url_for(request.user))
        return super(MonitoringLiveView, self).get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(MonitoringLiveView, self).get_context_data(**kwargs)
        tiles = []
        for vm in self.desktops:
            tiles.append({
                "pk": vm.pk,
                "name": vm.name or "Desktop",
                "desktopId": vm.vm_id,
                "regionId": vm.region,
                "overseas": not (vm.region or "").startswith("cn-"),
                "codeUrl": reverse("view_dashboards:desktop_monitor_code", args=[vm.pk]),
            })
        context["page_title"] = "Live monitoring"
        context["desktops"] = self.desktops
        context["tiles"] = tiles
        context["tile_count"] = len(tiles)
        context["sdk_ready"] = web_sdk_installed()
        context["sdk_script"] = WEB_SDK_SCRIPT
        context["sdk_container"] = WEB_SDK_CONTAINER
        context["back_url"] = monitoring_hub_url_for(self.request.user)
        context["session_config"] = {
            "tiles": tiles,
            "accessKeyId": ACCESS_KEY_ID,
            "accessKeySecret": ACCESS_KEY_SECRET,
            "backUrl": context["back_url"],
        }
        return context
