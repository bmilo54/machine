"""Leadership region selection (any region Alibaba offers)."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.views.generic.edit import FormView

from apps.profiles.org import leadership_allows
from apps.virtuals.models import CloudRegion
from core.mixins import LeadershipRequiredMixin
from view_api.views import AlibabaApiError, open_regions, sync_region_list
from view_dashboards.desktops.forms import RegionSelectForm
from view_dashboards.helpers import DashboardFormMixin, log_desktop


class LeadershipRegionSelectForm(RegionSelectForm):
    """Pick any region Alibaba offers. Saving turns on the ones not in use yet."""

    def __init__(self, *args, leadership=None, **kwargs):
        self.leadership = leadership
        super(LeadershipRegionSelectForm, self).__init__(*args, **kwargs)
        self.fields["regions"].help_text = (
            "Tick the regions you will create or move computers in. "
            "Prices differ by region. Saving a new region can take up to a minute."
        )
        self.fields["regions"].label = "Regions for this account"
        if not self.is_bound and leadership is not None:
            self.fields["regions"].initial = list(
                leadership.regions.filter(enabled=True).values_list("pk", flat=True)
            )

    def clean_regions(self):
        # The superadmin form's rules (keep regions with computers, at least one) are for the whole workspace.
        return self.cleaned_data["regions"]


class LeadershipRegionView(LeadershipRequiredMixin, DashboardFormMixin, FormView):
    """Leadership chooses freely which regions they use."""

    form_class = LeadershipRegionSelectForm
    template_name = "view_dashboards/_group_dashboard/leadership/region_list.html"
    cancel_url_name = "view_dashboards:dashboard"
    page_subtitle = (
        "Choose regions for your computers. Open Policy on a selected region to choose the recording policy and the blacklist or whitelist. "
        "Assigning a VM to an office network is on Edit desktop. "
        "Premium bandwidth and Mbps are managed by the superadmin."
    )

    def dispatch(self, request, *args, **kwargs):
        self.leadership_permission = ("regions", "view")
        return super(LeadershipRegionView, self).dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        if CloudRegion.objects.count() < 2:
            try:
                sync_region_list()
            except AlibabaApiError as exc:
                messages.warning(request, "Could not load the region list from Alibaba: {}".format(exc))
        return super(LeadershipRegionView, self).get(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super(LeadershipRegionView, self).get_form_kwargs()
        kwargs["leadership"] = self.leadership
        return kwargs

    def get_context_data(self, **kwargs):
        from apps.virtuals.models import OfficeNetwork

        context = super(LeadershipRegionView, self).get_context_data(**kwargs)
        context["page_title"] = "Regions"
        context["main_nav"] = "regions"
        context["submit_label"] = "Save regions"
        context["form_locked"] = not leadership_allows(self.leadership, "regions", "update")
        if context["form_locked"]:
            context["page_subtitle"] = (
                "Your allowed regions (view only). Ask the superadmin if you need regions.update."
            )
        selected = list(
            self.leadership.regions.filter(enabled=True).order_by("name", "region_id")
        )
        networks_by_region = {}
        if selected:
            for network in (
                OfficeNetwork.objects.filter(region__in=selected)
                .exclude(status="Missing")
                .select_related("region")
                .order_by("name", "directory_id")
            ):
                networks_by_region.setdefault(network.region_id, []).append(network)
        context["selected_rows"] = [
            {
                "region": region,
                "networks": networks_by_region.get(region.pk, []),
            }
            for region in selected
        ]
        return context

    def post(self, request, *args, **kwargs):
        if not leadership_allows(self.leadership, "regions", "update"):
            raise PermissionDenied
        return super(LeadershipRegionView, self).post(request, *args, **kwargs)

    def form_valid(self, form):
        picked = list(form.cleaned_data["regions"])
        opened, failed = open_regions([region for region in picked if not region.enabled])
        failed_ids = {region.pk for region, _error in failed}
        chosen = [region for region in picked if region.pk not in failed_ids]
        self.leadership.regions.set(chosen)
        details = "Leadership updated selected regions: {}.".format(
            ", ".join(region.region_id for region in chosen) or "(none)"
        )
        if opened:
            details += " Newly turned on: {}.".format(", ".join(region.region_id for region in opened))
        if failed:
            messages.warning(
                self.request,
                "Alibaba did not answer for these regions, so they were not added. Tick them and save again: {}.".format(
                    ", ".join(str(region) for region, _error in failed)
                ),
            )
        log_desktop(
            self.request,
            None,
            "Update",
            details=details,
            desktop_name=self.leadership.display_name or self.request.user.username,
        )
        if chosen:
            messages.success(
                self.request,
                "Saved {} region{}. Create or move computers using office networks in those regions.".format(
                    len(chosen),
                    "" if len(chosen) == 1 else "s",
                ),
            )
        elif not failed:
            messages.info(
                self.request,
                "No regions selected. Choose at least one before creating a computer.",
            )
        return HttpResponseRedirect(reverse("view_dashboards:lead_region_list"))
