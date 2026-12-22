from django.db.models import DateTimeField
import time
import logging
import uuid

from django import forms
from django.core.cache import cache
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.contrib.auth import logout
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.utils.encoding import smart_str
from django.utils.translation import gettext_lazy as _
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt

def is_worker(user):
    """A worker has no dashboard group and is linked to a Wuying login."""
    if not user.is_authenticated or user.groups.exists():
        return False
    from apps.profiles.models import Profile
    return Profile.objects.filter(user=user).exclude(eds_end_user_id__isnull=True).exclude(eds_end_user_id="").exists()


class WorkerRequiredMixin(LoginRequiredMixin):
    login_url = reverse_lazy('view_dashboards:login')
    redirect_field_name = 'redirect_to'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super(WorkerRequiredMixin, self).dispatch(request, *args, **kwargs)
        if request.user.groups.exists():
            return redirect(reverse("view_dashboards:dashboard"))
        if not is_worker(request.user):
            logout(request)
            messages.error(request, "You don't have permission to access this page.")
            return redirect(reverse("view_dashboards:login"))
        return super(WorkerRequiredMixin, self).dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(WorkerRequiredMixin, self).get_context_data(**kwargs)
        context['is_worker'] = True
        return context


class GroupRequiredMixin(object):
    group_required = None

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            raise PermissionDenied
        else:
            user_groups = []

            for group in request.user.groups.values_list('name', flat=True):
                user_groups.append(group)

            if len(set(user_groups).intersection(self.group_required)) <= 0:
                raise PermissionDenied

        return super(GroupRequiredMixin, self).dispatch(request, *args, **kwargs)


class DashboardMixin(LoginRequiredMixin):
    login_url = reverse_lazy('view_dashboards:login')
    redirect_field_name = 'redirect_to'

    is_superadmin = False
    is_staff = False
    is_leadership = False

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super(DashboardMixin, self).dispatch(request, *args, **kwargs)
        self.is_superadmin = request.user.groups.filter(name="superadmin").exists()
        self.is_staff = request.user.groups.filter(name="staff").exists()
        self.is_leadership = request.user.groups.filter(name="leadership").exists()
        if not request.user.groups.all():
            if is_worker(request.user):
                return redirect(reverse("view_dashboards:my_computer"))
            logout(request)
            messages.error(request, "You don't have permission to access this page.")
            return redirect(reverse("view_dashboards:login"))

        return super(DashboardMixin, self).dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(DashboardMixin, self).get_context_data(**kwargs)
        context['is_superadmin'] = self.is_superadmin
        context['is_staff'] = self.is_staff
        context['is_leadership'] = self.is_leadership
        if self.is_leadership and not self.is_superadmin:
            from apps.profiles.org import leadership_allows, leadership_for
            leadership = leadership_for(self.request.user)
            context['leadership'] = leadership
            context['can_desktops_view'] = leadership_allows(leadership, "desktops", "view")
            context['can_desktops_create'] = leadership_allows(leadership, "desktops", "create")
            context['can_desktops_update'] = leadership_allows(leadership, "desktops", "update")
            context['can_desktops_delete'] = leadership_allows(leadership, "desktops", "delete")
            context['can_regions_view'] = leadership_allows(leadership, "regions", "view")
            context['can_regions_update'] = leadership_allows(leadership, "regions", "update")
            context['can_networking_view'] = leadership_allows(leadership, "networking", "view")
            context['can_users_view'] = leadership_allows(leadership, "users", "view")
            context['can_users_create'] = leadership_allows(leadership, "users", "create")
            context['can_users_update'] = leadership_allows(leadership, "users", "update")
            context['can_users_delete'] = leadership_allows(leadership, "users", "delete")
            context['can_recordings_view'] = leadership_allows(leadership, "recordings", "view")
            context['can_reports_view'] = leadership_allows(leadership, "reports", "view")
            context['can_monitoring_view'] = leadership_allows(leadership, "monitoring", "view")

        return context


