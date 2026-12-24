"""App rules and the alerts raised when a worker opens one of those apps."""
from django.db.models import Q

from apps.profiles.org import leadership_allows, leadership_for, monitorable_desktops
from apps.virtuals.agent import APP_NAMES, app_label
from apps.virtuals.models import AppAlert, AppRule

# Friendly names people type, and the process names Windows reports.
ALIASES = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "firefox": "firefox",
    "telegram": "telegram",
    "whatsapp": "whatsapp",
    "wechat": "wechat",
    "weixin": "wechat",
    "teams": "ms-teams",
    "microsoft teams": "ms-teams",
    "outlook": "outlook",
    "word": "winword",
    "excel": "excel",
    "powerpoint": "powerpnt",
    "notepad": "notepad",
}


def rule_key(text):
    """The name a rule is stored under, or empty when the text cannot be a rule."""
    text = " ".join((text or "").strip().lower().replace(".exe", "").split())
    if not text or len(text) > 100:
        return ""
    if text in ALIASES:
        return ALIASES[text]
    for process, label in APP_NAMES.items():
        if text == process or text == label.lower():
            return ALIASES.get(process, process)
    if all(char.isalnum() or char in "._- " for char in text):
        return text.replace(" ", "")
    return ""


def rule_label(key):
    if key == "wechat":
        return "WeChat"
    return app_label(key) if key in APP_NAMES or key in ("chrome", "msedge", "telegram") else key


def process_key(app):
    app = (app or "").strip().lower()
    if app.endswith(".exe"):
        app = app[:-4]
    return ALIASES.get(app, app)


def rules_for(vm):
    query = Q(leadership__isnull=True)
    if vm.leadership_id:
        query |= Q(leadership_id=vm.leadership_id)
    return AppRule.objects.filter(query)


def raise_if_blocked(vm, app, title, at, previous):
    """Create one alert when the app in front becomes a blocked app. Staying on it does not alert again."""
    key = process_key(app)
    if not key:
        return
    if previous is not None and not previous.is_idle and process_key(previous.app) == key and previous.user_id == vm.user_id:
        return
    rule = next((item for item in rules_for(vm) if item.app == key or process_key(item.app) == key), None)
    if rule is None:
        return
    AppAlert.objects.create(
        virtual_machine=vm,
        user_id=vm.user_id,
        app=key,
        label=rule.label,
        title=(title or "")[:300],
        started=at,
    )


def visible_alerts(user):
    return AppAlert.objects.filter(virtual_machine__in=monitorable_desktops(user)).select_related(
        "virtual_machine", "user"
    )


def unread_count(user):
    if not user or not user.is_authenticated:
        return 0
    if user.groups.filter(name="superadmin").exists():
        return visible_alerts(user).filter(seen=False).count()
    if user.groups.filter(name="leadership").exists():
        leadership = leadership_for(user)
        if leadership_allows(leadership, "monitoring", "view"):
            return visible_alerts(user).filter(seen=False).count()
    return 0


def visible_rules(user, leadership=None):
    if leadership is None:
        return AppRule.objects.filter(leadership__isnull=True)
    return AppRule.objects.filter(Q(leadership__isnull=True) | Q(leadership=leadership))
