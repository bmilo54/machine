"""Send the billing overdue status and a daily billing summary to a Telegram group."""
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.virtuals.models import BillingNotice

MAX_LENGTH = 4000


class TelegramError(Exception):
    pass


def bot_token():
    return (getattr(settings, "TELEGRAM_BOT_TOKEN", "") or "").strip()


def chat_id():
    return str(getattr(settings, "TELEGRAM_CHAT_ID", "") or "").strip()


def summary_hour():
    hour = getattr(settings, "BILLING_SUMMARY_HOUR", 9)
    return min(max(int(hour), 0), 23)


def call_telegram(method, payload=None):
    token = bot_token()
    if not token:
        raise TelegramError("TELEGRAM_BOT_TOKEN is missing from local.py.")
    request = Request(
        "https://api.telegram.org/bot{}/{}".format(token, method),
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=20) as response:
            body = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8", errors="replace"))
        except ValueError:
            body = {}
        moved = (body.get("parameters") or {}).get("migrate_to_chat_id")
        if moved:
            raise TelegramError("The group has a new ID. Set TELEGRAM_CHAT_ID to {}.".format(moved)) from None
        raise TelegramError("Telegram refused: {}".format(body.get("description") or exc.code)) from None
    except (URLError, TimeoutError, ValueError):
        # The URL holds the token, so the original error is left out.
        raise TelegramError("Could not reach Telegram.") from None
    if not body.get("ok"):
        raise TelegramError("Telegram refused: {}".format(body.get("description") or "unknown error"))
    return body.get("result")


def send_message(text):
    target = chat_id()
    if not target:
        raise TelegramError("TELEGRAM_CHAT_ID is missing from local.py.")
    if len(text) > MAX_LENGTH:
        text = text[:MAX_LENGTH - 1] + "…"
    call_telegram("sendMessage", {"chat_id": target, "text": text, "disable_web_page_preview": True})


def recent_chats():
    """Chats that recently talked to the bot, so the group ID can be found."""
    found = {}
    for update in call_telegram("getUpdates") or []:
        for value in update.values():
            chat = value.get("chat") if isinstance(value, dict) else None
            if chat and chat.get("id") is not None:
                name = chat.get("title") or chat.get("username") or chat.get("first_name") or ""
                found[chat["id"]] = (chat.get("type") or "", name)
    return [(key, kind, name) for key, (kind, name) in found.items()]


def _clean(text):
    text = " ".join(str(text or "").split())
    lower = text.lower()
    if lower.startswith("eds_"):
        return "Cloud computers"
    if lower.startswith("premium bandwidth"):
        return "Internet bandwidth"
    return text


def status_text(report):
    if report.get("overdue"):
        lines = ["🔴 Billing OVERDUE"]
        if (report.get("overdue_amount") or 0) > 0:
            lines.append("Unpaid bill: {}".format(report["overdue_amount_label"]))
        if report.get("available") is not None and report["available"] < 0:
            lines.append("Available amount: {}".format(report["available_label"]))
        if report.get("locked_count"):
            lines.append("Computers expired: {}".format(report["locked_count"]))
        lines.append("Pay in the Alibaba console, then start the computers again.")
        return "\n".join(lines)
    return "🟢 Billing is no longer overdue."


def summary_text(report, heading="Billing summary"):
    lines = [
        "{} · {}".format(heading, report.get("cycle") or ""),
        "Overdue: {}".format("🔴 Yes" if report.get("overdue") else "🟢 No"),
        "",
        "This month so far: {}".format(report.get("total_label") or "—"),
        "Already charged: {}".format(report.get("paid_label") or "—"),
        "Not charged yet: {}".format(report.get("pending_label") or "—"),
        "Cash balance: {}".format(report.get("cash_label") or "—"),
    ]
    rows = report.get("rows") or []
    if rows:
        lines += ["", "By item (total / charged / not charged yet):"]
        for row in rows:
            lines.append("• {}: {} / {} / {}".format(
                _clean(row.get("product")), row["total_label"], row["paid_label"], row["pending_label"]
            ))
    return "\n".join(lines)


def notify(report, now=None, force=False):
    """Send what is due. Returns a short word for what was sent."""
    if report.get("error") or not report.get("ok"):
        raise TelegramError("Billing could not be read: {}".format(report.get("error") or "unknown error"))
    now = timezone.localtime(now or timezone.now())
    overdue = bool(report.get("overdue"))
    with transaction.atomic():
        BillingNotice.objects.get_or_create(pk=1)
        notice = BillingNotice.objects.select_for_update().get(pk=1)
        changed = overdue != notice.overdue
        due = force or (now.hour >= summary_hour() and notice.summary_on != now.date())
        if changed:
            text = status_text(report) + "\n\n" + summary_text(report)
            sent = "overdue" if overdue else "cleared"
        elif due:
            text = summary_text(report)
            if overdue:
                text = status_text(report) + "\n\n" + text
            sent = "summary"
        else:
            return ""
        send_message(text)
        notice.overdue = overdue
        if due:
            notice.summary_on = now.date()
        notice.save()
    return sent
