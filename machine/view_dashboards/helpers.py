"""Shared dashboard helpers used by desktops, leadership, reports, and root views."""
import logging
import re
from datetime import timedelta

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.db.models import Q
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.timezone import localtime

from apps.virtuals.choices import DESKTOP_TYPE_SPECS, desktop_type_label, spec_summary
from apps.virtuals.models import ActivityLog, CloudRegion, OfficeNetwork, VMProfile, VirtualMachine
from core.mixins import DashboardMixin
from view_api.views import (
    AlibabaApiError,
    apply_desktop,
    bandwidth_state,
    describe_desktops,
    describe_usage_events,
    desktop_hourly_price,
    enabled_networks,
    parse_alibaba_time,
    query_account_balance,
    query_bill_overview,
    query_bill_statuses,
    write_log,
)

WUYING_PASSWORD_ONCE_KEY = "wuying_password_once"


def stash_wuying_password(request, label, username, password):
    """Keep a new Wuying password in the session once. It is not stored on the profile."""
    request.session[WUYING_PASSWORD_ONCE_KEY] = {
        "label": label or "",
        "username": username or "",
        "password": password or "",
    }


def pop_wuying_password(request):
    return request.session.pop(WUYING_PASSWORD_ONCE_KEY, None)

LEADERSHIP_PASSWORD_ONCE_KEY = "leadership_password_once"


def stash_leadership_password(request, label, username, password):
    request.session[LEADERSHIP_PASSWORD_ONCE_KEY] = {
        "label": label or "",
        "username": username or "",
        "password": password or "",
    }


def pop_leadership_password(request):
    return request.session.pop(LEADERSHIP_PASSWORD_ONCE_KEY, None)

DESKTOP_SYNC_CACHE = "ecd-desktops-synced"
DESKTOP_SYNC_SECONDS = 120
COST_REPORT_CACHE = "dashboard-cost-report"
COST_REPORT_SECONDS = 300
BILLING_CACHE = "dashboard-account-billing"
BILLING_CACHE_SECONDS = 120


def sync_desktops_if_stale(force=False):
    """Pull desktop status from Alibaba. Still automatic, but not on every click."""
    if not force and cache.get(DESKTOP_SYNC_CACHE):
        return
    for desktop in describe_desktops():
        apply_desktop(desktop)
    cache.set(DESKTOP_SYNC_CACHE, "1", DESKTOP_SYNC_SECONDS)


def clear_desktop_speed_caches():
    cache.delete(DESKTOP_SYNC_CACHE)
    cache.delete(COST_REPORT_CACHE)
    cache.delete(BILLING_CACHE)


def cached_desktop_cost_report():
    cached = cache.get(COST_REPORT_CACHE)
    if cached is not None:
        return cached
    report = desktop_cost_report()
    cache.set(COST_REPORT_CACHE, report, COST_REPORT_SECONDS)
    return report


def _money_label(amount, currency):
    if amount is None:
        return "—"
    symbol = {"USD": "$", "CNY": "¥", "JPY": "¥"}.get(currency, "")
    if symbol:
        return "{}{:,.2f}".format(symbol, amount)
    return "{:,.2f} {}".format(amount, currency)


def _billing_cycles(count=3):
    now = localtime(timezone.now())
    year, month = now.year, now.month
    cycles = []
    for _ in range(count):
        cycles.append("{:04d}-{:02d}".format(year, month))
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return cycles


def _empty_billing_error(threshold, locked_count, message, error=""):
    return {
        "ok": False,
        "error": error or message,
        "level": "error",
        "overdue": False,
        "overdue_label": "Unknown",
        "available_label": "—",
        "cash_label": "—",
        "credit_label": "—",
        "pending_label": "—",
        "overdue_amount_label": "—",
        "paid_label": "—",
        "currency": "",
        "threshold": threshold,
        "threshold_label": _money_label(threshold, "USD"),
        "locked_count": locked_count,
        "message": message,
        "rows": [],
    }


