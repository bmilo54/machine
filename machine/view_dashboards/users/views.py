"""Superadmin user profile CRUD and Wuying password views."""
from django.contrib import messages
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse, reverse_lazy
from django.views.generic import ListView
from django.views.generic.edit import DeleteView, FormView, UpdateView

from apps.profiles.models import Profile
from apps.virtuals.models import VirtualMachine
from core.mixins import DashboardMixin, GroupRequiredMixin
from view_api.views import (
    AlibabaApiError,
    change_wuying_password,
    create_wuying_user,
    describe_wuying_users,
    remove_wuying_user,
)
from view_dashboards.forms_common import end_user_queryset
from view_dashboards.helpers import (
    DashboardFormMixin,
    log_desktop,
    pop_wuying_password,
    stash_wuying_password,
)
from view_dashboards.users.forms import (
    DashboardUserCreateForm,
    DashboardUserUpdateForm,
    UserProfileDeleteForm,
    WuyingPasswordForm,
)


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

        wuying_users = {}
        context["wuying_error"] = ""
        try:
            wuying_users = describe_wuying_users()
        except AlibabaApiError as exc:
            context["wuying_error"] = str(exc)

        for account in context["accounts"]:
            try:
                profile = account.profile
            except Profile.DoesNotExist:
                profile = None
            end_user_id = profile.eds_end_user_id if profile else ""
            account.wuying = wuying_users.get(end_user_id or "")
        linked = set(
            Profile.objects.exclude(eds_end_user_id__isnull=True)
            .exclude(eds_end_user_id="")
            .values_list("eds_end_user_id", flat=True)
        )
        context["unlinked_wuying_users"] = [
            user for end_user_id, user in sorted(wuying_users.items()) if end_user_id not in linked
        ]
        context["wuying_password_once"] = pop_wuying_password(self.request)
        Profile.objects.exclude(wuying_password="").update(wuying_password="")
        return context


class UserProfileCreateView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ["superadmin"]
    form_class = DashboardUserCreateForm
    page_subtitle = (
        "Creates the dashboard account here, then the Wuying login in Alibaba. "
        "The admin site is not required."
    )
    cancel_url_name = "view_dashboards:user_profile_list"

    def get_context_data(self, **kwargs):
        context = super(UserProfileCreateView, self).get_context_data(**kwargs)
        context["page_title"] = "Add user"
        context["main_nav"] = "users"
        context["submit_label"] = "Create user"
        return context

    def form_valid(self, form):
        data = form.cleaned_data
        end_user_id = data["eds_end_user_id"]
        if data["wuying_mode"] == "create":
            try:
                existing_wuying = describe_wuying_users()
            except AlibabaApiError:
                existing_wuying = None
            if existing_wuying is not None and end_user_id in existing_wuying:
                form.add_error("eds_end_user_id", "This Wuying username already exists in Alibaba.")
                return self.form_invalid(form)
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
            if data["wuying_mode"] == "create":
                create_wuying_user(
                    end_user_id,
                    data["email"],
                    data["wuying_password"],
                    data.get("display_name") or user.get_full_name(),
                )
            elif end_user_id not in describe_wuying_users():
                user.delete()
                form.add_error("eds_end_user_id", "Alibaba has no Wuying user with this username.")
                return self.form_invalid(form)
        except AlibabaApiError as exc:
            user.delete()
            log_desktop(self.request, None, "API Error", details=str(exc), desktop_name=user.username)
            form.add_error(None, str(exc))
            return self.form_invalid(form)

        profile = Profile(user=user, eds_end_user_id=end_user_id, created_by=self.request.user)
        profile.wuying_password = ""
        try:
            profile.save()
        except IntegrityError:
            user.delete()
            form.add_error("eds_end_user_id", "This Wuying username is already used by another dashboard user.")
            return self.form_invalid(form)
        if data["wuying_mode"] == "create":
            stash_wuying_password(
                self.request,
                user.username,
                end_user_id,
                data["wuying_password"],
            )
            log_desktop(
                self.request,
                None,
                "Create user",
                new_value=end_user_id,
                details="Created the dashboard account and the Wuying user in Alibaba.",
                desktop_name=user.username,
            )
            messages.success(
                self.request,
                "User created. Copy the Wuying password now — it is shown once and is not stored.",
            )
        else:
            log_desktop(
                self.request,
                None,
                "Create user",
                new_value=end_user_id,
                details="Created the dashboard account and linked an existing Wuying user.",
                desktop_name=user.username,
            )
            messages.success(self.request, "User created and linked to the existing Wuying login.")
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
            new_value=profile.eds_end_user_id if profile else "",
            details="Updated the dashboard account.",
            desktop_name=user.username,
        )
        messages.success(self.request, "User updated.")
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse("view_dashboards:user_profile_list")


