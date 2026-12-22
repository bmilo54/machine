"""Auth, dashboard home, and guidance."""
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.db.models import Count, Q
from django.http import HttpResponseRedirect
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic.base import RedirectView, TemplateView
from django.views.generic.edit import FormView

from apps.virtuals.models import ActivityLog, VirtualMachine
from core.mixins import DashboardMixin, GroupRequiredMixin, is_worker
from view_dashboards.forms import DashboardLoginForm
from view_dashboards.helpers import (
    cached_account_billing,
    cached_desktop_cost_report,
    web_sdk_installed,
)


class LoginView(FormView):
    form_class = DashboardLoginForm
    success_url = reverse_lazy("view_dashboards:dashboard")
    template_name = "view_dashboards/login.html"

    is_superadmin = False
    is_staff = False
    is_leadership = False

    @method_decorator(sensitive_post_parameters())
    @method_decorator(csrf_protect)
    @method_decorator(never_cache)
    def dispatch(self, request, *args, **kwargs):
        if self.request.user.is_authenticated:
            redirect_to = self.get_success_url()
            if redirect_to == self.request.path:
                raise ValueError(
                    "Redirection loop for authenticated user detected. Check that "
                    "your LOGIN_REDIRECT_URL does't point to a login page."
                )
            return HttpResponseRedirect(redirect_to)
        return super(LoginView, self).dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        username = form.cleaned_data["username"]
        password = form.cleaned_data["password"]
        user = authenticate(username=username, password=password)

        if user is not None:
            self.is_superadmin = user.groups.filter(name="superadmin").exists()
            self.is_staff = user.groups.filter(name="staff").exists()
            self.is_leadership = user.groups.filter(name="leadership").exists()
            self.is_worker = is_worker(user)

            if self.is_superadmin or self.is_staff or self.is_leadership or self.is_worker:
                pass
            else:
                return self.form_invalid(form)

            if user.is_active:
                login(self.request, user)
                return super(LoginView, self).form_valid(form)
            return self.form_invalid(form)
        return self.form_invalid(form)

    def form_invalid(self, form):
        messages.error(self.request, "Please enter a correct username and password")
        return self.render_to_response(self.get_context_data(form=form))

    def get_context_data(self, **kwargs):
        context = super(LoginView, self).get_context_data(**kwargs)
        context["page_title"] = "Login"
        context["selected_page"] = "login"
        return context

    def get_success_url(self):
        messages.success(self.request, "Welcome Back {}.".format(self.request.user))
        if self.is_superadmin:
            return self.success_url
        if getattr(self, "is_leadership", False):
            return self.success_url
        if getattr(self, "is_worker", False):
            return reverse("view_dashboards:my_computer")
        return super(LoginView, self).get_success_url()


class LogoutView(RedirectView):
    def get_redirect_url(self, *args, **kwargs):
        self.url = reverse_lazy("view_dashboards:login")
        return super(LogoutView, self).get_redirect_url(*args, **kwargs)

    def get(self, request, *args, **kwargs):
        self.is_superadmin = request.user.groups.filter(name="superadmin").exists()
        self.is_staff = request.user.groups.filter(name="staff").exists()
        logout(request)
        return super(LogoutView, self).get(request, *args, **kwargs)


class DashboardPageView(DashboardMixin, TemplateView):
    def get_context_data(self, **kwargs):
        context = super(DashboardPageView, self).get_context_data(**kwargs)
        context["page_title"] = "Dashboard"
        context["selected_page"] = "dashboard"
        context["main_nav"] = "dashboard"
        context["hide_breadcrumb"] = True
        if self.is_leadership and not self.is_superadmin:
            from apps.profiles.org import leadership_activity, leadership_desktops, leadership_for

            leadership = leadership_for(self.request.user)
            desktops = leadership_desktops(self.request.user)
            context["leadership"] = leadership
            context["stats"] = desktops.aggregate(
                total=Count("id"),
                running=Count("id", filter=Q(status="Running")),
                stopped=Count("id", filter=Q(status="Stopped")),
                creating=Count("id", filter=Q(status="Creating")),
                error=Count("id", filter=Q(status="Error")),
            )
            context["recent_logs"] = (
                leadership_activity(leadership)
                .select_related("actor", "virtual_machine")
                .order_by("-created")[:8]
            )
            context["cost"] = None
            context["billing"] = None
            return context
        context["stats"] = VirtualMachine.objects.aggregate(
            total=Count("id"),
            running=Count("id", filter=Q(status="Running")),
            stopped=Count("id", filter=Q(status="Stopped")),
            creating=Count("id", filter=Q(status="Creating")),
            error=Count("id", filter=Q(status="Error")),
        )
        context["recent_logs"] = ActivityLog.objects.select_related("actor", "virtual_machine").order_by("-created")[:8]
        context["billing"] = cached_account_billing()
        context["cost"] = cached_desktop_cost_report()
        return context

    def get_template_names(self):
        if self.is_leadership and not self.is_superadmin:
            self.template_name = "view_dashboards/_group_dashboard/leadership/dashboard.html"
        else:
            self.template_name = "view_dashboards/_group_dashboard/superadmin/dashboard.html"
        return super(DashboardPageView, self).get_template_names()


class GuidanceView(GroupRequiredMixin, DashboardMixin, TemplateView):
    group_required = ["superadmin"]
    template_name = "view_dashboards/_group_dashboard/superadmin/guidance.html"

    def get_context_data(self, **kwargs):
        context = super(GuidanceView, self).get_context_data(**kwargs)
        context["page_title"] = "Guidance"
        context["main_nav"] = "guidance"
        context["web_sdk_ready"] = web_sdk_installed()
        return context
