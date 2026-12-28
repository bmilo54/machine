"""Monitoring program inside the cloud computers: its key, its reports and the daily totals."""
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import DurationField, ExpressionWrapper, F, Sum, Value
from django.db.models.functions import Greatest, Least
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from apps.virtuals.models import AgentDevice, AgentSpan

AGENT_FOLDER = settings.BASE_DIR / "agent"
IDLE_AFTER_SECONDS = 120
# A longer silence than this is a gap (computer off, signed out), not work time.
MAX_GAP = timedelta(seconds=30)
ONLINE_WITHIN = timedelta(seconds=60)
MAX_SAMPLES = 200
MAX_AGE_SECONDS = 900

APP_NAMES = {
    "applicationframehost": "Windows app",
    "chrome": "Google Chrome",
    "cmd": "Command Prompt",
    "excel": "Excel",
    "explorer": "File Explorer",
    "firefox": "Firefox",
    "lockapp": "Lock screen",
    "msedge": "Microsoft Edge",
    "ms-teams": "Microsoft Teams",
    "notepad": "Notepad",
    "olk": "Outlook",
    "outlook": "Outlook",
    "powerpnt": "PowerPoint",
    "powershell": "PowerShell",
    "telegram": "Telegram",
    "wechat": "WeChat",
    "weixin": "WeChat",
    "whatsapp": "WhatsApp",
    "winword": "Word",
}


def app_label(app):
    return APP_NAMES.get((app or "").lower(), app or "No window")


def agent_token(vm):
    """Key for one computer. Built from SECRET_KEY, so it never has to be stored."""
    return salted_hmac("machine.agent", "{}:{}".format(vm.pk, vm.vm_id), algorithm="sha256").hexdigest()


def device_for(vm_id, token):
    """The registered program for this computer, or None when the key is wrong or it was removed."""
    if not vm_id or not token:
        return None
    device = AgentDevice.objects.select_related("virtual_machine").filter(virtual_machine__vm_id=vm_id).first()
    if device is None or not constant_time_compare(token, agent_token(device.virtual_machine)):
        return None
    return device


def agent_script(name, **values):
    text = (AGENT_FOLDER / name).read_text(encoding="ascii")
    for key, value in values.items():
        # Values go inside single quotes in PowerShell, where '' means one quote.
        text = text.replace("__{}__".format(key.upper()), str(value).replace("'", "''"))
    return text


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0 <= number < 10 ** 9 else None


def _clean(value, limit):
    return str(value or "").replace("\x00", "").strip()[:limit]


def read_samples(raw, now):
    """Turn the reported ages into times, oldest first. Skips anything malformed."""
    samples = []
    for item in (raw if isinstance(raw, list) else [])[-MAX_SAMPLES:]:
        if not isinstance(item, dict):
            continue
        age, idle = _number(item.get("age")), _number(item.get("idle"))
        if age is None or idle is None or age > MAX_AGE_SECONDS:
            continue
        samples.append({
            "at": now - timedelta(seconds=age),
            "app": _clean(item.get("app"), 100),
            "title": _clean(item.get("title"), 300),
            "is_idle": idle >= IDLE_AFTER_SECONDS,
        })
    samples.sort(key=lambda sample: sample["at"])
    return samples


@transaction.atomic
def record_samples(device, raw, now=None):
    """Save one report. Samples that did not change anything only make the last stretch longer."""
    now = now or timezone.now()
    device = AgentDevice.objects.select_for_update().select_related("virtual_machine").get(pk=device.pk)
    vm = device.virtual_machine
    samples = read_samples(raw, now)
    span = AgentSpan.objects.filter(virtual_machine=vm).order_by("-ended", "-pk").first()
    for sample in samples:
        at = sample["at"]
        if span is not None and at <= span.ended:
            continue  # Already saved: the program sent it again after a lost reply.
        joined = span is not None and at - span.ended <= MAX_GAP
        same = joined and (span.app, span.title, span.is_idle, span.user_id) == (
            sample["app"], sample["title"], sample["is_idle"], vm.user_id
        )
        if same:
            span.ended = at
            if not sample["is_idle"]:
                span.save()
                from apps.virtuals.alerts import raise_if_blocked
                raise_if_blocked(vm, sample["app"], sample["title"], at)
            continue
        previous_end = span.ended if joined else at
        if span is not None:
            span.save()
        span = AgentSpan(
            virtual_machine=vm,
            user_id=vm.user_id,
            app=sample["app"],
            title=sample["title"],
            is_idle=sample["is_idle"],
            started=previous_end,
            ended=at,
        )
        if not sample["is_idle"]:
            span.save()
            from apps.virtuals.alerts import raise_if_blocked
            raise_if_blocked(vm, sample["app"], sample["title"], at)
    if span is not None and samples:
        span.save()
        latest = samples[-1]
        device.app, device.title, device.is_idle = latest["app"], latest["title"], latest["is_idle"]
    device.last_seen = now
    device.save(update_fields=["app", "title", "is_idle", "last_seen", "modified"])
    return device


def is_online(device, now=None):
    return bool(device and device.last_seen and (now or timezone.now()) - device.last_seen <= ONLINE_WITHIN)


def idle_since(device):
    """When this computer's current idle stretch began."""
    vm = device.virtual_machine
    spans = AgentSpan.objects.filter(virtual_machine=vm)
    last_active = spans.filter(is_idle=False).order_by("-ended", "-pk").values_list("ended", flat=True).first()
    if last_active is not None:
        spans = spans.filter(ended__gte=last_active)
    since = None
    for span in spans.filter(is_idle=True).order_by("-ended", "-pk").only("started", "ended").iterator(chunk_size=50):
        if since is not None and since - span.ended > MAX_GAP:
            break
        since = span.started
    return since or device.last_seen


def idle_devices(desktops, now=None):
    """Online computers that are idle right now."""
    now = now or timezone.now()
    return AgentDevice.objects.filter(
        virtual_machine__in=desktops,
        is_idle=True,
        last_seen__gte=now - ONLINE_WITHIN,
    ).select_related("virtual_machine", "virtual_machine__user")


def day_bounds(day):
    zone = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(day, time.min), zone)
    return start, timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min), zone)


def day_spans(desktops, day):
    """Stretches that touch this day, each with the part that falls inside it as `length`."""
    start, end = day_bounds(day)
    return AgentSpan.objects.filter(virtual_machine__in=desktops, ended__gt=start, started__lt=end).annotate(
        length=ExpressionWrapper(
            Least(F("ended"), Value(end)) - Greatest(F("started"), Value(start)),
            output_field=DurationField(),
        )
    )


def day_totals(desktops, day):
    """Per computer: active time, idle time, and active time in each app, longest first."""
    totals = {}
    rows = day_spans(desktops, day).order_by().values("virtual_machine_id", "app", "is_idle").annotate(
        total=Sum("length")
    )
    for row in rows:
        entry = totals.setdefault(
            row["virtual_machine_id"], {"active": timedelta(), "idle": timedelta(), "apps": {}}
        )
        if row["is_idle"]:
            entry["idle"] += row["total"]
            continue
        entry["active"] += row["total"]
        label = app_label(row["app"])
        entry["apps"][label] = entry["apps"].get(label, timedelta()) + row["total"]
    for entry in totals.values():
        entry["apps"] = sorted(entry["apps"].items(), key=lambda pair: pair[1], reverse=True)
    return totals
