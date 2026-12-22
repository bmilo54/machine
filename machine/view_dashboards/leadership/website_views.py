"""Leadership website lists and Secure DNS lock, limited to that account's computers."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.generic import View
from django.views.generic.edit import FormView

from apps.profiles.org import leadership_allows, leadership_desktops
from apps.virtuals.models import CloudRegion
from core.mixins import LeadershipRequiredMixin
from view_api.views import (
    AlibabaApiError,
    describe_policy,
    desktop_policy_id_from,
    fetch_desktop,
    in_region,
    leadership_policy_choices,
    leadership_region_website_access,
    lock_browser_secure_dns,
    policy_is_shared,
    refresh_desktop,
    save_desktop_websites,
    save_leadership_region_websites,
    website_access,
)
from view_dashboards.desktops.forms import (
    DesktopWebsiteForm,
    LeadershipRegionWebsiteForm,
    WebsiteRuleFormSet,
    display_websites,
    expand_websites,
    website_domains,
)
from view_dashboards.helpers import DashboardFormMixin, log_desktop


def _website_formset(request, domains):
    initial = [{"domain": domain} for domain in display_websites(domains)]
    if request.method == "POST":
        return WebsiteRuleFormSet(request.POST, prefix="websites")
    return WebsiteRuleFormSet(initial=initial, prefix="websites")


def _apply_website_domains(form, formset):
    mode = form.cleaned_data.get("website_mode") or "off"
    domains = website_domains(formset)
    if domains is None:
        return False
    if mode == "off":
        form.cleaned_data["websites"] = []
        return True
    if not domains:
        form.add_error("website_mode", "Add at least one domain, or choose no restriction.")
        return False
    form.cleaned_data["websites"] = domains
    return True


class LeadershipRegionWebsiteView(LeadershipRequiredMixin, DashboardFormMixin, FormView):
    """Add or remove whitelist and blacklist sites for this leadership's computers in one region."""

    form_class = LeadershipRegionWebsiteForm
    cancel_url_name = "view_dashboards:lead_region_list"

    def dispatch(self, request, *args, **kwargs):
        self.leadership_permission = ("regions", "view")
        return super(LeadershipRegionWebsiteView, self).dispatch(request, *args, **kwargs)

    def get_region(self):
        if getattr(self, "region", None) is not None:
            return self.region
        region = get_object_or_404(CloudRegion, pk=self.kwargs["pk"], enabled=True)
        if not self.leadership.regions.filter(pk=region.pk).exists():
            raise Http404
        self.region = region
        return region

    def _ready(self):
        if getattr(self, "_websites_loaded", False):
            return
        self._websites_loaded = True
        self.get_region()
        self.current_access = {
            "mode": "off",
            "domains": [],
            "editable": False,
            "name": "",
            "own_list": False,
            "source_policy_id": "",
        }
        self.policies = []
        try:
            self.policies = leadership_policy_choices(self.region)
            self.current_access = leadership_region_website_access(self.leadership, self.region)
        except AlibabaApiError as exc:
            messages.warning(self.request, "Could not load the policy for {}: {}".format(self.region, exc))
        source_id = self.current_access.get("source_policy_id") or ""
        if source_id and source_id not in dict(self.policies):
            self.policies.append((source_id, self.current_access.get("name") or source_id))

    def get(self, request, *args, **kwargs):
        self._ready()
        return super(LeadershipRegionWebsiteView, self).get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if not leadership_allows(self.leadership, "regions", "update"):
            raise PermissionDenied
        self._ready()
        form = self.get_form()
        formset = _website_formset(request, self.current_access["domains"])
        self.website_formset = formset
        if form.is_valid() and formset.is_valid() and _apply_website_domains(form, formset):
            return self.form_valid(form)
        return self.render_to_response(self.get_context_data(form=form, website_formset=formset))

    def get_form_kwargs(self):
        self._ready()
        kwargs = super(LeadershipRegionWebsiteView, self).get_form_kwargs()
        kwargs["policies"] = self.policies
        if not self.request.POST:
            kwargs["initial"] = {
                "policy_group_id": self.current_access.get("source_policy_id") or "",
                "website_mode": self.current_access["mode"],
            }
        return kwargs

    def get_context_data(self, **kwargs):
        context = super(LeadershipRegionWebsiteView, self).get_context_data(**kwargs)
        if "website_formset" not in context:
            context["website_formset"] = getattr(self, "website_formset", None) or _website_formset(
                self.request, self.current_access["domains"]
            )
        context["page_title"] = "Policy for {}".format(self.region)
        context["main_nav"] = "regions"
        context["submit_label"] = "Save policy"
        context["form_locked"] = not leadership_allows(self.leadership, "regions", "update")
        if context["form_locked"]:
            context["page_subtitle"] = (
                "Recording policy and website list for your computers in {} (view only). "
                "Ask the superadmin if you need regions.update."
            ).format(self.region)
        else:
            context["page_subtitle"] = (
                "Choose the recording policy and website list for your computers in {}. "
                "Other accounts are not changed. A computer with its own list, set on that computer, is not changed."
            ).format(self.region)
        return context

    def form_valid(self, form):
        mode = form.cleaned_data["website_mode"]
        domains = form.cleaned_data["websites"]
        source_id = form.cleaned_data.get("policy_group_id") or ""
        websites_changed = (
            mode != self.current_access["mode"] or domains != expand_websites(self.current_access["domains"])
        )
        policy_changed = source_id != (self.current_access.get("source_policy_id") or "")
        if not websites_changed and not policy_changed:
            messages.info(self.request, "No change to this region's policy.")
            return HttpResponseRedirect(reverse("view_dashboards:lead_region_list"))
        if websites_changed and not source_id:
            form.add_error(
                "website_mode",
                "Choose a custom recording policy before setting websites. Alibaba's default policy cannot be changed.",
            )
            return self.form_invalid(form)
        try:
            updated, skipped, failed = save_leadership_region_websites(
                self.leadership, self.region, mode, domains, source_id
            )
        except AlibabaApiError as exc:
            log_desktop(
                self.request,
                None,
                "API Error",
                details=str(exc),
                desktop_name="Region {}".format(self.region),
                region=self.region.region_id,
            )
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        log_desktop(
            self.request,
            None,
            "Update",
            old_value=self.current_access["mode"],
            new_value="{} {} {}".format(source_id or "default", mode, ", ".join(domains)),
            details="Changed the recording policy or website list for this leadership's computers in {}.".format(self.region),
            desktop_name="Region {}".format(self.region),
            region=self.region.region_id,
        )
        messages.success(
            self.request,
            "Policy saved for your computers in {}.".format(self.region),
        )
        if skipped:
            messages.info(
                self.request,
                "{} computer{} kept a list set on that computer: {}.".format(
                    len(skipped),
                    "" if len(skipped) == 1 else "s",
                    ", ".join(vm.name or vm.vm_id for vm in skipped),
                ),
            )
        if failed:
            messages.warning(
                self.request,
                "Alibaba did not apply the list to: {}.".format(
                    "; ".join("{} ({})".format(vm.name or vm.vm_id, error) for vm, error in failed)
                ),
            )
        if mode != "off":
            messages.warning(
                self.request,
                "On each Running computer, open its detail page and choose Lock Secure DNS "
                "so Chrome and Edge cannot bypass this website list.",
            )
        if not updated and not skipped and not failed:
            messages.info(
                self.request,
                "No computers in this region yet. New computers you create here will use this list.",
            )
        return HttpResponseRedirect(reverse("view_dashboards:lead_region_list"))