class LeadershipRequiredMixin(DashboardMixin):
    """Leadership login only. Superadmin is sent to the full dashboard."""

    # Optional: ("desktops", "view") etc. Checked after login/ownership.
    leadership_permission = None

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super(LeadershipRequiredMixin, self).dispatch(request, *args, **kwargs)
        if request.user.groups.filter(name="superadmin").exists():
            return redirect(reverse("view_dashboards:dashboard"))
        if not request.user.groups.filter(name="leadership").exists():
            raise PermissionDenied
        from apps.profiles.org import leadership_allows, leadership_for
        self.leadership = leadership_for(request.user)
        if self.leadership is None or not self.leadership.is_active:
            logout(request)
            messages.error(request, "This leadership account is not active.")
            return redirect(reverse("view_dashboards:login"))
        perm = self.leadership_permission
        if perm:
            module, action = perm
            if not leadership_allows(self.leadership, module, action):
                raise PermissionDenied
        return super(LeadershipRequiredMixin, self).dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(LeadershipRequiredMixin, self).get_context_data(**kwargs)
        from apps.profiles.org import leadership_allows
        context["is_leadership"] = True
        context["leadership"] = getattr(self, "leadership", None)
        leadership = context["leadership"]
        context["can_desktops_view"] = leadership_allows(leadership, "desktops", "view")
        context["can_desktops_create"] = leadership_allows(leadership, "desktops", "create")
        context["can_desktops_update"] = leadership_allows(leadership, "desktops", "update")
        context["can_desktops_delete"] = leadership_allows(leadership, "desktops", "delete")
        context["can_regions_view"] = leadership_allows(leadership, "regions", "view")
        context["can_regions_update"] = leadership_allows(leadership, "regions", "update")
        context["can_networking_view"] = leadership_allows(leadership, "networking", "view")
        context["can_users_view"] = leadership_allows(leadership, "users", "view")
        context["can_users_create"] = leadership_allows(leadership, "users", "create")
        context["can_users_update"] = leadership_allows(leadership, "users", "update")
        context["can_users_delete"] = leadership_allows(leadership, "users", "delete")
        context["can_recordings_view"] = leadership_allows(leadership, "recordings", "view")
        context["can_reports_view"] = leadership_allows(leadership, "reports", "view")
        context["can_monitoring_view"] = leadership_allows(leadership, "monitoring", "view")
        return context


class MonitoringAccessMixin(DashboardMixin):
    """
    Superadmin: all desktops.
    Leadership: only their own desktops, and only when monitoring.view is allowed.
    """

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super(MonitoringAccessMixin, self).dispatch(request, *args, **kwargs)

        from apps.profiles.org import leadership_allows, leadership_for, monitorable_desktops
        is_sa = request.user.groups.filter(name="superadmin").exists()
        is_lead = request.user.groups.filter(name="leadership").exists()
        if not (is_sa or is_lead):
            raise PermissionDenied
        self.leadership = None
        if is_lead and not is_sa:
            self.leadership = leadership_for(request.user)
            if self.leadership is None or not self.leadership.is_active:
                logout(request)
                messages.error(request, "This leadership account is not active.")
                return redirect(reverse("view_dashboards:login"))

            if not leadership_allows(self.leadership, "monitoring", "view"):
                raise PermissionDenied
        self.monitor_queryset = monitorable_desktops(request.user)

        return super(MonitoringAccessMixin, self).dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(MonitoringAccessMixin, self).get_context_data(**kwargs)
        from apps.profiles.org import leadership_allows
        if self.leadership is not None:
            context["leadership"] = self.leadership
            context["can_desktops_view"] = leadership_allows(self.leadership, "desktops", "view")
            context["can_desktops_create"] = leadership_allows(self.leadership, "desktops", "create")
            context["can_desktops_update"] = leadership_allows(self.leadership, "desktops", "update")
            context["can_desktops_delete"] = leadership_allows(self.leadership, "desktops", "delete")
            context["can_regions_view"] = leadership_allows(self.leadership, "regions", "view")
            context["can_regions_update"] = leadership_allows(self.leadership, "regions", "update")
            context["can_networking_view"] = leadership_allows(self.leadership, "networking", "view")
            context["can_users_view"] = leadership_allows(self.leadership, "users", "view")
            context["can_users_create"] = leadership_allows(self.leadership, "users", "create")
            context["can_users_update"] = leadership_allows(self.leadership, "users", "update")
            context["can_users_delete"] = leadership_allows(self.leadership, "users", "delete")
            context["can_recordings_view"] = leadership_allows(self.leadership, "recordings", "view")
            context["can_reports_view"] = leadership_allows(self.leadership, "reports", "view")
            context["can_monitoring_view"] = leadership_allows(self.leadership, "monitoring", "view")

        return context