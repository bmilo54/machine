from django.urls import path

from view_dashboards.productivity.views import (
    AgentInstallView,
    AgentRemoveView,
    IdleWorkersView,
    ProductivityDetailView,
    ProductivityView,
)

urlpatterns = [
    path(r"productivity/", ProductivityView.as_view(), name="productivity"),
    path(r"productivity/idle/", IdleWorkersView.as_view(), name="idle_workers"),
    path(r"productivity/<int:pk>/", ProductivityDetailView.as_view(), name="productivity_detail"),
    path(r"productivity/<int:pk>/install/", AgentInstallView.as_view(), name="agent_install"),
    path(r"productivity/<int:pk>/remove/", AgentRemoveView.as_view(), name="agent_remove"),
]
