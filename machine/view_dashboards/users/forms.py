"""Forms for dashboard end-user (worker) accounts."""
import re
import secrets
import string

from django import forms
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator as DjangoUnicodeUsernameValidator
from django.core.exceptions import ValidationError as DjangoValidationError

from apps.profiles.models import Profile

WUYING_MODE_CHOICES = [
    ("create", "Create a new Wuying user in Alibaba"),
    ("link", "Link a Wuying user that already exists"),
]

WUYING_PASSWORD_RULE = "Use at least 10 characters with 3 of: uppercase, lowercase, digits, symbols. No spaces."


def wuying_password_ok(password):
    kinds = sum((
        any(char.isupper() for char in password),
        any(char.islower() for char in password),
        any(char.isdigit() for char in password),
        any(not char.isalnum() for char in password),
    ))
    return len(password) >= 10 and kinds >= 3 and " " not in password


def generate_wuying_password(length=12):
    groups = (string.ascii_uppercase, string.ascii_lowercase, string.digits, "!@#$%&*-_")
    chars = [secrets.choice(group) for group in groups]
    pool = "".join(groups)
    chars.extend(secrets.choice(pool) for _ in range(length - len(chars)))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


class DashboardUserCreateForm(forms.Form):
    username = forms.CharField(
        label="Username",
        max_length=150,
        help_text="Used to sign in to this dashboard. Must be unique across the whole dashboard. 150 characters or fewer.",
    )
    first_name = forms.CharField(label="First name", required=False, max_length=150)
    last_name = forms.CharField(label="Last name", required=False, max_length=150)
    email = forms.EmailField(
        label="Email",
        required=False,
        help_text="Alibaba sends desktop notices here when you create a new Wuying user.",
    )
    password = forms.CharField(
        label="Dashboard password",
        widget=forms.PasswordInput(render_value=False),
        help_text="Password for this dashboard. It is separate from the Wuying password.",
    )
    confirm_password = forms.CharField(
        label="Type the dashboard password again",
        widget=forms.PasswordInput(render_value=False),
    )
    wuying_mode = forms.ChoiceField(
        label="Wuying account",
        choices=WUYING_MODE_CHOICES,
        initial="create",
    )
    eds_end_user_id = forms.CharField(
        label="Wuying username",
        max_length=24,
        help_text="3 to 24 lowercase letters, digits, or underscores. Must be unique for the whole Alibaba account and this dashboard.",
    )
    wuying_password = forms.CharField(
        label="Wuying password",
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text="Leave empty and the dashboard makes a 12 character password. It is shown once after save, then not stored.",
    )
    display_name = forms.CharField(label="Wuying display name", required=False, max_length=64)

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        DjangoUnicodeUsernameValidator()(username)
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("A user with this username already exists.")
        return username

    def clean_eds_end_user_id(self):
        end_user_id = (self.cleaned_data.get("eds_end_user_id") or "").strip()
        if not re.fullmatch(r"[a-z0-9_]{3,24}", end_user_id):
            raise forms.ValidationError("Use 3 to 24 lowercase letters, digits, or underscores.")
        if Profile.objects.filter(eds_end_user_id__iexact=end_user_id).exists():
            raise forms.ValidationError("This Wuying username is already used by another dashboard user.")
        return end_user_id

    def clean(self):
        cleaned = super(DashboardUserCreateForm, self).clean()
        password = cleaned.get("password") or ""
        if password and password != cleaned.get("confirm_password"):
            self.add_error("confirm_password", "The two dashboard passwords do not match.")
        if password:
            try:
                validate_password(
                    password,
                    User(username=cleaned.get("username") or "", email=cleaned.get("email") or ""),
                )
            except DjangoValidationError as exc:
                self.add_error("password", exc.messages)
        if cleaned.get("wuying_mode") != "create":
            return cleaned
        if not cleaned.get("email"):
            self.add_error("email", "Alibaba needs an email for a new Wuying user.")
        if not cleaned.get("wuying_password"):
            cleaned["wuying_password"] = generate_wuying_password()
        elif not wuying_password_ok(cleaned["wuying_password"]):
            self.add_error("wuying_password", WUYING_PASSWORD_RULE)
        return cleaned


