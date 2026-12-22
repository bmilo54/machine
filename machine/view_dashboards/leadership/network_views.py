"""Read-only office networks for leadership. Bandwidth stays with the superadmin."""
from django.http import Http404
from django.views.generic.base import TemplateView

from apps.virtuals.models import OfficeNetwork
from core.mixins import LeadershipRequiredMixin
from view_api.views import AlibabaApiError, bandwidth_state
from view_dashboards.forms_common import leadership_office_network_queryset
from view_dashboards.helpers import region_names


def _bandwidth(network):
    try:
        return bandwidth_state(network), ""
    except AlibabaApiError as exc:
        return {"mode": "basic", "mbps": 10, "charge": "PayByTraffic", "label": "Unknown"}, str(exc)


class LeadershipNetworkListView(LeadershipRequiredMixin, TemplateView):
    leadership_permission = ("networking", "view")
    template_name = "view_dashboards/_group_dashboard/leadership/network_list.html"

    def get_context_data(self, **kwargs):
        from apps.profiles.org import leadership_desktops

        context = super(LeadershipNetworkListView, self).get_context_data(**kwargs)
        names = region_names()
        own = leadership_desktops(self.request.user).exclude(vm_id="").exclude(vm_id__isnull=True)
        rows = []
        for network in leadership_office_network_queryset(self.leadership):
            bandwidth, bandwidth_error = _bandwidth(network)
            rows.append({
                "network": network,
                "region_label": names.get(network.region.region_id) or network.region.region_id,
                "computers": own.filter(directory_id=network.directory_id).count(),
                "bandwidth": bandwidth,
                "bandwidth_error": bandwidth_error,
            })
        context["page_title"] = "Network"
        context["main_nav"] = "network"
        context["network_rows"] = rows
        context["page_subtitle"] = (
            "Office networks in the regions you selected. "
            "Premium bandwidth and Mbps are set by the superadmin."
        )
        return context


class LeadershipNetworkDetailView(LeadershipRequiredMixin, TemplateView):
    leadership_permission = ("networking", "view")
    template_name = "view_dashboards/_group_dashboard/leadership/network_detail.html"

    def get_context_data(self, **kwargs):
        from apps.profiles.org import leadership_desktops

        context = super(LeadershipNetworkDetailView, self).get_context_data(**kwargs)
        network = (
            leadership_office_network_queryset(self.leadership)
            .filter(pk=self.kwargs["pk"])
            .select_related("region")
            .first()
        )
        if network is None:
            raise Http404
        bandwidth, bandwidth_error = _bandwidth(network)
        names = region_names()
        desktops = list(
            leadership_desktops(self.request.user)
            .filter(directory_id=network.directory_id)
            .exclude(vm_id="")
            .exclude(vm_id__isnull=True)
            .order_by("name", "id")
        )
        context["page_title"] = network.display_name
        context["main_nav"] = "network"
        context["network"] = network
        context["region_label"] = names.get(network.region.region_id) or network.region.region_id
        context["bandwidth"] = bandwidth
        context["bandwidth_error"] = bandwidth_error
        context["network_desktops"] = desktops
        context["page_subtitle"] = "{} · {}".format(
            context["region_label"],
            network.directory_id,
        )
        return context
