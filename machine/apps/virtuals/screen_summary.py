import base64
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.utils import timezone
from django.utils.timezone import localtime
from PIL import Image

from apps.profiles.models import Profile
from apps.virtuals.models import ReportJob, ScreenSummary, WorkReport
from view_api.views import AlibabaApiError, describe_recordings, parse_alibaba_time, recording_signed_url

logger = logging.getLogger(__name__)

GEMINI_MODEL = "gemini-3.5-flash-lite"
FRAME_EVERY_SECONDS = 30
MAX_FRAMES = 24
# Several changed screens go to Gemini together, so a recording needs fewer waits.
FRAME_BATCH = 4
JOB_BEAT_SECONDS = 30
JOB_STALE = timedelta(minutes=3)
# One bad recording is skipped. This many in a row means the AI or the storage is down.
MAX_FAILURES_IN_A_ROW = 3
SCREEN_PROMPT = (
    "This is one screenshot from a person's work computer. "
    "Reply with one short line naming the program in front and, if a browser is open, the website. "
    "If the screen is locked or unused, reply: Screen is idle. "
    "Do not add any other words."
)
SCREENS_PROMPT = (
    "These are {count} screenshots from a person's work computer, in time order. "
    "Reply with exactly {count} lines, one for each picture, in the same order. "
    "Each line names the program in front and, if a browser is open, the website. "
    "If the screen is locked or unused, that line must be: Screen is idle. "
    "Do not add any other words."
)
REPORT_PROMPT = (
    "Write a short work report from these screen notes for one person on one day. "
    "Use three to six plain sentences. Say which computer, which programs and websites were open, "
    "and whether the screen stayed idle. Use only the notes. Do not mention recordings or AI."
)


def gemini_key():
    return (getattr(settings, "GEMINI_API_KEY", "") or "").strip()


def parse_one_date(raw):
    """Accept 19/11/2026 or 2026-11-19. Returns a date or None."""
    raw = (raw or "").strip()
    if not raw:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d/%m/%y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def display_date(value):
    """Show dates as day/month/year, e.g. 19/11/2026."""
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%d/%m/%Y")
    parsed = parse_one_date(value)
    return parsed.strftime("%d/%m/%Y") if parsed else ""


def parse_date_range(raw_from, raw_to):
    raw_from = (raw_from or "").strip()
    raw_to = (raw_to or "").strip()
    if not raw_from or not raw_to:
        return None, ""
    start_date = parse_one_date(raw_from)
    end_date = parse_one_date(raw_to)
    if start_date is None or end_date is None:
        return None, "Use day/month/year, for example 19/11/2026."
    if end_date < start_date:
        return None, "The end date has to be the same day or later than the start date."
    if (end_date - start_date).days > 30:
        return None, "Choose a range of 31 days or less."
    zone = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(start_date, time.min), zone)
    end = timezone.make_aware(datetime.combine(end_date, time.max), zone)
    return (start, end, display_date(start_date), display_date(end_date)), ""


def recording_rows(start, end, end_user_id="", desktop_id=""):
    raw = describe_recordings(start, end, desktop_id)
    names = {
        profile.eds_end_user_id: profile.user.username
        for profile in Profile.objects.exclude(eds_end_user_id="").select_related("user")
    }
    rows = []
    for item in raw:
        end_user_ids = item.get("EndUserIds") or []
        if isinstance(end_user_ids, str):
            end_user_ids = [end_user_ids]
        person = end_user_ids[0] if end_user_ids else ""
        if end_user_id and end_user_id not in end_user_ids:
            continue
        file_path = item.get("FilePath") or ""
        if not file_path.endswith(".mp4"):
            continue
        started = parse_alibaba_time(item.get("StartTime"))
        if started is not None and (started < start or started > end):
            continue
        rows.append({
            "started": started,
            "finished": parse_alibaba_time(item.get("EndTime")),
            "end_user_id": person,
            "username": names.get(person, ""),
            "desktop_name": item.get("DesktopName") or "",
            "desktop_id": item.get("DesktopId") or "",
            "file_path": file_path,
        })
    rows.sort(key=lambda row: row["started"] or start)
    return rows


