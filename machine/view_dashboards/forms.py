"""Root forms: login, plus re-exports from feature packages."""
from django import forms
from django.contrib.auth.forms import AuthenticationForm

from view_dashboards.forms_common import (  # noqa: F401
    end_user_queryset,
    leadership_worker_queryset,
    office_network_queryset,
    sold_type_choices,
)


class DashboardLoginForm(AuthenticationForm):
    username = forms.CharField(label="Username")

    def __init__(self, *args, **kwargs):
        super(DashboardLoginForm, self).__init__(*args, **kwargs)
        self.fields["username"].widget.attrs.update({
            "class": "login-input",
            "placeholder": "Your username",
            "autofocus": True,
        })
        self.fields["password"].widget.attrs.update({
            "class": "login-input login-input-password",
            "placeholder": "Your password",
            "id": "password",
        })


# Re-exports so existing `from view_dashboards.forms import ...` keep working.
from view_dashboards.desktops.forms import (  # noqa: E402,F401
    DesktopCreateForm,
    DesktopSpecForm,
    DesktopWebsiteForm,
    OfficeNetworkCreateForm,
    OfficeNetworkForm,
    OfficeNetworkMigrateForm,
    RegionPolicyForm,
    RegionSelectForm,
    VMProfileForm,
    VirtualMachineForm,
    WebsiteRuleForm,
    WebsiteRuleFormSet,
    display_websites,
    expand_websites,
    normalize_website,
    reserved_website,
    valid_website,
    website_domains,
    website_root,
)
from view_dashboards.leadership.forms import (  # noqa: E402,F401
    CompanyCreateForm,
    LeadershipCreateForm,
    LeadershipUpdateForm,
    permissions_from_post,
)
from view_dashboards.users.forms import (  # noqa: E402,F401
    DashboardUserCreateForm,
    DashboardUserUpdateForm,
    UserProfileDeleteForm,
    WuyingPasswordForm,
    generate_wuying_password,
    wuying_password_ok,
)
