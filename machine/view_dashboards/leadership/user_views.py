"""Leadership-scoped worker management."""
from django.contrib import messages
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.http import HttpResponseRedirect
from django.urls import reverse, reverse_lazy
from django.views.generic import ListView
from django.views.generic.edit import DeleteView, FormView, UpdateView

from apps.profiles.models import Profile
from apps.profiles.org import leadership_desktops, leadership_worker_users
from apps.virtuals.models import VirtualMachine
from core.mixins import LeadershipRequiredMixin
from view_api.views import AlibabaApiError, remove_wuying_user
from view_dashboards.helpers import DashboardFormMixin, log_desktop
from view_dashboards.users.forms import DashboardUserCreateForm, DashboardUserUpdateForm


class LeadershipUserListView(LeadershipRequiredMixin, ListView):
    leadership_permission = ("users", "view")
    model = User
    template_name = "view_dashboards/_group_dashboard/leadership/user_list.html"
    context_object_name = "accounts"
    paginate_by = 20

    def get_queryset(self):
        return leadership_worker_users(self.leadership)

    def get_context_data(self, **kwargs):
        context = super(LeadershipUserListView, self).get_context_data(**kwargs)
        context["page_title"] = "My users"
        context["main_nav"] = "users"
        return context


class LeadershipUserCreateView(LeadershipRequiredMixin, DashboardFormMixin, FormView):
    leadership_permission = ("users", "create")
    form_class = DashboardUserCreateForm
    page_subtitle = "Creates a worker account under your leadership. They sign in here with this username and password."
    cancel_url_name = "view_dashboards:lead_user_list"

    def get_context_data(self, **kwargs):
        context = super(LeadershipUserCreateView, self).get_context_data(**kwargs)
        context["page_title"] = "Add user"
        context["main_nav"] = "users"
        context["submit_label"] = "Create user"
        return context

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            user = User.objects.create_user(
                username=data["username"],
                email=data.get("email") or "",
                password=data["password"],
                first_name=data.get("first_name") or "",
                last_name=data.get("last_name") or "",
            )
        except IntegrityError:
            form.add_error("username", "A user with this username already exists.")
            return self.form_invalid(form)
        try:
            Profile.objects.create(
                user=user,
                leadership=self.leadership,
                created_by=self.request.user,
            )
        except (AlibabaApiError, IntegrityError) as exc:
            user.delete()
            log_desktop(self.request, None, "API Error", details=str(exc), desktop_name=user.username)
            form.add_error(None, "Could not create this user. Try again.")
            return self.form_invalid(form)
        log_desktop(
            self.request,
            None,
            "Create user",
            details="Leadership created the dashboard account.",
            desktop_name=user.username,
        )
        messages.success(self.request, "User created. Give them this username and dashboard password.")
        return HttpResponseRedirect(reverse("view_dashboards:lead_user_list"))


class LeadershipUserUpdateView(LeadershipRequiredMixin, DashboardFormMixin, UpdateView):
    leadership_permission = ("users", "update")
    model = User
    form_class = DashboardUserUpdateForm
    page_subtitle = "Update this worker account. Leave the password blank to keep it."
    cancel_url_name = "view_dashboards:lead_user_list"

    def get_queryset(self):
        return leadership_worker_users(self.leadership)

    def get_context_data(self, **kwargs):
        context = super(LeadershipUserUpdateView, self).get_context_data(**kwargs)
        context["page_title"] = "Edit user"
        context["main_nav"] = "users"
        return context

    def form_valid(self, form):
        user = form.save()
        self.object = user
        profile = Profile.objects.filter(user=user).first()
        if profile:
            profile.leadership = self.leadership
            profile.modified_by = self.request.user
            profile.save(update_fields=["leadership", "modified_by", "modified"])
        log_desktop(
            self.request,
            None,
            "Update",
            details="Leadership updated the dashboard account.",
            desktop_name=user.username,
        )
        messages.success(self.request, "User updated.")
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse("view_dashboards:lead_user_list")


class LeadershipUserDeleteView(LeadershipRequiredMixin, DeleteView):
    leadership_permission = ("users", "delete")
    model = User
    template_name = "view_dashboards/_group_dashboard/leadership/user_delete.html"
    context_object_name = "account"
    success_url = reverse_lazy("view_dashboards:lead_user_list")

    def get_queryset(self):
        return leadership_worker_users(self.leadership)

    def get_context_data(self, **kwargs):
        context = super(LeadershipUserDeleteView, self).get_context_data(**kwargs)
        context["page_title"] = "Delete user"
        context["main_nav"] = "users"
        context["assigned_desktops"] = leadership_desktops(self.request.user).filter(
            user=self.object
        ).order_by("name")
        return context

    def form_valid(self, form):
        profile = Profile.objects.filter(user=self.object, leadership=self.leadership).first()
        end_user_id = profile.eds_end_user_id if profile else ""
        if end_user_id:
            try:
                remove_wuying_user(end_user_id)
            except AlibabaApiError as exc:
                log_desktop(
                    self.request,
                    None,
                    "API Error",
                    details=str(exc),
                    desktop_name=self.object.username,
                )
                messages.error(self.request, "Could not delete this user. Try again.")
                return HttpResponseRedirect(reverse("view_dashboards:lead_user_delete", args=[self.object.pk]))
        VirtualMachine.objects.filter(leadership=self.leadership, user=self.object).update(user=None)
        log_desktop(
            self.request,
            None,
            "Delete user",
            details="Leadership deleted the dashboard account.",
            desktop_name=self.object.username,
        )
        messages.success(self.request, "User deleted. Your desktops assigned to them are now unassigned.")
        return super(LeadershipUserDeleteView, self).form_valid(form)