def unread_rows(rows):
    done = set(
        ScreenSummary.objects.filter(
            status="done",
            file_path__in=[row["file_path"] for row in rows],
        ).values_list("file_path", flat=True)
    )
    return [row for row in rows if row["file_path"] not in done]


def pending_count(rows):
    return len(unread_rows(rows))


def work_notes(rows):
    paths = [row["file_path"] for row in rows]
    saved = ScreenSummary.objects.filter(status="done", file_path__in=paths)
    names = {row["end_user_id"]: row["username"] for row in rows}
    groups = {}
    for item in saved:
        when = item.started or item.created
        day = localtime(when).date()
        key = (item.end_user_id or "Unknown person", day)
        bucket = groups.setdefault(key, [])
        for line in item.lines or []:
            bucket.append(line)
    reports = {
        (item.end_user_id, item.day): item.report
        for item in WorkReport.objects.filter(end_user_id__in=[key[0] for key in groups])
    }
    notes = []
    for (person_id, day), lines in sorted(groups.items(), key=lambda item: (item[0][1], item[0][0]), reverse=True):
        lines = sorted(lines, key=lambda line: line.get("at") or "")
        notes.append({
            "person": names.get(person_id) or "Unknown person",
            "day": day,
            "report": reports.get((person_id, day), ""),
            "lines": lines,
        })
    return notes


def job_key(user_id, date_from, date_to, report_user=""):
    return "{}|{}|{}|{}".format(user_id, date_from, date_to, report_user or "all")


def _job_alive(job):
    return bool(job.running and job.beat and timezone.now() - job.beat < JOB_STALE)


def _claim_job(key, remaining):
    """Take the only job slot. Returns (token, key that is running); the token is empty when it is taken."""
    with transaction.atomic():
        job, _created = ReportJob.objects.select_for_update().get_or_create(pk=1)
        if _job_alive(job):
            return "", job.key
        job.key, job.token, job.running = key, uuid.uuid4().hex, True
        job.remaining, job.error, job.beat = remaining, "", timezone.now()
        job.save()
    return job.token, key


def _update_job(token, **values):
    """False when this job no longer owns the slot, so it has to stop."""
    return bool(ReportJob.objects.filter(token=token, running=True).update(beat=timezone.now(), **values))


def _finish_job(token, remaining, error=""):
    _update_job(token, running=False, remaining=remaining, error=error[:500])


@contextmanager
def _beating(token):
    """Show that the job is alive, also during one long download."""
    stop = threading.Event()

    def beat():
        try:
            while not stop.wait(JOB_BEAT_SECONDS):
                try:
                    _update_job(token)
                except DatabaseError:
                    connection.close()
        finally:
            connection.close()

    threading.Thread(target=beat, daemon=True).start()
    try:
        yield
    finally:
        stop.set()


def reading_status(key):
    """What the page for this date range should show. Empty when its job is not the current or last one."""
    job = ReportJob.objects.filter(pk=1, key=key).first()
    if job is None:
        return {}
    alive = _job_alive(job)
    error = job.error
    if job.running and not alive:
        error = "The reading stopped because the server restarted."
    return {"running": alive, "remaining": job.remaining, "error": error}


def begin_report(key, rows):
    """Start reading the unread recordings in the background and answer at once."""
    waiting = len(unread_rows(rows))
    if not waiting:
        return {"ok": True, "remaining": 0, "running": False}
    if not gemini_key():
        return {"ok": False, "error": "The Gemini key is missing from local.py."}
    token, running_key = _claim_job(key, waiting)
    if token:
        # After the commit, so the thread and the other processes can see the job.
        transaction.on_commit(
            lambda: threading.Thread(target=_read_in_background, args=(token, rows), daemon=True).start()
        )
    mine = running_key == key
    return {"ok": True, "remaining": waiting, "running": mine, "busy": not mine}


