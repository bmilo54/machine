"""Leadership guidance for regions, workers, computers, and review pages."""
from django.views.generic.base import TemplateView

from core.mixins import LeadershipRequiredMixin
from view_dashboards.helpers import web_sdk_installed


class LeadershipGuidanceView(LeadershipRequiredMixin, TemplateView):
    template_name = "view_dashboards/_group_dashboard/leadership/guidance.html"

    def get_context_data(self, **kwargs):
        context = super(LeadershipGuidanceView, self).get_context_data(**kwargs)
        context["page_title"] = "Guidance"
        context["main_nav"] = "guidance"
        context["web_sdk_ready"] = web_sdk_installed()
        return context
