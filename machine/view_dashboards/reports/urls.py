from django.urls import path

from view_dashboards.reports.views import (
    ActivityLogListView,
    RecordingListView,
    RecordingMediaView,
    RecordingSummarizeView,
    ReportDownloadView,
    ReportListView,
    ReportStatusView,
    ReportSummarizeView,
    SignInHistoryView,
)

urlpatterns = [
    path(r"sign-in/", SignInHistoryView.as_view(), name="signin_history"),
    path(r"recordings/", RecordingListView.as_view(), name="recording_list"),
    path(r"recordings/summarize/", RecordingSummarizeView.as_view(), name="recording_summarize"),
    path(r"recordings/media/", RecordingMediaView.as_view(), name="recording_media"),
    path(r"report/", ReportListView.as_view(), name="report_list"),
    path(r"report/summarize/", ReportSummarizeView.as_view(), name="report_summarize"),
    path(r"report/status/", ReportStatusView.as_view(), name="report_status"),
    path(r"report/download/", ReportDownloadView.as_view(), name="report_download"),
    path(r"activity/", ActivityLogListView.as_view(), name="activity_list"),
]