def _read_in_background(token, rows):
    try:
        with _beating(token):
            _read_all(token, rows)
    except Exception:
        logger.exception("The report reading stopped")
        try:
            _finish_job(token, len(unread_rows(rows)), "The report could not be written.")
        except DatabaseError:
            logger.exception("The stopped report could not be saved")
    finally:
        connection.close()


def _read_all(token, rows):
    """Read person by person and day by day, so each report is ready as soon as its recordings are."""
    unread = {row["file_path"] for row in unread_rows(rows)}
    left = len(unread)
    failed = failures_in_a_row = 0
    reason = ""
    groups = {}
    for row in rows:
        groups.setdefault(_report_day(row), []).append(row)
    for group in groups.values():
        changed = False
        for row in group:
            if row["file_path"] not in unread:
                continue
            if not _update_job(token, remaining=left):
                return
            problem = _read_one(row)
            if problem:
                failed += 1
                failures_in_a_row += 1
                reason = problem
                if failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                    break
                left -= 1
                continue
            failures_in_a_row = 0
            left -= 1
            changed = True
        if changed or _report_unfinished(group[0]):
            _refresh_report(group[0])
        if failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
            _finish_job(token, pending_count(rows), "Reading stopped. {}".format(reason))
            return
    error = "{} could not be read. {}".format(failed, reason) if failed else ""
    _finish_job(token, failed, error)


def _read_one(row):
    """Returns why the recording could not be read, or an empty string."""
    try:
        return _summarize_one(row)
    except AlibabaApiError as exc:
        problem = str(exc)
    except Exception:
        logger.exception("Recording %s could not be read", row["file_path"])
        problem = "The recording could not be read."
    _save(row, "failed", problem, [])
    return problem


def analyse_pending(start, end, end_user_id="", desktop_id="", limit=1):
    """Analyse a few unread recordings and wait for them. Used by the scheduled command."""
    if not gemini_key():
        return {"ok": False, "error": "The Gemini key is missing from local.py."}
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 1
    try:
        rows = recording_rows(start, end, end_user_id, desktop_id)
    except AlibabaApiError as exc:
        return {"ok": False, "error": str(exc), "processed": 0}
    if not unread_rows(rows):
        return {"ok": True, "remaining": 0, "done": True, "processed": 0}
    token, _running_key = _claim_job("schedule", 0)
    if not token:
        return {"ok": False, "error": "A summary is already running."}
    processed = 0
    error = ""
    try:
        with _beating(token):
            waiting = unread_rows(rows)
            # Recordings that failed before go last, so they do not block the new ones.
            failed = set(
                ScreenSummary.objects.filter(
                    status="failed", file_path__in=[row["file_path"] for row in waiting]
                ).values_list("file_path", flat=True)
            )
            waiting.sort(key=lambda row: row["file_path"] in failed)
            for row in waiting[:limit]:
                error = _read_one(row)
                if error:
                    break
                _refresh_report(row)
                processed += 1
    finally:
        _finish_job(token, 0)
    remaining = len(waiting) - processed
    payload = {"ok": not error, "remaining": remaining, "done": remaining == 0, "processed": processed}
    if error:
        payload["error"] = error
    return payload


MIN_FREE_DISK_BYTES = 1024 * 1024 * 1024  # 1 GiB headroom for download + frames


