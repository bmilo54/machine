"""Create the hidden cloud login when a worker profile is saved."""
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.profiles.models import Leadership, Profile
from view_api.views import AlibabaApiError, create_wuying_user, describe_wuying_users
from view_dashboards.users.forms import generate_wuying_password


def cloud_username_for(user):
    """Stable cloud username from the worker primary key. Unique and at least 3 characters."""
    return "u{:02d}".format(user.pk)


def is_worker_user(user):
    if user is None or not user.pk:
        return False
    if user.groups.exists():
        return False
    if Leadership.objects.filter(user=user).exists():
        return False
    return True


def provision_worker_cloud_user(profile):
    """Create the cloud login for this worker and store the username on the profile."""
    if profile.eds_end_user_id:
        return profile.eds_end_user_id
    user = profile.user
    if not is_worker_user(user):
        return ""
    email = (user.email or "").strip()
    if not email:
        raise AlibabaApiError("This user needs an email before the computer login can be created.")
    end_user_id = cloud_username_for(user)
    if Profile.objects.exclude(pk=profile.pk).filter(eds_end_user_id__iexact=end_user_id).exists():
        raise AlibabaApiError("Could not create the computer login for this user.")
    existing = describe_wuying_users()
    if end_user_id not in existing:
        display_name = user.get_full_name() or user.get_username()
        create_wuying_user(end_user_id, email, generate_wuying_password(), display_name)
    Profile.objects.filter(pk=profile.pk).update(eds_end_user_id=end_user_id)
    profile.eds_end_user_id = end_user_id
    return end_user_id


@receiver(post_save, sender=Profile)
def create_worker_cloud_user(sender, instance, created, **kwargs):
    if instance.eds_end_user_id:
        return
    if not is_worker_user(instance.user):
        return
    provision_worker_cloud_user(instance)
