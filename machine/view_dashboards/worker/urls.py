from django.urls import path

from view_dashboards.worker.views import (
    MyComputerCodeView,
    MyComputerConnectView,
    MyComputerStartView,
    MyComputerStatusView,
    MyComputerStopView,
    MyComputerView,
)

urlpatterns = [
    path(r"my/", MyComputerView.as_view(), name="my_computer"),
    path(r"my/status/", MyComputerStatusView.as_view(), name="my_computer_status"),
    path(r"my/<int:pk>/start/", MyComputerStartView.as_view(), name="my_computer_start"),
    path(r"my/<int:pk>/stop/", MyComputerStopView.as_view(), name="my_computer_stop"),
    path(r"my/<int:pk>/connect/", MyComputerConnectView.as_view(), name="my_computer_connect"),
    path(r"my/<int:pk>/code/", MyComputerCodeView.as_view(), name="my_computer_code"),
]