def account_billing_report():
    """Alibaba overdue / unsettled bills for the superadmin dashboard."""
    threshold = float(getattr(settings, "BILLING_LOW_BALANCE", 50) or 50)
    locked_count = VirtualMachine.objects.filter(
        Q(status_detail__icontains="Expired") | Q(status_detail__icontains="overdue"),
    ).count()
    try:
        balance = query_account_balance()
    except AlibabaApiError as exc:
        code = (getattr(exc, "code", "") or "").lower()
        if "notauthorized" in code or "nopermission" in code or "not authorized" in str(exc).lower():
            message = (
                "This AccessKey cannot read billing yet. In Alibaba RAM, grant "
                "bss:DescribeAcccount and bss:DescribeBillList, then refresh this page."
            )
        elif "authsite" in code:
            message = (
                "Billing endpoint does not match this account site. "
                "Set BSS_HOST in local.py (international: business.ap-southeast-1.aliyuncs.com)."
            )
        else:
            message = (
                "Could not read the Alibaba account balance. "
                "{}".format(str(exc) or "Try again in a minute.")
            )
        return _empty_billing_error(threshold, locked_count, message, str(exc) or "")

    currency = balance["currency"]
    available = balance["available"]
    cycles = _billing_cycles(3)
    current_cycle = cycles[0]
    bill_error = ""
    pending = 0.0
    overdue_amount = 0.0
    paid = 0.0
    total = 0.0
    rows = []
    try:
        overview = query_bill_overview(current_cycle)
        currency = overview.get("currency") or currency
        pending = overview.get("outstanding") or 0.0
        paid = overview.get("paid") or 0.0
        total = overview.get("after_tax") or 0.0
        for row in overview.get("rows") or []:
            if (row.get("outstanding") or 0) <= 0 and (row.get("after_tax") or 0) <= 0:
                continue
            rows.append({
                "product": row.get("detail") or row.get("product"),
                "pending_label": _money_label(row.get("outstanding") or 0.0, currency),
                "paid_label": _money_label(row.get("paid") or 0.0, currency),
                "total_label": _money_label(row.get("after_tax") or 0.0, currency),
            })
        for cycle in cycles:
            for item in query_bill_statuses(cycle):
                if item.get("status") == "PayUnclear" and (item.get("outstanding") or 0) > 0:
                    overdue_amount += item["outstanding"]
    except AlibabaApiError as exc:
        bill_error = str(exc) or "Could not read Alibaba bills."

    overdue = bool(
        (available is not None and available < 0)
        or overdue_amount > 0
        or locked_count
    )
    if bill_error and not overdue:
        level = "error"
        overdue_label = "Unknown"
        message = (
            "Balance loaded, but bills could not be read. {}. "
            "Grant bss:DescribeBillList if this AccessKey cannot query bills."
        ).format(bill_error)
    elif overdue:
        level = "critical"
        overdue_label = "Yes"
        parts = ["Overdue: yes."]
        if available is not None and available < 0:
            parts.append("Available amount is {}.".format(_money_label(available, currency)))
        if overdue_amount > 0:
            parts.append("Unpaid bill amount is {}.".format(_money_label(overdue_amount, currency)))
        if locked_count:
            parts.append(
                "{} computer{} look Expired on Alibaba.".format(
                    locked_count, "s" if locked_count != 1 else ""
                )
            )
        parts.append("Pay in Alibaba User Center, then start the computers again.")
        message = " ".join(parts)
    elif pending > 0:
        level = "ok"
        overdue_label = "No"
        message = (
            "Overdue: no. {} has not been charged yet this month. "
            "Alibaba auto-charges the default card when the settlement amount is reached, "
            "or at month end. Cash $0.00 is normal if you pay by card."
        ).format(_money_label(pending, currency))
    else:
        level = "ok"
        overdue_label = "No"
        message = (
            "Overdue: no. There is no unpaid overdue bill. "
            "Cash $0.00 is normal for a card-paid international account."
        )

    return {
        "ok": not bill_error or overdue,
        "error": bill_error,
        "level": level,
        "overdue": overdue,
        "overdue_label": overdue_label,
        "available": available,
        "cash": balance["cash"],
        "credit": balance["credit"],
        "pending": pending,
        "overdue_amount": overdue_amount,
        "paid": paid,
        "available_label": _money_label(available, currency),
        "cash_label": _money_label(balance["cash"], currency),
        "credit_label": _money_label(balance["credit"], currency),
        "pending_label": _money_label(pending, currency),
        "overdue_amount_label": _money_label(overdue_amount, currency),
        "paid_label": _money_label(paid, currency),
        "total_label": _money_label(total, currency),
        "currency": currency,
        "cycle": current_cycle,
        "threshold": threshold,
        "threshold_label": _money_label(threshold, currency),
        "locked_count": locked_count,
        "message": message,
        "rows": rows,
    }


