"""Superadmin user profile CRUD."""
from django.contrib import messages
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.http import HttpResponseRedirect
from django.urls import reverse, reverse_lazy
from django.views.generic import ListView
from django.views.generic.edit import DeleteView, FormView, UpdateView

from apps.profiles.models import Profile
from apps.virtuals.models import VirtualMachine
from core.mixins import DashboardMixin, GroupRequiredMixin
from view_api.views import AlibabaApiError, remove_wuying_user
from view_dashboards.forms_common import end_user_queryset
from view_dashboards.helpers import DashboardFormMixin, log_desktop
from view_dashboards.users.forms import DashboardUserCreateForm, DashboardUserUpdateForm


class UserProfileListView(GroupRequiredMixin, DashboardMixin, ListView):
    group_required = ["superadmin"]
    model = User
    template_name = "view_dashboards/_group_dashboard/superadmin/user_profile_list.html"
    context_object_name = "accounts"
    paginate_by = 20

    def get_queryset(self):
        return end_user_queryset().select_related("profile")

    def get_context_data(self, **kwargs):
        context = super(UserProfileListView, self).get_context_data(**kwargs)
        context["page_title"] = "Users"
        context["main_nav"] = "users"
        return context


class UserProfileCreateView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ["superadmin"]
    form_class = DashboardUserCreateForm
    page_subtitle = "Creates the dashboard account. The worker signs in here with this username and password."
    cancel_url_name = "view_dashboards:user_profile_list"

    def get_context_data(self, **kwargs):
        context = super(UserProfileCreateView, self).get_context_data(**kwargs)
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
            Profile.objects.create(user=user, created_by=self.request.user)
        except (AlibabaApiError, IntegrityError) as exc:
            user.delete()
            log_desktop(self.request, None, "API Error", details=str(exc), desktop_name=user.username)
            form.add_error(None, "Could not create this user. Try again.")
            return self.form_invalid(form)
        log_desktop(
            self.request,
            None,
            "Create user",
            details="Created the dashboard account.",
            desktop_name=user.username,
        )
        messages.success(self.request, "User created. Give them this username and dashboard password.")
        return HttpResponseRedirect(reverse("view_dashboards:user_profile_list"))


class UserProfileUpdateView(GroupRequiredMixin, DashboardFormMixin, UpdateView):
    group_required = ["superadmin"]
    model = User
    form_class = DashboardUserUpdateForm
    page_subtitle = "Update this dashboard account. Leave the password blank to keep it."
    cancel_url_name = "view_dashboards:user_profile_list"

    def get_queryset(self):
        return end_user_queryset()

    def get_context_data(self, **kwargs):
        context = super(UserProfileUpdateView, self).get_context_data(**kwargs)
        context["page_title"] = "Edit user"
        context["main_nav"] = "users"
        return context

    def form_valid(self, form):
        user = form.save()
        self.object = user
        profile = Profile.objects.filter(user=user).first()
        if profile:
            profile.modified_by = self.request.user
            profile.save(update_fields=["modified_by", "modified"])
        log_desktop(
            self.request,
            None,
            "Update",
            details="Updated the dashboard account.",
            desktop_name=user.username,
        )
        messages.success(self.request, "User updated.")
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse("view_dashboards:user_profile_list")


class UserProfileDeleteView(GroupRequiredMixin, DashboardMixin, DeleteView):
    group_required = ["superadmin"]
    model = User
    template_name = "view_dashboards/_group_dashboard/superadmin/user_profile_delete.html"
    context_object_name = "account"
    success_url = reverse_lazy("view_dashboards:user_profile_list")

    def get_queryset(self):
        return end_user_queryset()

    def dispatch(self, request, *args, **kwargs):
        if str(kwargs.get("pk")) == str(request.user.pk):
            messages.error(request, "You cannot delete the account you are signed in with.")
            return HttpResponseRedirect(reverse("view_dashboards:user_profile_list"))
        return super(UserProfileDeleteView, self).dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(UserProfileDeleteView, self).get_context_data(**kwargs)
        context["page_title"] = "Delete user"
        context["main_nav"] = "users"
        context["assigned_desktops"] = VirtualMachine.objects.filter(user=self.object).order_by("name")
        return context

    def form_valid(self, form):
        profile = Profile.objects.filter(user=self.object).first()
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
                return HttpResponseRedirect(reverse("view_dashboards:user_profile_delete", args=[self.object.pk]))
        log_desktop(
            self.request,
            None,
            "Delete user",
            details="Deleted the dashboard account.",
            desktop_name=self.object.username,
        )
        messages.success(self.request, "User deleted. Assigned desktops are now unassigned.")
        return super(UserProfileDeleteView, self).form_valid(form)