class UserProfilePasswordView(GroupRequiredMixin, DashboardFormMixin, FormView):
    group_required = ["superadmin"]
    form_class = WuyingPasswordForm
    cancel_url_name = "view_dashboards:user_profile_list"

    def dispatch(self, request, *args, **kwargs):
        self.account = get_object_or_404(end_user_queryset(), pk=kwargs["pk"])
        self.profile = get_object_or_404(Profile.objects.select_related("user"), user=self.account)
        return super(UserProfilePasswordView, self).dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super(UserProfilePasswordView, self).get_context_data(**kwargs)
        context["page_title"] = "Set Wuying password"
        context["page_subtitle"] = "Sets a new Wuying password for {} ({}) in Alibaba.".format(
            self.profile.user.username,
            self.profile.eds_end_user_id or "not linked",
        )
        context["main_nav"] = "users"
        context["submit_label"] = "Set password"
        return context

    def form_valid(self, form):
        if not self.profile.eds_end_user_id:
            form.add_error(None, "This user has no Wuying username. Edit the profile first.")
            return self.form_invalid(form)
        try:
            change_wuying_password(self.profile.eds_end_user_id, form.cleaned_data["new_password"])
        except AlibabaApiError as exc:
            log_desktop(
                self.request,
                None,
                "API Error",
                details=str(exc),
                desktop_name=self.profile.user.username,
            )
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        if self.profile.wuying_password:
            self.profile.wuying_password = ""
            self.profile.save(update_fields=["wuying_password", "modified"])
        stash_wuying_password(
            self.request,
            self.profile.user.username,
            self.profile.eds_end_user_id,
            form.cleaned_data["new_password"],
        )
        log_desktop(
            self.request,
            None,
            "Set password",
            details="Set a new Wuying password for {}.".format(self.profile.eds_end_user_id),
            desktop_name=self.profile.user.username,
        )
        messages.success(
            self.request,
            "New Wuying password set for {}. Copy it now — it is shown once and is not stored.".format(
                self.profile.eds_end_user_id,
            ),
        )
        return HttpResponseRedirect(reverse("view_dashboards:user_profile_list"))


class UserProfileDeleteView(GroupRequiredMixin, DashboardMixin, DeleteView):
    group_required = ["superadmin"]
    model = User
    form_class = UserProfileDeleteForm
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
        context["profile"] = Profile.objects.filter(user=self.object).first()
        context["assigned_desktops"] = VirtualMachine.objects.filter(user=self.object).order_by("name")
        return context

    def form_valid(self, form):
        profile = Profile.objects.filter(user=self.object).first()
        end_user_id = profile.eds_end_user_id if profile else ""
        remove = form.cleaned_data["wuying_action"] == "remove" and end_user_id
        if remove:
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
                form.add_error(None, str(exc))
                return self.form_invalid(form)

        log_desktop(
            self.request,
            None,
            "Delete user",
            old_value=end_user_id or "",
            details=(
                "Deleted the dashboard account and the Wuying user in Alibaba."
                if remove
                else "Deleted the dashboard account. The Wuying user is still in Alibaba."
            ),
            desktop_name=self.object.username,
        )
        if remove:
            messages.success(
                self.request,
                "User deleted here and in Alibaba. Assigned desktops are now unassigned.",
            )
        else:
            messages.success(self.request, "User deleted. Assigned desktops are now unassigned.")
        return super(UserProfileDeleteView, self).form_valid(form)
