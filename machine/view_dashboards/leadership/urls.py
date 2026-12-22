from django.urls import path

from view_dashboards.desktops.views import MonitoringHubView, MonitoringLiveView
from view_dashboards.leadership.report_views import (
    LeadershipRecordingListView,
    LeadershipReportDownloadView,
    LeadershipReportListView,
    LeadershipReportSummarizeView,
)
from view_dashboards.leadership.user_views import (
    LeadershipUserCreateView,
    LeadershipUserDeleteView,
    LeadershipUserListView,
    LeadershipUserPasswordView,
    LeadershipUserUpdateView,
)
from view_dashboards.leadership.guidance_views import LeadershipGuidanceView
from view_dashboards.leadership.history_views import (
    LeadershipActivityListView,
    LeadershipSignInHistoryView,
)
from view_dashboards.leadership.network_views import (
    LeadershipNetworkDetailView,
    LeadershipNetworkListView,
)
from view_dashboards.leadership.region_views import LeadershipRegionView
from view_dashboards.leadership.website_views import (
    LeadershipDesktopSecureDnsView,
    LeadershipDesktopWebsiteView,
    LeadershipRegionWebsiteView,
)
from view_dashboards.leadership.views import (
    CompanyCreateView,
    CompanyListView,
    LeadershipCreateView,
    LeadershipDesktopConnectView,
    LeadershipDesktopCreateView,
    LeadershipDesktopDeleteView,
    LeadershipDesktopDetailView,
    LeadershipDesktopListView,
    LeadershipDesktopPowerView,
    LeadershipDesktopProgressView,
    LeadershipDesktopUpdateView,
    LeadershipUpdateView,
)

urlpatterns = [
    path(r"companies/", CompanyListView.as_view(), name="company_list"),
    path(r"companies/create/", CompanyCreateView.as_view(), name="company_create"),
    path(r"leadership/create/", LeadershipCreateView.as_view(), name="leadership_create"),
    path(r"leadership/<int:pk>/edit/", LeadershipUpdateView.as_view(), name="leadership_update"),
    path(r"lead/regions/", LeadershipRegionView.as_view(), name="lead_region_list"),
    path(r"lead/regions/<int:pk>/websites/", LeadershipRegionWebsiteView.as_view(), name="lead_region_websites"),
    path(r"lead/network/", LeadershipNetworkListView.as_view(), name="lead_network_list"),
    path(r"lead/network/<int:pk>/", LeadershipNetworkDetailView.as_view(), name="lead_network_detail"),
    path(r"lead/desktops/", LeadershipDesktopListView.as_view(), name="lead_desktop_list"),
    path(r"lead/desktops/create/", LeadershipDesktopCreateView.as_view(), name="lead_desktop_create"),
    path(r"lead/desktops/progress/", LeadershipDesktopProgressView.as_view(), name="lead_desktop_progress"),
    path(r"lead/desktops/<int:pk>/", LeadershipDesktopDetailView.as_view(), name="lead_desktop_detail"),
    path(r"lead/desktops/<int:pk>/edit/", LeadershipDesktopUpdateView.as_view(), name="lead_desktop_update"),
    path(r"lead/desktops/<int:pk>/websites/", LeadershipDesktopWebsiteView.as_view(), name="lead_desktop_websites"),
    path(r"lead/desktops/<int:pk>/lock-secure-dns/", LeadershipDesktopSecureDnsView.as_view(), name="lead_desktop_lock_secure_dns"),
    path(r"lead/desktops/<int:pk>/connect/", LeadershipDesktopConnectView.as_view(), name="lead_desktop_connect"),
    path(r"lead/desktops/<int:pk>/delete/", LeadershipDesktopDeleteView.as_view(), name="lead_desktop_delete"),
    path(r"lead/desktops/<int:pk>/<str:action>/", LeadershipDesktopPowerView.as_view(), name="lead_desktop_power"),
    path(r"lead/users/", LeadershipUserListView.as_view(), name="lead_user_list"),
    path(r"lead/users/create/", LeadershipUserCreateView.as_view(), name="lead_user_create"),
    path(r"lead/users/<int:pk>/edit/", LeadershipUserUpdateView.as_view(), name="lead_user_update"),
    path(r"lead/users/<int:pk>/password/", LeadershipUserPasswordView.as_view(), name="lead_user_password"),
    path(r"lead/users/<int:pk>/delete/", LeadershipUserDeleteView.as_view(), name="lead_user_delete"),
    path(r"lead/recordings/", LeadershipRecordingListView.as_view(), name="lead_recording_list"),
    path(r"lead/report/", LeadershipReportListView.as_view(), name="lead_report_list"),
    path(r"lead/report/summarize/", LeadershipReportSummarizeView.as_view(), name="lead_report_summarize"),
    path(r"lead/report/download/", LeadershipReportDownloadView.as_view(), name="lead_report_download"),
    path(r"lead/monitoring/", MonitoringHubView.as_view(), name="lead_monitoring"),
    path(r"lead/monitoring/live/", MonitoringLiveView.as_view(), name="lead_monitoring_live"),
    path(r"lead/sign-in/", LeadershipSignInHistoryView.as_view(), name="lead_signin_history"),
    path(r"lead/activity/", LeadershipActivityListView.as_view(), name="lead_activity_list"),
    path(r"lead/guidance/", LeadershipGuidanceView.as_view(), name="lead_guidance"),
]
