from django.urls import include, path

from view_dashboards.views import (
    DashboardPageView,
    GuidanceView,
    LoginView,
    LogoutView,
)

app_name = "view_dashboards"

urlpatterns = [
    path(r"", DashboardPageView.as_view(), name="dashboard"),
    path(r"", include("view_dashboards.desktops.urls")),
    path(r"", include("view_dashboards.leadership.urls")),
    path(r"", include("view_dashboards.alerts.urls")),
    path(r"", include("view_dashboards.productivity.urls")),
    path(r"", include("view_dashboards.reports.urls")),
    path(r"", include("view_dashboards.users.urls")),
    path(r"", include("view_dashboards.worker.urls")),
    path(r"guidance/", GuidanceView.as_view(), name="guidance"),
    path(r"login/", LoginView.as_view(), name="login"),
    path(r"logout/", LogoutView.as_view(), name="logout"),
]