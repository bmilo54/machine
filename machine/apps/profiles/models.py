from django.contrib.auth.models import User
from django.db import models

from core.abstract_models import TimeStampedModel


# Defaults for step 4 (superadmin tunes these). Specs and networking stay off.
DEFAULT_LEADERSHIP_PERMISSIONS = {
    "desktops": {"view": True, "create": True, "update": True, "delete": True},
    "users": {"view": True, "create": True, "update": True, "delete": True},
    "regions": {"view": True, "update": True},
    "specs": {"view": True, "update": False},
    "networking": {"view": False, "update": False},
    "recordings": {"view": True, "create": False, "update": False, "delete": False},
    "reports": {"view": True, "create": False, "update": False, "delete": False},
    "monitoring": {"view": True, "create": False, "update": False, "delete": False},
}


class Company(TimeStampedModel):
    """A customer / tenant. One company can have many leadership accounts."""

    name = models.CharField(max_length=255, unique=True)
    slug = models.SlugField(max_length=100, unique=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = "Company"
        verbose_name_plural = "Companies"
        ordering = ["name"]

    def __str__(self):
        return self.name


class Leadership(TimeStampedModel):
    """A leadership login that manages its own desktops under one company."""

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="leaderships",
    )
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="leadership",
    )
    display_name = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)
    permissions = models.JSONField(default=dict, blank=True)
    # Regions this leadership may use when creating / moving computers.
    # Leadership picks freely; picking a region that is off turns it on (open_regions).
    regions = models.ManyToManyField(
        "virtuals.CloudRegion",
        blank=True,
        related_name="leaderships",
        help_text="Enabled regions this leadership can use for office networks and desktops.",
    )

    class Meta:
        verbose_name = "Leadership"
        verbose_name_plural = "Leaderships"
        ordering = ["company__name", "display_name", "user__username"]

    def __str__(self):
        label = self.display_name or self.user.get_username()
        return "{} · {}".format(self.company.name, label)

    def save(self, *args, **kwargs):
        from apps.profiles.org import normalize_permissions
        self.permissions = normalize_permissions(self.permissions)
        if not self.display_name and self.user_id:
            self.display_name = self.user.get_username()
        super(Leadership, self).save(*args, **kwargs)


class LeadershipRegionPolicy(TimeStampedModel):
    """Recording policy and website list for one leadership account in one region."""

    leadership = models.ForeignKey(
        Leadership,
        on_delete=models.CASCADE,
        related_name="region_policies",
    )
    region = models.ForeignKey(
        "virtuals.CloudRegion",
        on_delete=models.CASCADE,
        related_name="leadership_policies",
    )
    policy_group_id = models.CharField(max_length=100)
    policy_group_name = models.CharField(max_length=255, blank=True)
    source_policy_group_id = models.CharField(max_length=100, blank=True)
    source_policy_group_name = models.CharField(max_length=255, blank=True)

    class Meta:
        verbose_name = "Leadership region policy"
        verbose_name_plural = "Leadership region policies"
        constraints = [
            models.UniqueConstraint(
                fields=["leadership", "region"],
                name="unique_leadership_region_policy",
            ),
        ]

    def __str__(self):
        return "{} · {}".format(self.leadership, self.region)


class Profile(TimeStampedModel):
    """
    Django 用户与阿里云无影终端用户的对应关系。
    分配桌面时, API 使用 eds_end_user_id, 而不是 Django 用户名。
    """
    user = models.OneToOneField(User, on_delete=models.CASCADE, verbose_name="User", related_name="profile")
    eds_end_user_id = models.CharField(
        verbose_name="EDS End User ID",
        max_length=128,
        unique=True,
        null=True,
        blank=True,
        help_text="Alibaba EDS end user ID used when assigning a desktop",
    )
    wuying_password = models.CharField(
        verbose_name="Wuying password",
        max_length=15,
        blank=True,
        help_text="Unused. New Wuying passwords are shown once in the session and are not kept here.",
    )
    # Worker belongs to a leadership account (set when leadership creates/manages the user).
    leadership = models.ForeignKey(
        Leadership,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="worker_profiles",
    )

    class Meta:
        verbose_name = "Profile"
        verbose_name_plural = "Profiles"

    def __str__(self):
        return str(self.user)