class DashboardUserUpdateForm(forms.ModelForm):
    password = forms.CharField(
        label="New dashboard password",
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text="Leave blank to keep the current password.",
    )
    confirm_password = forms.CharField(
        label="Type the new dashboard password again",
        required=False,
        widget=forms.PasswordInput(render_value=False),
    )
    eds_end_user_id = forms.CharField(
        label="Wuying username",
        required=False,
        max_length=24,
        help_text="3 to 24 lowercase letters, digits, or underscores. Leave empty if this account has no Wuying login.",
    )

    class Meta:
        model = User
        fields = ("username", "first_name", "last_name", "email")

    def __init__(self, *args, **kwargs):
        super(DashboardUserUpdateForm, self).__init__(*args, **kwargs)
        profile = Profile.objects.filter(user=self.instance).first()
        if profile and profile.eds_end_user_id:
            self.fields["eds_end_user_id"].initial = profile.eds_end_user_id

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        DjangoUnicodeUsernameValidator()(username)
        if User.objects.exclude(pk=self.instance.pk).filter(username__iexact=username).exists():
            raise forms.ValidationError("A user with this username already exists.")
        return username

    def clean_eds_end_user_id(self):
        end_user_id = (self.cleaned_data.get("eds_end_user_id") or "").strip()
        if not end_user_id:
            return ""
        if not re.fullmatch(r"[a-z0-9_]{3,24}", end_user_id):
            raise forms.ValidationError("Use 3 to 24 lowercase letters, digits, or underscores.")
        if Profile.objects.exclude(user=self.instance).filter(eds_end_user_id__iexact=end_user_id).exists():
            raise forms.ValidationError("This Wuying username is already used by another dashboard user.")
        return end_user_id

    def clean(self):
        cleaned = super(DashboardUserUpdateForm, self).clean()
        password = cleaned.get("password") or ""
        if password or cleaned.get("confirm_password"):
            if password != cleaned.get("confirm_password"):
                self.add_error("confirm_password", "The two dashboard passwords do not match.")
            elif password:
                try:
                    validate_password(password, self.instance)
                except DjangoValidationError as exc:
                    self.add_error("password", exc.messages)
        return cleaned

    def save(self, commit=True):
        user = super(DashboardUserUpdateForm, self).save(commit=False)
        password = self.cleaned_data.get("password") or ""
        if password:
            user.set_password(password)
        if commit:
            user.save()
            end_user_id = self.cleaned_data.get("eds_end_user_id") or None
            profile = Profile.objects.filter(user=user).first()
            if profile:
                profile.eds_end_user_id = end_user_id
                profile.save(update_fields=["eds_end_user_id", "modified"])
            elif end_user_id:
                Profile.objects.create(user=user, eds_end_user_id=end_user_id)
        return user


class UserProfileDeleteForm(forms.Form):
    wuying_action = forms.ChoiceField(
        label="Wuying login in Alibaba",
        choices=[
            ("remove", "Also delete the Wuying user in Alibaba"),
            ("keep", "Keep it in Alibaba, only unlink here"),
        ],
        initial="remove",
        widget=forms.Select(attrs={"class": "form-select"}),
    )


class WuyingPasswordForm(forms.Form):
    new_password = forms.CharField(
        label="New Wuying password",
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text="Leave both boxes empty and the dashboard makes a 12 character password.",
    )
    confirm_password = forms.CharField(
        label="Type it again",
        required=False,
        widget=forms.PasswordInput(render_value=False),
    )

    def clean(self):
        cleaned_data = super(WuyingPasswordForm, self).clean()
        password = cleaned_data.get("new_password") or ""
        if not password and not cleaned_data.get("confirm_password"):
            cleaned_data["new_password"] = generate_wuying_password()
            return cleaned_data
        if password and not wuying_password_ok(password):
            self.add_error("new_password", WUYING_PASSWORD_RULE)
        if password and password != cleaned_data.get("confirm_password"):
            self.add_error("confirm_password", "The two passwords do not match.")
        return cleaned_data
