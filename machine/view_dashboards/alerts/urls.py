from django.urls import path

from view_dashboards.alerts.views import AlertListView, AppRuleAddView, AppRuleDeleteView

urlpatterns = [
    path(r"alerts/", AlertListView.as_view(), name="alert_list"),
    path(r"alerts/rules/", AppRuleAddView.as_view(), name="app_rule_add"),
    path(r"alerts/rules/<int:pk>/delete/", AppRuleDeleteView.as_view(), name="app_rule_delete"),
]
