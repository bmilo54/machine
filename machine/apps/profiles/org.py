"""Helpers for Company → Leadership ownership and permission checks."""

from copy import deepcopy

from apps.profiles.models import DEFAULT_LEADERSHIP_PERMISSIONS, Leadership
from apps.virtuals.models import ActivityLog, VirtualMachine


# Modules superadmin can toggle for a leadership account.
# Specs update and networking update (premium bandwidth / Mbps) are always denied.
# Leadership may still assign VMs to office networks via desktops.update.
PERMISSION_MODULES = (
    ("desktops", "Desktops", ("view", "create", "update", "delete")),
    ("users", "Users", ("view", "create", "update", "delete")),
    ("regions", "Regions on desktops", ("view", "update")),
    ("specs", "Computer specifications", ("view", "update")),
    ("networking", "Networking", ("view", "update")),
    ("recordings", "Recordings", ("view",)),
    ("reports", "Reports", ("view",)),
    ("monitoring", "Live monitoring", ("view",)),
)

# Actions that superadmin cannot grant.
LOCKED_PERMISSIONS = {
    "specs": {"update": False},
    "networking": {"update": False},
}


def normalize_permissions(raw=None):
    """Merge saved permissions with defaults and apply locked rules."""
    base = deepcopy(DEFAULT_LEADERSHIP_PERMISSIONS)
    incoming = raw if isinstance(raw, dict) else {}
    for module, _label, actions in PERMISSION_MODULES:
        current = incoming.get(module) if isinstance(incoming.get(module), dict) else {}
        slot = dict(base.get(module) or {})
        for action in actions:
            if action in current:
                slot[action] = bool(current[action])
        locked = LOCKED_PERMISSIONS.get(module) or {}
        for action, value in locked.items():
            slot[action] = value
        base[module] = slot
    return base


def leadership_allows(leadership, module, action):
    if leadership is None or not leadership.is_active:
        return False
    perms = normalize_permissions(leadership.permissions)

    return bool((perms.get(module) or {}).get(action))


def apply_locked_permissions(permissions):
    return normalize_permissions(permissions)


def leadership_for(user):
    """Return the Leadership row for this login, or None."""
    if not user or not getattr(user, "is_authenticated", False):
        return None
    return getattr(user, "leadership", None) or Leadership.objects.filter(user=user, is_active=True).select_related(
        "company"
    ).first()


def is_leadership_user(user):
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if user.groups.filter(name="leadership").exists():
        return True
    return Leadership.objects.filter(user=user, is_active=True).exists()


def leadership_desktops(user):
    """Desktops owned by this leadership account."""
    leadership = leadership_for(user)
    if leadership is None:
        return VirtualMachine.objects.none()
    return VirtualMachine.objects.filter(leadership=leadership).select_related(
        "user", "user__profile", "current_profile", "leadership", "leadership__company"
    )


def cloud_id_from_user_param(raw, profiles):
    """Map a dashboard user id from a filter to the hidden cloud username."""
    raw = (raw or "").strip()
    if not raw:
        return "", ""
    for profile in profiles:
        user_id = getattr(profile, "user_id", None) or getattr(getattr(profile, "user", None), "pk", None)
        if str(user_id) == raw:
            return raw, profile.eds_end_user_id or ""
        if profile.eds_end_user_id == raw:
            return str(user_id or ""), profile.eds_end_user_id
    return "", ""


def leadership_worker_users(leadership):
    """Dashboard end-user accounts linked to this leadership."""
    from django.contrib.auth.models import User

    if leadership is None:
        return User.objects.none()
    return (
        User.objects.filter(groups__isnull=True, profile__leadership=leadership)
        .select_related("profile")
        .distinct()
        .order_by("username")
    )


def leadership_activity(leadership):
    """Activity done by this leadership account and its workers. Superadmin actions stay hidden."""
    if leadership is None:
        return ActivityLog.objects.none()
    actor_ids = [leadership.user_id] + list(
        leadership_worker_users(leadership).values_list("pk", flat=True)
    )
    return ActivityLog.objects.filter(actor_id__in=actor_ids)


def is_superadmin_user(user):
    if not user or not getattr(user, "is_authenticated", False):
        return False
    return user.groups.filter(name="superadmin").exists()


def monitorable_desktops(user):
    """
    Desktops this login may live-monitor.
    Superadmin: all cloud desktops. Leadership: only their own, if monitoring.view is on.
    """
    empty = VirtualMachine.objects.none()
    if not user or not getattr(user, "is_authenticated", False):
        return empty
    base = VirtualMachine.objects.exclude(vm_id="").exclude(vm_id__isnull=True).select_related(
        "user", "user__profile", "current_profile", "leadership", "leadership__company"
    )
    if is_superadmin_user(user):
        return base
    if not is_leadership_user(user):
        return empty
    leadership = leadership_for(user)
    if not leadership_allows(leadership, "monitoring", "view"):
        return empty
    return base.filter(leadership=leadership)


def can_monitor_desktop(user, vm):
    if vm is None or not getattr(vm, "pk", None):
        return False
    return monitorable_desktops(user).filter(pk=vm.pk).exists()


def company_desktops(company):
    return VirtualMachine.objects.filter(leadership__company=company)


def default_company():
    """Internal owner row used when leadership accounts are created without a company step."""
    from apps.profiles.models import Company

    company, _ = Company.objects.get_or_create(
        slug="pilot",
        defaults={"name": "Pilot", "is_active": True},
    )
    return company


def default_leadership():
    """
    While only one customer is live, new / synced desktops without an owner
    fall under the Pilot leadership account.
    """
    qs = Leadership.objects.filter(is_active=True).select_related("company")
    pilot = qs.filter(company__slug="pilot").order_by("id").first()
    if pilot is not None:
        return pilot
    if qs.count() == 1:
        return qs.first()
    return None


def ensure_vm_leadership(vm):
    """Attach a default leadership when a desktop has none yet."""
    if vm is None or vm.leadership_id:
        return vm
    leadership = default_leadership()
    if leadership is None:
        return vm
    vm.leadership = leadership
    vm.save(update_fields=["leadership", "modified"])
    return vm