def cached_account_billing():
    cached = cache.get(BILLING_CACHE)
    if cached is not None:
        return cached
    report = account_billing_report()
    # Cache successes longer; retry failures sooner.
    ttl = BILLING_CACHE_SECONDS if report.get("ok") else 30
    cache.set(BILLING_CACHE, report, ttl)
    return report


def ensure_desktop_types():
    missing = VirtualMachine.objects.filter(vm_id__gt="").filter(
        Q(desktop_type="") | Q(desktop_type__isnull=True)
    )
    if not missing.exists():
        return
    try:
        sync_desktops_if_stale(force=True)
    except AlibabaApiError:
        return


RUNNING_ACTIONS = {"Create", "Start", "Restart"}
STOPPED_ACTIONS = {"Stop", "Delete"}


def running_intervals(vm, events, now):
    if not events:
        if vm.status == "Running":
            start = vm.last_start_time or vm.created
            return [(start, now)] if start else []
        if vm.last_start_time and vm.last_stop_time and vm.last_start_time < vm.last_stop_time:
            return [(vm.last_start_time, min(vm.last_stop_time, now))]
        return []

    intervals = []
    opened = None
    for event in events:
        if event["action"] in RUNNING_ACTIONS and opened is None:
            opened = event["created"]
        elif event["action"] in STOPPED_ACTIONS and opened is not None:
            intervals.append((opened, event["created"]))
            opened = None
    if opened is not None:
        intervals.append((opened, now))
    return intervals