def _disk_free_bytes(path):
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def _summarize_one(row):
    signed_url = recording_signed_url(row["file_path"])
    if not signed_url:
        _save(row, "failed", "This recording could not be opened.", [])
        return "This recording could not be opened."
    free = _disk_free_bytes(tempfile.gettempdir())
    if free is not None and free < MIN_FREE_DISK_BYTES:
        message = (
            "The server disk is almost full ({:.1f} GiB free). "
            "Free space, then try Report again."
        ).format(free / (1024 * 1024 * 1024))
        _save(row, "failed", message, [])
        return message
    folder = tempfile.mkdtemp(prefix="screen-summary-")
    try:
        video_path = os.path.join(folder, "recording.mp4")
        try:
            _download(signed_url, video_path)
        except (HTTPError, URLError, TimeoutError, OSError):
            _save(row, "failed", "The recording file could not be downloaded.", [])
            return "The recording file could not be downloaded."
        frames = _frames(video_path, folder)
        if not frames:
            _save(row, "done", "No picture in this recording.", [])
            return ""
        try:
            lines = _read_frames(frames, row.get("started"))
        except GeminiError as exc:
            _save(row, "failed", str(exc), [])
            return str(exc)
        _save(row, "done", "", lines)
        return ""
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _save(row, status, detail, lines):
    ScreenSummary.objects.update_or_create(
        file_path=row["file_path"],
        defaults={
            "desktop_id": row.get("desktop_id") or "",
            "desktop_name": row.get("desktop_name") or "",
            "end_user_id": row.get("end_user_id") or "",
            "started": row.get("started"),
            "finished": row.get("finished"),
            "status": status,
            "detail": (detail or "")[:1000],
            "lines": lines,
        },
    )


def _download(url, path):
    request = Request(url, headers={"User-Agent": "machine-dashboard"})
    with urlopen(request, timeout=180) as response, open(path, "wb") as handle:
        while True:
            block = response.read(256 * 1024)
            if not block:
                break
            handle.write(block)


def _frames(video_path, folder):
    import imageio_ffmpeg

    pattern = os.path.join(folder, "frame_%03d.jpg")
    command = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-y",
        "-i",
        video_path,
        "-vf",
        "fps=1/{},scale=640:-2".format(FRAME_EVERY_SECONDS),
        "-frames:v",
        str(MAX_FRAMES),
        "-q:v",
        "8",
        pattern,
    ]
    subprocess.run(command, check=False, capture_output=True, timeout=180)
    names = sorted(name for name in os.listdir(folder) if name.startswith("frame_"))
    return [os.path.join(folder, name) for name in names[:MAX_FRAMES]]


def _read_frames(frames, started):
    shots = []
    previous = None
    for index, path in enumerate(frames):
        moment = _moment(started, index * FRAME_EVERY_SECONDS)
        signature = _signature(path)
        same = previous is not None and _same_screen(previous, signature)
        previous = signature
        if same and shots:
            shots[-1]["until"] = moment
            continue
        shots.append({"at": moment, "until": moment, "path": path})
    texts = _ask_screens([shot["path"] for shot in shots])
    lines = []
    for shot, text in zip(shots, texts):
        if lines and lines[-1]["text"] == text:
            lines[-1]["until"] = shot["until"]
        else:
            lines.append({"at": shot["at"], "until": shot["until"], "text": text})
    return lines


def _report_day(row):
    """The report this recording belongs to: one person, one day."""
    started = row.get("started")
    end_user_id = row.get("end_user_id") or ""
    if started is None or not end_user_id:
        return None
    return end_user_id, localtime(started).date()


def _day_notes(end_user_id, day):
    """Every note for one person and day. None when no recording of that day has been read."""
    notes = None
    saved = ScreenSummary.objects.filter(status="done", end_user_id=end_user_id)
    for item in saved.order_by("started", "created"):
        when = item.started or item.created
        if localtime(when).date() != day:
            continue
        notes = [] if notes is None else notes
        computer = item.desktop_name or "the computer"
        for line in item.lines or []:
            start_at = line.get("at") or ""
            until = line.get("until") or start_at
            span = start_at if until == start_at else "{}-{}".format(start_at, until)
            notes.append("{} on {}: {}".format(span, computer, line.get("text") or "Screen is idle"))
    return notes


def _plain_report(notes):
    return " ".join(notes)[:4000]


def _report_unfinished(row):
    """True when the recordings were read but the reading stopped before the AI wrote the report."""
    report_day = _report_day(row)
    if report_day is None:
        return False
    notes = _day_notes(*report_day)
    if notes is None:
        return False
    saved = WorkReport.objects.filter(end_user_id=report_day[0], day=report_day[1]).first()
    return saved is None or bool(notes and saved.report == _plain_report(notes))


