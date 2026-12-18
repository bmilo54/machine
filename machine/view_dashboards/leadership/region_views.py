"""Leadership region selection (from globally enabled regions only)."""
from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.views.generic.edit import FormView

from apps.profiles.org import leadership_allows
from apps.virtuals.models import CloudRegion
from core.mixins import LeadershipRequiredMixin
from view_dashboards.desktops.forms import RegionSelectForm
from view_dashboards.helpers import DashboardFormMixin, log_desktop


class LeadershipRegionSelectForm(RegionSelectForm):
    """Pick among regions the superadmin has already turned on."""

    def __init__(self, *args, leadership=None, **kwargs):
        self.leadership = leadership
        super(LeadershipRegionSelectForm, self).__init__(*args, **kwargs)
        enabled = CloudRegion.objects.filter(enabled=True).order_by("name", "region_id")
        self.fields["regions"].queryset = enabled
        self.fields["regions"].required = False
        self.fields["regions"].help_text = (
            "Only regions turned on by the superadmin are listed. "
            "Tick the ones you will create or move computers in."
        )
        self.fields["regions"].label = "Regions for this account"
        if not self.is_bound and leadership is not None:
            self.fields["regions"].initial = list(
                leadership.regions.filter(enabled=True).values_list("pk", flat=True)
            )

    def clean_regions(self):
        chosen = self.cleaned_data["regions"]
        enabled_ids = set(CloudRegion.objects.filter(enabled=True).values_list("pk", flat=True))
        invalid = [region for region in chosen if region.pk not in enabled_ids]
        if invalid:
            raise forms.ValidationError(
                "These regions are not turned on: {}.".format(
                    ", ".join(str(region) for region in invalid)
                )
            )
        return chosen


class LeadershipRegionView(LeadershipRequiredMixin, DashboardFormMixin, FormView):
    """Leadership chooses which enabled regions they use."""

    form_class = LeadershipRegionSelectForm
    template_name = "view_dashboards/_group_dashboard/leadership/region_list.html"
    cancel_url_name = "view_dashboards:dashboard"
    page_subtitle = (
        "Choose regions for your computers. Assigning a VM to an office network is on Edit desktop. "
        "Premium bandwidth and Mbps are managed by the superadmin."
    )

    def dispatch(self, request, *args, **kwargs):
        self.leadership_permission = ("regions", "view")
        return super(LeadershipRegionView, self).dispatch(request, *args, **kwargs)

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
        chosen = list(form.cleaned_data["regions"])
        self.leadership.regions.set(chosen)
        log_desktop(
            self.request,
            None,
            "Update",
            details="Leadership updated selected regions: {}.".format(
                ", ".join(region.region_id for region in chosen) or "(none)"
            ),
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
        else:
            messages.info(
                self.request,
                "No regions selected. Choose at least one before creating a computer.",
            )
        return HttpResponseRedirect(reverse("view_dashboards:lead_region_list"))
