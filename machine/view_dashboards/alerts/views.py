"""Alerts for apps a worker is not supposed to open, and the rules behind them."""
from django.contrib import messages
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.generic import View
from django.views.generic.base import TemplateView

from apps.virtuals.alerts import alert_open_apps, rule_key, rule_label, visible_alerts, visible_rules
from apps.virtuals.models import AppAlert, AppRule
from core.mixins import MonitoringAccessMixin


class AlertListView(MonitoringAccessMixin, TemplateView):
    template_name = "view_dashboards/_group_dashboard/shared/alerts.html"

    def get_context_data(self, **kwargs):
        context = super(AlertListView, self).get_context_data(**kwargs)
        alerts = list(visible_alerts(self.request.user)[:200])
        unread_ids = [alert.pk for alert in alerts if not alert.seen]
        if unread_ids:
            AppAlert.objects.filter(pk__in=unread_ids).update(seen=True)
        context["page_title"] = "Alerts"
        context["main_nav"] = "alerts"
        context["alerts"] = alerts
        context["rules"] = visible_rules(self.request.user, self.leadership)
        context["can_edit_rules"] = True
        return context


class AppRuleAddView(MonitoringAccessMixin, View):
    def post(self, request):
        back = HttpResponseRedirect(reverse("view_dashboards:alert_list"))
        key = rule_key(request.POST.get("app"))
        if not key:
            messages.error(request, "Type an app name, for example Telegram.")
            return back
        owner = None if self.is_superadmin else self.leadership
        if AppRule.objects.filter(leadership=owner, app=key).exists() or (
            owner is not None and AppRule.objects.filter(leadership__isnull=True, app=key).exists()
        ):
            messages.error(request, "{} is already on the list.".format(rule_label(key)))
            return back
        typed = " ".join((request.POST.get("app") or "").split())[:100]
        label = rule_label(key) if rule_label(key) != key else typed
        rule = AppRule.objects.create(leadership=owner, app=key, label=label)
        alert_open_apps(rule)
        messages.success(request, "{} will raise an alert when it is opened.".format(label))
        return back


class AppRuleDeleteView(MonitoringAccessMixin, View):
    def post(self, request, pk):
        rules = AppRule.objects.all() if self.is_superadmin else AppRule.objects.filter(leadership=self.leadership)
        rule = get_object_or_404(rules, pk=pk)
        label = rule.label
        rule.delete()
        messages.success(request, "{} no longer raises an alert.".format(label))
        return HttpResponseRedirect(reverse("view_dashboards:alert_list"))