def _refresh_report(row):
    report_day = _report_day(row)
    if report_day is None:
        return
    end_user_id, day = report_day
    notes = _day_notes(end_user_id, day)
    person = row.get("username") or end_user_id
    if not notes:
        report = "Nothing was visible on the screen for this day."
    else:
        try:
            report = _ask_text(
                "{}\nPerson: {}\nDay: {}\nNotes:\n{}".format(
                    REPORT_PROMPT, person, day.strftime("%d %b %Y"), "\n".join(notes)
                ),
                500,
            )
        except GeminiError:
            report = _plain_report(notes)
    WorkReport.objects.update_or_create(
        end_user_id=end_user_id,
        day=day,
        defaults={"report": report[:4000]},
    )


def _ask_text(prompt, max_tokens):
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": max_tokens},
    }
    request = Request(
        "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent".format(GEMINI_MODEL),
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key()},
    )
    try:
        with urlopen(request, timeout=40) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise GeminiError(_gemini_message(raw) or "The report could not be written.") from exc
    except (URLError, TimeoutError) as exc:
        raise GeminiError("The screen reader could not be reached.") from exc
    return _reply_text(payload)


def _moment(started, offset_seconds):
    if started is None:
        minutes, seconds = divmod(offset_seconds, 60)
        return "{:02d}:{:02d}".format(minutes, seconds)
    return localtime(started + timedelta(seconds=offset_seconds)).strftime("%H:%M")


def _signature(path):
    with Image.open(path) as image:
        small = image.convert("L").resize((32, 18))
        return list(small.getdata())


def _same_screen(left, right):
    if len(left) != len(right) or not left:
        return False
    difference = sum(abs(a - b) for a, b in zip(left, right)) / len(left)
    return difference < 12


class GeminiError(Exception):
    pass


def _ask_screens(paths):
    texts = []
    for start in range(0, len(paths), FRAME_BATCH):
        batch = paths[start:start + FRAME_BATCH]
        if len(batch) == 1:
            texts.append(_ask_gemini(batch[0]))
            continue
        lines = _ask_gemini_many(batch)
        if lines is None:
            lines = [_ask_gemini(path) for path in batch]
        texts.extend(lines)
    return texts


def _ask_gemini_many(paths):
    parts = [{"text": SCREENS_PROMPT.format(count=len(paths))}]
    for path in paths:
        with open(path, "rb") as handle:
            encoded = base64.b64encode(handle.read()).decode("ascii")
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": encoded}})
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 80 * len(paths)},
    }
    request = Request(
        "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent".format(GEMINI_MODEL),
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key()},
    )
    try:
        with urlopen(request, timeout=40) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError):
        return None
    lines = [line.strip()[:180] for line in _reply_text(payload).splitlines() if line.strip()]
    if len(lines) != len(paths):
        return None
    return lines


def _ask_gemini(path):
    with open(path, "rb") as handle:
        encoded = base64.b64encode(handle.read()).decode("ascii")
    body = {
        "contents": [{
            "parts": [
                {"text": SCREEN_PROMPT},
                {"inline_data": {"mime_type": "image/jpeg", "data": encoded}},
            ]
        }],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 80},
    }
    request = Request(
        "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent".format(GEMINI_MODEL),
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key()},
    )
    try:
        with urlopen(request, timeout=40) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        message = _gemini_message(raw) or "The screen could not be read."
        raise GeminiError(message) from exc
    except (URLError, TimeoutError) as exc:
        raise GeminiError("The screen reader could not be reached.") from exc
    return (_reply_text(payload).splitlines() or ["Screen is idle"])[0].strip()[:180]


def _reply_text(payload):
    parts = (((payload.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
    return " ".join(part.get("text") or "" for part in parts).strip()


def _gemini_message(raw):
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    message = ((payload.get("error") or {}).get("message") or "").strip()
    key = gemini_key()
    if key:
        message = message.replace(key, "")
    return message[:240]