def add_daily_cost(daily, start, end, hourly):
    start = localtime(start)
    end = localtime(end)
    cursor = start
    while cursor < end:
        next_midnight = (cursor + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        chunk_end = min(end, next_midnight)
        hours = (chunk_end - cursor).total_seconds() / 3600
        daily[cursor.date()] = daily.get(cursor.date(), 0) + hours * hourly
        cursor = chunk_end


def money_label(value):
    if not value:
        return "USD 0.00"
    if abs(value) < 0.1:
        return "USD {:.4f}".format(value)
    return "USD {:.2f}".format(value)


def same_settlement_hour(start, end):
    # Alibaba settles pay-as-you-go on the hour, UTC+8.
    start = localtime(start)
    end = localtime(end)
    return (
        start.year == end.year
        and start.month == end.month
        and start.day == end.day
        and start.hour == end.hour
    )


def hours_inside(start, end, window_start, window_end):
    start = max(start, window_start)
    end = min(end, window_end)
    if end <= start:
        return 0
    return (end - start).total_seconds() / 3600


def gaps_between(exist_start, exist_end, running):
    cursor = exist_start
    gaps = []
    for start, end in running:
        start = max(start, exist_start)
        end = min(end, exist_end)
        if end <= start:
            continue
        if start > cursor:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < exist_end:
        gaps.append((cursor, exist_end))
    return gaps


def spec_from_summary(text):
    parts = [part.strip() for part in (text or "").split(" · ")]
    if len(parts) != 3:
        return None
    label = parts[0]
    system_text = parts[1].replace("system", "").replace("GiB", "").strip()
    data_text = parts[2].replace("data", "").replace("GiB", "").strip()
    type_id = ""
    for candidate in DESKTOP_TYPE_SPECS:
        if desktop_type_label(candidate) == label:
            type_id = candidate
            break
    if not type_id:
        return None
    try:
        return type_id, int(system_text), int(data_text)
    except ValueError:
        return None


def desktop_life(logs, vm, now):
    spec = None
    exist_start = None
    created_start = None
    exist_end = None
    name = ""
    region = ""
    for log in logs:
        if log.desktop_name:
            name = log.desktop_name
        if log.region:
            region = log.region
        if log.action in ("Create", "Resize"):
            parsed = spec_from_summary(log.new_value)
            if parsed:
                spec = parsed
        if log.action == "Create" and exist_start is None:
            exist_start = log.created
            created_start = log.created
        elif log.action == "Delete" and exist_end is None:
            exist_end = log.created
    if vm is not None and vm.region:
        region = vm.region
    if vm is not None and vm.desktop_type:
        spec = (vm.desktop_type, vm.system_disk or 0, vm.data_disk or 0)
        name = vm.name or name
    if vm is not None and exist_end is None:
        if exist_start is None:
            exist_start = vm.created
        exist_end = now
    return {
        "name": name or "Untitled",
        "region": region,
        "spec": spec,
        "exist_start": exist_start,
        "created_start": created_start,
        "exist_end": exist_end,
        "running": [],
        "vm": vm,
    }


# If a computer stopped outside the dashboard without a Stop event, a gap
# longer than this between activity events ends the previous run.
RUNNING_GAP = timedelta(hours=3)


def merge_intervals(intervals):
    ordered = sorted((start, end) for start, end in intervals if end > start)
    if not ordered:
        return []
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


EVENT_ORDER = {"stop": 0, "start": 1, "connect": 2, "disconnect": 3}


def activity_windows(exist_start, exist_end, starts, stops, pairs, open_to=None):
    """Build ON intervals from start, stop, and connect/disconnect events.

    Stop events always end the current run so runs never bridge across a Stop.
    When a stop event is missing, gaps longer than RUNNING_GAP end the run.
    """
    events = []
    for when in starts or []:
        if when and exist_start <= when <= exist_end:
            events.append((when, EVENT_ORDER["start"], "start"))
    for when in stops or []:
        if when and exist_start <= when <= exist_end:
            events.append((when, EVENT_ORDER["stop"], "stop"))
    for connect, disconnect in sorted(pairs or []):
        connect = max(connect, exist_start)
        disconnect = min(disconnect, exist_end)
        if disconnect <= connect:
            continue
        events.append((connect, EVENT_ORDER["connect"], "connect"))
        events.append((disconnect, EVENT_ORDER["disconnect"], "disconnect"))
    events.sort()

    windows = []
    run_start = None
    last_activity = None
    in_visit = False

    for when, _order, kind in events:
        if kind == "stop":
            if run_start is not None and when > run_start:
                windows.append((run_start, when))
            run_start = None
            last_activity = None
            in_visit = False
        elif kind == "start":
            if run_start is None:
                run_start = when
                last_activity = when
            elif not in_visit and when - last_activity > RUNNING_GAP:
                if last_activity > run_start:
                    windows.append((run_start, last_activity))
                run_start = when
                last_activity = when
            else:
                last_activity = max(last_activity, when)
        elif kind == "connect":
            if run_start is None:
                run_start = when
                last_activity = when
            elif not in_visit and when - last_activity > RUNNING_GAP:
                if last_activity > run_start:
                    windows.append((run_start, last_activity))
                run_start = when
                last_activity = when
            else:
                last_activity = max(last_activity, when)
            in_visit = True
        elif kind == "disconnect":
            if run_start is not None:
                last_activity = max(last_activity, when)
            in_visit = False

    if run_start is not None:
        if open_to is not None and open_to > run_start:
            windows.append((run_start, min(open_to, exist_end)))
        elif last_activity is not None and last_activity > run_start:
            windows.append((run_start, last_activity))

    return merge_intervals(windows)


def usage_windows(life, pairs, now, starts=None, stops=None):
    start = life["exist_start"]
    if not start:
        return []
    end = life["exist_end"] or now
    vm = life["vm"]
    seed_starts = list(starts or [])
    seed_stops = list(stops or [])
    if life.get("created_start"):
        seed_starts.append(life["created_start"])
    if vm is not None and vm.last_start_time and start <= vm.last_start_time <= end:
        seed_starts.append(vm.last_start_time)
    if vm is not None and vm.last_stop_time and start <= vm.last_stop_time <= end:
        seed_stops.append(vm.last_stop_time)
    open_to = now if (vm is not None and vm.status in ("Running", "Starting")) else None
    return activity_windows(start, end, seed_starts, seed_stops, pairs or [], open_to=open_to)


def cost_chart(points):
    width, height = 1200, 300
    left, right, top, bottom = 108, 16, 16, 48
    plot_w = width - left - right
    plot_h = height - top - bottom
    actual_peak = max((point["cumulative"] for point in points), default=0)
    peak = actual_peak or 1
    coords = []
    steps = max(len(points) - 1, 1)
    for index, point in enumerate(points):
        x = left + plot_w * (index / steps)
        y = top + plot_h - plot_h * (point["cumulative"] / peak)
        coords.append({
            "x": round(x, 1),
            "y": round(y, 1),
            "label_x": round(x, 1),
            "label": point["label"],
            "anchor": "middle",
            "cumulative_label": point["cumulative_label"],
            "show_label": index == 0 or index == steps or (len(points) > 6 and index % 5 == 0),
        })
    if len(coords) == 1:
        only = coords[0]
        mid = round(left + plot_w / 2, 1)
        coords = [
            dict(only, x=left, label_x=mid, anchor="middle", show_label=True),
            dict(only, x=round(left + plot_w, 1), show_label=False),
        ]
    elif coords:
        coords[0]["anchor"] = "start"
        coords[-1]["anchor"] = "end"
    line = " ".join("{},{}".format(point["x"], point["y"]) for point in coords)
    baseline = round(top + plot_h, 1)
    area = "{left},{baseline} {line} {end},{baseline}".format(
        left=left,
        baseline=baseline,
        line=line,
        end=coords[-1]["x"] if coords else left,
    )
    tick_count = 4 if actual_peak else 0
    ticks = []
    for step in range(tick_count + 1):
        fraction = 0 if tick_count == 0 else step / tick_count
        value = actual_peak * fraction
        label = money_label(value)
        box_width = max(52, len(label) * 6.6 + 14)
        y = round(top + plot_h - plot_h * fraction, 1)
        ticks.append({
            "y": y,
            "label": label,
            "accent": step == tick_count and actual_peak > 0,
            "box_width": round(box_width, 1),
            "box_x": round(left - 10 - box_width, 1),
            "label_x": left - 14,
        })
    return {
        "width": width,
        "height": height,
        "left": left,
        "right": width - right,
        "top": top,
        "baseline": baseline,
        "y_title_x": 18,
        "y_title_y": round(top + plot_h / 2, 1),
        "x_title_x": round(left + plot_w / 2, 1),
        "x_title_y": height - 8,
        "line": line,
        "area": area,
        "coords": coords,
        "ticks": ticks,
        "last": coords[-1] if coords else None,
    }


def desktop_cost_report():
    now = timezone.now()
    month_start = localtime(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    try:
        sync_desktops_if_stale()
    except AlibabaApiError:
        pass
    ensure_desktop_types()
    current = {
        vm.vm_id: vm
        for vm in VirtualMachine.objects.select_related("current_profile").exclude(vm_id="").exclude(vm_id__isnull=True)
    }
    grouped = {}
    for log in ActivityLog.objects.filter(
        action__in=["Create", "Start", "Stop", "Restart", "Delete", "Resize"],
    ).exclude(cloud_id="").order_by("created"):
        grouped.setdefault(log.cloud_id, []).append(log)
    for vm_id in current:
        grouped.setdefault(vm_id, [])

    visits = {}
    open_visit = {}
    starts = {}
    stops = {}
    try:
        timed = []
        # Look back a week before month start so runs crossing into this month are captured.
        for event in describe_usage_events(month_start - timedelta(days=7), now):
            kind = event.get("EventType")
            desktop_id = event.get("DesktopId") or ""
            when = parse_alibaba_time(event.get("EventTime"))
            if kind not in (
                "DESKTOP_CONNECT",
                "DESKTOP_DISCONNECT",
                "DESKTOP_START",
                "DESKTOP_STOP",
            ) or not desktop_id or not when:
                continue
            timed.append((when, kind, desktop_id))
        for when, kind, desktop_id in sorted(timed):
            if kind == "DESKTOP_START":
                starts.setdefault(desktop_id, []).append(when)
                continue
            if kind == "DESKTOP_STOP":
                stops.setdefault(desktop_id, []).append(when)
                started = open_visit.pop(desktop_id, None)
                if started and when > started:
                    visits.setdefault(desktop_id, []).append((started, when))
                continue
            if kind == "DESKTOP_CONNECT":
                open_visit[desktop_id] = when
                continue
            started = open_visit.pop(desktop_id, None)
            if started and when > started:
                visits.setdefault(desktop_id, []).append((started, when))
        for desktop_id, started in open_visit.items():
            vm = current.get(desktop_id)
            if vm is not None and vm.status in ("Running", "Starting") and now > started:
                visits.setdefault(desktop_id, []).append((started, now))
    except AlibabaApiError:
        visits = {}
        starts = {}
        stops = {}

    daily = {}
    rows = []
    unpriced = 0
    remaining = 0
    for cloud_id, logs in grouped.items():
        life = desktop_life(logs, current.get(cloud_id), now)
        log_starts = [log.created for log in logs if log.action in ("Start", "Restart")]
        log_stops = [log.created for log in logs if log.action == "Stop"]
        all_starts = (starts.get(cloud_id) or []) + log_starts
        all_stops = (stops.get(cloud_id) or []) + log_stops
        if life["exist_start"] and not life.get("created_start"):
            earlier = [t for t in all_starts + all_stops if t < life["exist_start"]]
            for c, _d in visits.get(cloud_id) or []:
                if c < life["exist_start"]:
                    earlier.append(c)
            if earlier:
                life["exist_start"] = min(earlier)
        life["running"] = usage_windows(
            life,
            visits.get(cloud_id),
            now,
            starts=all_starts,
            stops=all_stops,
        )
        if not life["exist_start"] or not life["exist_end"]:
            continue
        # A computer released inside the hour it was created does not
        # appear in the posted month total.
        if life["vm"] is None and same_settlement_hour(life["exist_start"], life["exist_end"]):
            continue
        spec = life["spec"]
        quote = None
        if spec:
            try:
                quote = desktop_hourly_price(spec[0], spec[1], spec[2], life["region"] or None)
            except AlibabaApiError:
                quote = None
        if not quote:
            unpriced += 1
            continue
        hourly = quote["hourly"]
        disk_hourly = quote.get("disk_hourly") or 0
        on_hours = 0
        for start, end in life["running"]:
            start = max(start, life["exist_start"])
            end = min(end, life["exist_end"])
            on_hours += hours_inside(start, end, month_start, now)
            add_daily_cost(daily, max(start, month_start), min(end, now), hourly)
        off_hours = 0
        for start, end in gaps_between(life["exist_start"], life["exist_end"], life["running"]):
            off_hours += hours_inside(start, end, month_start, now)
            add_daily_cost(daily, max(start, month_start), min(end, now), disk_hourly)
        used = on_hours * hourly + off_hours * disk_hourly
        vm = life["vm"]
        rows.append({
            "name": life["name"],
            "pk": vm.pk if vm is not None else None,
            "hours": on_hours,
            "hours_label": "{:.1f} h".format(on_hours),
            "disk_hours": off_hours,
            "disk_hours_label": "{:.1f} h".format(off_hours),
            "hourly_label": money_label(hourly),
            "cost": used,
            "cost_label": money_label(used),
            "used_label": money_label(used),
        })

    points = []
    cumulative = 0
    day = month_start.date()
    today = localtime(now).date()
    while day <= today:
        cumulative += daily.get(day, 0)
        points.append({
            "label": day.strftime("%d/%m/%y"),
            "cumulative": cumulative,
            "cumulative_label": money_label(cumulative),
        })
        day += timedelta(days=1)

    total = points[-1]["cumulative"] if points else 0
    rows.sort(key=lambda row: row["cost"], reverse=True)
    return {
        "month_label": month_start.strftime("%B %Y"),
        "total": total,
        "total_label": money_label(total),
        "remaining": remaining,
        "remaining_label": money_label(remaining),
        "expected": total,
        "expected_label": money_label(total),
        "points": points,
        "chart": cost_chart(points),
        "rows": rows,
        "unpriced": unpriced,
    }


def quote_desktop(vm):
    desktop_type = vm.desktop_type
    if not desktop_type and vm.current_profile_id:
        desktop_type = vm.current_profile.instance_type_code or ""
    if not desktop_type:
        return None
    try:
        return desktop_hourly_price(desktop_type, vm.system_disk, vm.data_disk, vm.region or None)
    except AlibabaApiError:
        return None


def region_names():
    return dict(CloudRegion.objects.values_list("region_id", "name"))


def network_banner(networks):
    """The first office network whose bandwidth plan is still updating, for the progress bar."""
    cache_key = "network-banner:v1"
    cached = cache.get(cache_key)
    if cached is not None:
        if not cached:
            return None
        network = next((item for item in networks if item.pk == cached.get("network_id")), None)
        if network is None:
            cache.delete(cache_key)
        else:
            return {
                "network": network,
                "status": cached.get("status") or "Updating",
                "label": cached.get("label") or "",
            }
    for network in networks:
        try:
            state = bandwidth_state(network)
        except AlibabaApiError:
            continue
        if state.get("updating"):
            banner = {
                "network": network,
                "status": state.get("status") or "Updating",
                "label": state.get("label") or "",
            }
            cache.set(
                cache_key,
                {
                    "network_id": network.pk,
                    "status": banner["status"],
                    "label": banner["label"],
                },
                DESKTOP_SYNC_SECONDS,
            )
            return banner
    cache.set(cache_key, {}, DESKTOP_SYNC_SECONDS)
    return None


def apply_profile_defaults(vm):
    profile = vm.current_profile
    if not profile:
        return
    if vm.cpu is None:
        vm.cpu = profile.cpu
    if vm.ram is None:
        vm.ram = profile.ram
    if vm.system_disk in (None, 0) and profile.system_disk:
        vm.system_disk = profile.system_disk
    if vm.data_disk in (None, 0) and profile.data_disk:
        vm.data_disk = profile.data_disk


def log_desktop(request, vm, action, old_value='', new_value='', details='', desktop_name='', cloud_id='', region=''):
    write_log(request, vm, action, details, old_value, new_value, desktop_name, cloud_id, region)


class DashboardFormMixin(DashboardMixin):
    template_name = 'view_dashboards/_group_dashboard/superadmin/form.html'
    page_subtitle = ''
    cancel_url_name = ''

    def get_context_data(self, **kwargs):
        context = super(DashboardFormMixin, self).get_context_data(**kwargs)
        context['page_subtitle'] = self.page_subtitle
        context['cancel_url'] = reverse(self.cancel_url_name)

        return context

def network_type_map():
    return {
        str(network.pk): network.desktop_types or []
        for network in OfficeNetwork.objects.filter(region__enabled=True)
    }


POWER_ACTIONS = {
    "start": ("Start", "StartDesktops", "Starting", "last_start_time"),
    "stop": ("Stop", "StopDesktops", "Stopping", "last_stop_time"),
    "restart": ("Restart", "RebootDesktops", "Starting", "last_start_time"),
}

MONITOR_MATRIX_MAX = 4


def monitoring_hub_url_for(user):
    if user.groups.filter(name="superadmin").exists():
        return reverse("view_dashboards:monitoring")
    return reverse("view_dashboards:lead_monitoring")


WEB_SDK_SCRIPT = "wuying-sdk/WuyingWebSDK.js"
WEB_SDK_CONTAINER = "wuying-sdk/sdk/ASP/container.html"


def web_sdk_installed():
    from django.contrib.staticfiles import finders
    return bool(finders.find(WEB_SDK_SCRIPT)) and bool(finders.find(WEB_SDK_CONTAINER))
