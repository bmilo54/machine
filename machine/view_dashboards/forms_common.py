"""Shared queryset helpers for dashboard forms."""
from django.contrib.auth.models import User

from apps.virtuals.choices import DESKTOP_TYPE_CHOICES
from apps.virtuals.models import CloudRegion, OfficeNetwork


def office_network_queryset():
    return (
        OfficeNetwork.objects.filter(region__enabled=True)
        .exclude(status="Missing")
        .select_related("region")
        .order_by("region__name", "name", "directory_id")
    )


def leadership_region_queryset(leadership):
    """Globally enabled regions this leadership has selected."""
    if leadership is None:
        return CloudRegion.objects.filter(enabled=True).order_by("name", "region_id")
    return leadership.regions.filter(enabled=True).order_by("name", "region_id")


def leadership_office_network_queryset(leadership, include_directory_id=None):
    """
    Office networks in regions this leadership selected.
    Bandwidth stays superadmin-only; leadership only assigns VMs to these networks.
    """
    base = office_network_queryset()
    if leadership is None:
        return base
    region_ids = list(leadership.regions.filter(enabled=True).values_list("pk", flat=True))
    qs = base.filter(region_id__in=region_ids)
    if include_directory_id:
        qs = (qs | OfficeNetwork.objects.filter(directory_id=include_directory_id)).distinct()
    return qs.select_related("region").order_by("region__name", "name", "directory_id")


def sold_type_choices(desktop_types):
    """DESKTOP_TYPE_CHOICES limited to the types one office network sells."""
    if not desktop_types:
        return DESKTOP_TYPE_CHOICES
    choices = []
    for group, options in DESKTOP_TYPE_CHOICES:
        kept = [option for option in options if option[0] in desktop_types]
        if kept:
            choices.append((group, kept))
    return choices


def end_user_queryset():
    return User.objects.filter(groups__isnull=True).distinct().order_by("username")


def leadership_worker_queryset(leadership, include_user_id=None):
    """Workers linked to this leadership, plus an already-assigned user if needed."""
    qs = end_user_queryset()
    if leadership is None:
        return qs
    from django.db.models import Q
    filt = Q(profile__leadership=leadership)
    if include_user_id:
        filt = filt | Q(pk=include_user_id)
    return qs.filter(filt).distinct().order_by("username")
