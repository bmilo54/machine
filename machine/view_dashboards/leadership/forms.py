"""Forms for companies and leadership accounts."""
from django import forms
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator as DjangoUnicodeUsernameValidator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.text import slugify

from apps.profiles.models import Company, Leadership
from apps.profiles.org import LOCKED_PERMISSIONS, PERMISSION_MODULES, normalize_permissions

class CompanyCreateForm(forms.Form):
    name = forms.CharField(label="Company name", max_length=255)

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Enter a company name.")
        if Company.objects.filter(name__iexact=name).exists():
            raise forms.ValidationError("A company with this name already exists.")
        return name

    def clean(self):
        cleaned = super(CompanyCreateForm, self).clean()
        name = cleaned.get("name") or ""
        slug = slugify(name) or "company"
        base = slug
        index = 2
        while Company.objects.filter(slug=slug).exists():
            slug = "{}-{}".format(base, index)
            index += 1
        cleaned["slug"] = slug
        return cleaned


class LeadershipCreateForm(forms.Form):
    username = forms.CharField(
        label="Login username",
        max_length=150,
        help_text="Used to sign in to this dashboard.",
    )
    display_name = forms.CharField(label="Display name", required=False, max_length=255)
    password = forms.CharField(label="Password", widget=forms.PasswordInput(render_value=False))
    confirm_password = forms.CharField(
        label="Type the password again",
        widget=forms.PasswordInput(render_value=False),
    )

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        DjangoUnicodeUsernameValidator()(username)
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("A user with this username already exists.")
        return username

    def clean(self):
        cleaned = super(LeadershipCreateForm, self).clean()
        password = cleaned.get("password") or ""
        if password and password != cleaned.get("confirm_password"):
            self.add_error("confirm_password", "The two passwords do not match.")
        if password:
            try:
                validate_password(password, User(username=cleaned.get("username") or ""))
            except DjangoValidationError as exc:
                self.add_error("password", exc.messages)
        return cleaned


class LeadershipUpdateForm(forms.Form):
    display_name = forms.CharField(label="Display name", required=False, max_length=255)
    is_active = forms.BooleanField(label="Active", required=False)
    password = forms.CharField(
        label="New password",
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text="Leave blank to keep the current password.",
    )
    confirm_password = forms.CharField(
        label="Type the new password again",
        required=False,
        widget=forms.PasswordInput(render_value=False),
    )

    def __init__(self, *args, **kwargs):
        self.leadership = kwargs.pop("leadership", None)
        kwargs.pop("permissions", None)
        super(LeadershipUpdateForm, self).__init__(*args, **kwargs)

    def clean(self):
        cleaned = super(LeadershipUpdateForm, self).clean()
        password = cleaned.get("password") or ""
        if password and password != cleaned.get("confirm_password"):
            self.add_error("confirm_password", "The two passwords do not match.")
        if password:
            user = self.leadership.user if self.leadership else User(username="leadership")
            try:
                validate_password(password, user)
            except DjangoValidationError as exc:
                self.add_error("password", exc.messages)
        return cleaned


def permissions_from_post(post_data, current=None):
    """Read perm_* checkboxes from POST and keep locked actions off."""
    raw = {}
    current = normalize_permissions(current)
    for module, _label, actions in PERMISSION_MODULES:
        raw[module] = {}
        for action in actions:
            locked = (LOCKED_PERMISSIONS.get(module) or {}).get(action)
            if locked is not None:
                raw[module][action] = locked
            else:
                field_name = "perm_{}_{}".format(module, action)
                raw[module][action] = field_name in post_data
        # Keep any known keys that are not editable actions.
        for key, value in (current.get(module) or {}).items():
            if key not in raw[module]:
                raw[module][key] = value
    return normalize_permissions(raw)