class LeadershipDesktopWebsiteView(LeadershipRequiredMixin, DashboardFormMixin, FormView):
    form_class = DesktopWebsiteForm
    cancel_url_name = "view_dashboards:lead_desktop_list"
    leadership_permission = ("desktops", "update")

    def dispatch(self, request, *args, **kwargs):
        self.current_access = {"mode": "off", "domains": [], "editable": False, "name": ""}
        self.shared_policy = True
        self._websites_loaded = False
        return super(LeadershipDesktopWebsiteView, self).dispatch(request, *args, **kwargs)

    def get_desktop(self):
        if getattr(self, "desktop", None) is None:
            self.desktop = get_object_or_404(leadership_desktops(self.request.user), pk=self.kwargs["pk"])
        return self.desktop

    def _load_websites(self):
        if self._websites_loaded:
            return
        self._websites_loaded = True
        self.get_desktop()
        if not self.desktop.vm_id:
            return
        try:
            cloud = fetch_desktop(self.desktop)
            policy_id = desktop_policy_id_from(cloud)
            with in_region(self.desktop.region):
                policy = describe_policy(policy_id)
            self.current_access = website_access(policy)
            self.shared_policy = policy_is_shared(self.desktop, policy_id, policy)
        except AlibabaApiError as exc:
            messages.warning(self.request, "Could not load this computer's websites: {}".format(exc))

    def get(self, request, *args, **kwargs):
        self._load_websites()
        return super(LeadershipDesktopWebsiteView, self).get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self._load_websites()
        form = self.get_form()
        formset = _website_formset(request, self.current_access["domains"])
        self.website_formset = formset
        if form.is_valid() and formset.is_valid() and _apply_website_domains(form, formset):
            return self.form_valid(form)
        return self.render_to_response(self.get_context_data(form=form, website_formset=formset))

    def get_form_kwargs(self):
        self._load_websites()
        kwargs = super(LeadershipDesktopWebsiteView, self).get_form_kwargs()
        if not self.request.POST:
            kwargs["initial"] = {"website_mode": self.current_access["mode"]}
        return kwargs

    def get_context_data(self, **kwargs):
        self.get_desktop()
        context = super(LeadershipDesktopWebsiteView, self).get_context_data(**kwargs)
        if "website_formset" not in context:
            context["website_formset"] = getattr(self, "website_formset", None) or _website_formset(
                self.request, self.current_access["domains"]
            )
        context["page_title"] = "Websites for {}".format(self.desktop.name or "this computer")
        context["main_nav"] = "desktops"
        context["submit_label"] = "Save websites"
        context["cancel_url"] = reverse("view_dashboards:lead_desktop_detail", args=[self.desktop.pk])
        if self.shared_policy:
            context["page_subtitle"] = (
                "This computer still uses the shared list. Saving copies it and applies the change only here. "
                "Other computers stay as they are."
            )
        else:
            context["page_subtitle"] = "This computer already has its own list. Saving changes only this computer."
        return context

    def form_valid(self, form):
        self.get_desktop()
        detail_url = reverse("view_dashboards:lead_desktop_detail", args=[self.desktop.pk])
        if not self.desktop.vm_id:
            form.add_error(None, "Save an Alibaba desktop ID before setting websites.")
            return self.form_invalid(form)
        mode = form.cleaned_data["website_mode"]
        domains = form.cleaned_data["websites"]
        if mode == self.current_access["mode"] and domains == expand_websites(self.current_access["domains"]):
            messages.info(self.request, "No change to this computer's websites.")
            return HttpResponseRedirect(detail_url)
        try:
            save_desktop_websites(self.desktop, mode, domains)
        except AlibabaApiError as exc:
            log_desktop(self.request, self.desktop, "API Error", details=str(exc))
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        log_desktop(
            self.request,
            self.desktop,
            "Update",
            old_value=self.current_access["mode"],
            new_value="{} {}".format(mode, ", ".join(domains)),
            details="Changed which websites this computer can open.",
        )
        messages.success(self.request, "Saved the website list for this computer only.")
        if mode != "off":
            try:
                refresh_desktop(self.desktop)
            except AlibabaApiError:
                pass
            if self.desktop.status == "Running":
                try:
                    lock_browser_secure_dns(self.desktop)
                except AlibabaApiError as exc:
                    log_desktop(self.request, self.desktop, "API Error", details=str(exc))
                    messages.warning(
                        self.request,
                        "Website list saved, but Secure DNS could not be locked: {}. "
                        "Open the computer and use Lock Secure DNS.".format(exc),
                    )
                else:
                    log_desktop(
                        self.request,
                        self.desktop,
                        "Update",
                        details="Locked Chrome and Edge Secure DNS so website lists cannot be bypassed.",
                    )
                    messages.success(
                        self.request,
                        "Secure DNS is locked on this computer. Close Chrome and Edge once, then open them again.",
                    )
            else:
                messages.warning(
                    self.request,
                    "Website list saved. Start the computer, then use Lock Secure DNS so Chrome and Edge cannot bypass the list.",
                )
        return HttpResponseRedirect(detail_url)


class LeadershipDesktopSecureDnsView(LeadershipRequiredMixin, View):
    leadership_permission = ("desktops", "update")

    def post(self, request, pk):
        vm = get_object_or_404(leadership_desktops(request.user), pk=pk)
        detail_url = reverse("view_dashboards:lead_desktop_detail", args=[pk])
        wants_json = "application/json" in (request.headers.get("Accept") or "")

        def fail(message):
            if wants_json:
                return JsonResponse({"ok": False, "detail": message}, status=400)
            messages.error(request, message)
            return HttpResponseRedirect(detail_url)

        if not vm.vm_id:
            return fail("Save an Alibaba desktop ID before locking Secure DNS.")
        try:
            lock_browser_secure_dns(vm)
        except AlibabaApiError as exc:
            log_desktop(request, vm, "API Error", details=str(exc))
            return fail(str(exc))
        log_desktop(
            request,
            vm,
            "Update",
            details="Locked Chrome and Edge Secure DNS so website lists cannot be bypassed.",
        )
        message = "Secure DNS is locked on this computer. Close Chrome and Edge once, then open them again."
        if wants_json:
            return JsonResponse({"ok": True, "detail": message})
        messages.success(request, message)
        return HttpResponseRedirect(detail_url)
