import json
from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.profiles.models import Company, Leadership
from apps.virtuals.agent import agent_script, agent_token, day_totals, record_samples
from apps.virtuals.models import AgentDevice, AgentSpan, AppAlert, AppRule, ReportJob, ScreenSummary, VirtualMachine, WorkReport
from apps.virtuals.screen_summary import (
    _claim_job,
    _read_frames,
    _read_in_background,
    _save,
    analyse_pending,
    begin_report,
    job_key,
    reading_status,
)


def sample(age, app="chrome", title="Gmail", idle=0):
    return {"age": age, "app": app, "title": title, "idle": idle}


@override_settings(ALLOWED_HOSTS=["testserver"])
class AgentTests(TestCase):
    def setUp(self):
        self.worker = User.objects.create_user("agent-worker", password="x")
        self.vm = VirtualMachine.objects.create(name="VM A", vm_id="ecd-a", user=self.worker, status="Running")
        self.other = VirtualMachine.objects.create(name="VM B", vm_id="ecd-b", status="Running")
        self.device = AgentDevice.objects.create(virtual_machine=self.vm)
        self.noon = timezone.make_aware(datetime(2026, 12, 23, 12, 0))

    def login(self, name, group):
        user = User.objects.create_user(name, password="x")
        user.groups.add(Group.objects.get_or_create(name=group)[0])
        self.client.force_login(user)
        return user

    def report(self, token, desktop="ecd-a", body=None):
        return self.client.post(
            reverse("view_api:agent-report"),
            data=json.dumps(body if body is not None else {"samples": [sample(5), sample(0)]}),
            content_type="application/json",
            headers={"X-Agent-Desktop": desktop, "X-Agent-Token": token},
        )

    def test_same_window_is_one_stretch_and_idle_splits_it(self):
        record_samples(self.device, [sample(10), sample(5), sample(0)], self.noon)
        record_samples(self.device, [sample(10), sample(5), sample(0, idle=200)], self.noon + timedelta(seconds=15))
        spans = list(AgentSpan.objects.order_by("started"))
        self.assertEqual([span.is_idle for span in spans], [False, True])
        self.assertEqual(spans[0].ended - spans[0].started, timedelta(seconds=20))
        self.assertEqual(spans[1].started, spans[0].ended)

    def test_gap_is_not_counted_and_resend_is_not_doubled(self):
        record_samples(self.device, [sample(10), sample(0)], self.noon)
        record_samples(self.device, [sample(10), sample(0)], self.noon)
        record_samples(self.device, [sample(10), sample(0)], self.noon + timedelta(hours=1))
        self.assertEqual(day_totals([self.vm], self.noon.date())[self.vm.pk]["active"], timedelta(seconds=20))

    def test_totals_are_cut_at_midnight(self):
        midnight = self.noon + timedelta(hours=12)
        AgentSpan.objects.create(
            virtual_machine=self.vm, app="excel",
            started=midnight - timedelta(minutes=10), ended=midnight + timedelta(minutes=5),
        )
        today = day_totals([self.vm], self.noon.date())[self.vm.pk]
        tomorrow = day_totals([self.vm], self.noon.date() + timedelta(days=1))[self.vm.pk]
        self.assertEqual(today["apps"], [("Excel", timedelta(minutes=10))])
        self.assertEqual(tomorrow["active"], timedelta(minutes=5))

    def test_report_needs_the_key_of_that_computer(self):
        self.assertEqual(self.report("wrong").status_code, 403)
        self.assertEqual(self.report(agent_token(self.other)).status_code, 403)
        self.assertEqual(self.report(agent_token(self.other), desktop="ecd-b").status_code, 403)
        self.assertEqual(self.report(agent_token(self.vm)).status_code, 200)
        self.device.refresh_from_db()
        self.assertEqual(self.device.title, "Gmail")

    def test_bad_reports_do_not_crash(self):
        token = agent_token(self.vm)
        self.assertEqual(self.report(token, body=[1]).status_code, 400)
        for samples in (None, "x", [1, {}, {"age": "nan", "idle": 0}, {"age": 0, "idle": None}]):
            self.assertEqual(self.report(token, body={"samples": samples}).status_code, 200)
        self.assertFalse(AgentSpan.objects.exists())

    def test_leadership_sees_only_its_own_computers(self):
        lead = self.login("agent-lead", "leadership")
        company = Company.objects.create(name="Agent test", slug="agent-test")
        self.vm.leadership = Leadership.objects.create(company=company, user=lead)
        self.vm.save()
        with patch("view_dashboards.productivity.views.sync_desktops_if_stale"):
            page = self.client.get(reverse("view_dashboards:productivity"))
        self.assertContains(page, "VM A")
        self.assertNotContains(page, "VM B")
        self.assertNotContains(page, "agent_install")
        self.assertEqual(
            self.client.get(reverse("view_dashboards:productivity_detail", args=[self.other.pk])).status_code, 404
        )
        self.assertEqual(
            self.client.post(reverse("view_dashboards:agent_install", args=[self.vm.pk])).status_code, 403
        )

    def test_idle_notice_lists_only_visible_idle_workers(self):
        now = timezone.now()
        AgentSpan.objects.create(
            virtual_machine=self.vm, app="chrome", is_idle=False,
            started=now - timedelta(minutes=20), ended=now - timedelta(minutes=10),
        )
        AgentSpan.objects.create(
            virtual_machine=self.vm, app="chrome", is_idle=True,
            started=now - timedelta(minutes=10), ended=now - timedelta(minutes=5),
        )
        AgentSpan.objects.create(
            virtual_machine=self.vm, app="lockapp", is_idle=True,
            started=now - timedelta(minutes=5), ended=now,
        )
        AgentDevice.objects.filter(pk=self.device.pk).update(app="lockapp", is_idle=True, last_seen=now)
        AgentDevice.objects.create(virtual_machine=self.other, app="excel", is_idle=True, last_seen=now)
        url = reverse("view_dashboards:idle_workers")

        self.login("idle-admin", "superadmin")
        self.assertEqual(len(self.client.get(url).json()["idle"]), 2)
        self.assertContains(self.client.get(reverse("view_dashboards:alert_list")), "data-idle-notice")

        lead = self.login("idle-lead", "leadership")
        company = Company.objects.create(name="Idle test", slug="idle-test")
        self.vm.leadership = Leadership.objects.create(company=company, user=lead)
        self.vm.save()
        rows = self.client.get(url).json()["idle"]
        self.assertEqual([(row["worker"], row["computer"], row["idle"]) for row in rows], [("agent-worker", "VM A", "10m")])
        self.assertContains(self.client.get(reverse("view_dashboards:alert_list")), "data-idle-notice")

        AgentDevice.objects.filter(pk=self.device.pk).update(is_idle=False)
        self.assertEqual(self.client.get(url).json()["idle"], [])
        AgentDevice.objects.filter(pk=self.device.pk).update(is_idle=True, last_seen=now - timedelta(minutes=5))
        self.assertEqual(self.client.get(url).json()["idle"], [])

        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_force_stop_turns_the_computer_off_straight_away(self):
        self.login("stop-admin", "superadmin")
        with patch("view_dashboards.desktops.views.refresh_desktop"), \
                patch("view_api.views.call_ecd", return_value={}) as call:
            response = self.client.post(
                reverse("view_dashboards:desktop_schedule_stop", args=[self.vm.pk]),
                headers={"Accept": "application/json"},
            )
        self.assertTrue(response.json()["ok"])
        self.assertEqual(call.call_args.args[0], "StopDesktops")
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.status, "Stopping")
        self.assertIsNone(self.vm.scheduled_stop_at)

    def test_install_then_first_report_shows_the_window(self):
        self.login("agent-admin", "superadmin")
        with patch("view_dashboards.productivity.views.refresh_desktop", side_effect=lambda vm: vm), \
                patch("view_dashboards.productivity.views.start_powershell", return_value="t-1") as start:
            self.client.post(reverse("view_dashboards:agent_install", args=[self.vm.pk]), secure=True)
        script = start.call_args.args[1]
        self.assertIn("'https://testserver'", script)
        self.assertIn(agent_token(self.vm), script)
        with patch("view_dashboards.productivity.views.sync_desktops_if_stale"), \
                patch("view_dashboards.productivity.views.powershell_result", return_value=(False, "")):
            self.assertContains(self.client.get(reverse("view_dashboards:productivity")), "Installing")
        self.report(agent_token(self.vm), body={"samples": [sample(0, title="<b>Inbox</b>")]})
        with patch("view_dashboards.productivity.views.sync_desktops_if_stale"):
            page = self.client.get(reverse("view_dashboards:productivity"))
        self.assertContains(page, "&lt;b&gt;Inbox&lt;/b&gt;")
        self.device.refresh_from_db()
        self.assertTrue(self.device.installed)
        detail = self.client.get(reverse("view_dashboards:productivity_detail", args=[self.vm.pk]))
        self.assertContains(detail, "Google Chrome")

    def test_stopped_computer_shows_a_red_button_and_cannot_install(self):
        self.login("agent-admin", "superadmin")
        VirtualMachine.objects.filter(pk=self.vm.pk).update(status="Stopped")
        with patch("view_dashboards.productivity.views.sync_desktops_if_stale"), \
                patch("view_dashboards.productivity.views.refresh_desktop", side_effect=lambda vm: vm), \
                patch("view_dashboards.productivity.views.start_powershell") as start:
            page = self.client.get(reverse("view_dashboards:productivity"))
            self.assertContains(page, "btn-danger")
            self.assertContains(page, "VM not started yet")
            self.assertNotContains(page, 'action="/productivity/{}/install/"'.format(self.vm.pk))
            self.client.post(reverse("view_dashboards:agent_install", args=[self.vm.pk]), secure=True)
        start.assert_not_called()

    def test_install_is_refused_from_a_local_dashboard(self):
        self.login("agent-admin", "superadmin")
        with patch("view_dashboards.productivity.views.refresh_desktop", side_effect=lambda vm: vm), \
                patch("view_dashboards.productivity.views.start_powershell") as start:
            self.client.post(reverse("view_dashboards:agent_install", args=[self.vm.pk]))
        start.assert_not_called()

    def test_failed_install_shows_the_reason_and_remove_deletes_the_key(self):
        self.login("agent-admin", "superadmin")
        AgentDevice.objects.filter(pk=self.device.pk).update(
            job_id="t-1", job_kind="install", job_started=timezone.now()
        )
        with patch("view_dashboards.productivity.views.sync_desktops_if_stale"), \
                patch("view_dashboards.productivity.views.powershell_result", return_value=(True, "agent failed: no route")):
            self.assertContains(self.client.get(reverse("view_dashboards:productivity")), "agent failed: no route")
        AgentDevice.objects.create(
            virtual_machine=self.other, job_id="t-2", job_kind="remove", job_started=timezone.now()
        )
        with patch("view_dashboards.productivity.views.sync_desktops_if_stale"), \
                patch("view_dashboards.productivity.views.powershell_result", return_value=(True, "")):
            self.client.get(reverse("view_dashboards:productivity"))
        self.assertEqual(self.report(agent_token(self.other), desktop="ecd-b").status_code, 403)

    def test_install_command_is_short_enough_to_send(self):
        script = agent_script("install.ps1", server="https://example.com", desktop="ecd-a", token="a" * 64)
        self.assertNotIn("__", script)
        self.assertLess(len(script), 4000)


@override_settings(ALLOWED_HOSTS=["testserver"])
class ReportReadingTests(TestCase):
    def test_unchanged_screens_are_not_read_again(self):
        frames = ["a.jpg", "b.jpg", "c.jpg"]
        with patch("apps.virtuals.screen_summary._signature", side_effect=[[1], [40], [40]]), \
                patch("apps.virtuals.screen_summary._ask_screens", return_value=["Chrome", "Excel"]) as ask:
            lines = _read_frames(frames, None)
        ask.assert_called_once_with(["a.jpg", "b.jpg"])
        self.assertEqual([line["text"] for line in lines], ["Chrome", "Excel"])
        self.assertEqual(lines[1]["at"], "00:30")
        self.assertEqual(lines[1]["until"], "01:00")

    def recording(self, name, person="w1", hour=9):
        started = timezone.make_aware(datetime(2026, 12, 23, hour, 0))
        return {"file_path": name, "started": started, "finished": started, "end_user_id": person,
                "username": person, "desktop_name": "PC", "desktop_id": "d"}

    def read(self, rows, bad=(), key="k"):
        """Run a whole job here instead of in a thread. Returns the recordings it tried."""
        tried = []

        def summarize(row):
            tried.append(row["file_path"])
            if row["file_path"] in bad:
                _save(row, "failed", "Broken file.", [])
                return "Broken file."
            _save(row, "done", "", [{"at": "09:00", "until": "09:10", "text": "Excel"}])
            return ""

        token, _running = _claim_job(key, len(rows))
        with patch("apps.virtuals.screen_summary._summarize_one", side_effect=summarize), \
                patch("apps.virtuals.screen_summary._ask_text", return_value="Written by AI.") as ask, \
                patch("apps.virtuals.screen_summary.connection"):
            _read_in_background(token, rows)
        self.asked = ask.call_count
        return tried

    def test_one_bad_recording_does_not_stop_the_others(self):
        rows = [self.recording("a.mp4"), self.recording("b.mp4"), self.recording("c.mp4")]
        self.assertEqual(self.read(rows, bad=["a.mp4"]), ["a.mp4", "b.mp4", "c.mp4"])
        status = reading_status("k")
        self.assertFalse(status["running"])
        self.assertEqual(status["remaining"], 1)
        self.assertIn("1 could not be read. Broken file.", status["error"])
        self.assertEqual(WorkReport.objects.get().report, "Written by AI.")
        self.assertEqual(self.asked, 1)

    def test_three_failures_in_a_row_stop_the_job(self):
        rows = [self.recording("{}.mp4".format(n)) for n in range(6)]
        self.assertEqual(len(self.read(rows, bad=[row["file_path"] for row in rows])), 3)
        self.assertEqual(reading_status("k")["remaining"], 6)
        self.assertFalse(WorkReport.objects.exists())

    def test_report_left_unwritten_by_a_restart_is_written_next_time(self):
        old = self.recording("a.mp4", person="w1")
        _save(old, "done", "", [{"at": "09:00", "until": "09:10", "text": "Excel"}])
        WorkReport.objects.create(end_user_id="w1", day=old["started"].date(), report="09:00-09:10 on PC: Excel")
        self.assertEqual(self.read([old, self.recording("b.mp4", person="w2")]), ["b.mp4"])
        self.assertEqual(set(WorkReport.objects.values_list("report", flat=True)), {"Written by AI."})

    @override_settings(GEMINI_API_KEY="x")
    def test_only_one_job_runs_at_a_time(self):
        rows = [self.recording("a.mp4")]
        with patch("apps.virtuals.screen_summary.threading.Thread") as thread:
            with self.captureOnCommitCallbacks(execute=True):
                first = begin_report("mine", rows)
            with self.captureOnCommitCallbacks(execute=True):
                again = begin_report("mine", rows)
                other = begin_report("other", rows)
        self.assertEqual(thread.call_count, 1)
        self.assertTrue(first["running"] and again["running"])
        self.assertTrue(other["busy"])
        self.assertFalse(other["running"])
        with patch("apps.virtuals.screen_summary.recording_rows", return_value=rows):
            self.assertFalse(analyse_pending(None, None)["ok"])

    @override_settings(GEMINI_API_KEY="x")
    def test_job_killed_by_a_restart_can_be_started_again(self):
        _claim_job("mine", 5)
        ReportJob.objects.update(beat=timezone.now() - timedelta(minutes=5))
        self.assertFalse(reading_status("mine")["running"])
        self.assertIn("restarted", reading_status("mine")["error"])
        self.assertTrue(_claim_job("mine", 5)[0])

    @override_settings(GEMINI_API_KEY="x")
    def test_scheduled_command_tries_new_recordings_before_failed_ones(self):
        rows = [self.recording("bad.mp4"), self.recording("new.mp4")]
        _save(rows[0], "failed", "Broken file.", [])
        with patch("apps.virtuals.screen_summary.recording_rows", return_value=rows), \
                patch("apps.virtuals.screen_summary._refresh_report"), \
                patch("apps.virtuals.screen_summary._summarize_one", return_value="") as one:
            payload = analyse_pending(None, None, limit=1)
        self.assertEqual(one.call_args.args[0]["file_path"], "new.mp4")
        self.assertEqual((payload["ok"], payload["processed"], payload["remaining"]), (True, 1, 1))
        self.assertFalse(ReportJob.objects.get().running)

    @override_settings(GEMINI_API_KEY="x")
    def test_page_shows_the_running_job_and_the_last_problem(self):
        admin = User.objects.create_user("report-admin")
        admin.groups.add(Group.objects.get_or_create(name="superadmin")[0])
        self.client.force_login(admin)
        dates = {"from": "17/12/2026", "to": "23/12/2026"}
        rows = [self.recording("a.mp4"), self.recording("b.mp4")]
        page_url = reverse("view_dashboards:report_list")
        with patch("view_dashboards.reports.views.recording_rows", return_value=rows):
            self.assertNotContains(self.client.get(page_url, dates), "data-running ")
            started = self.client.post(reverse("view_dashboards:report_summarize"), dates).json()
            self.assertEqual((started["remaining"], started["running"]), (2, True))
            status = self.client.get(reverse("view_dashboards:report_status"), dates).json()
            self.assertEqual((status["remaining"], status["running"]), (2, True))
            self.assertContains(self.client.get(page_url, dates), "data-running ")
            ReportJob.objects.update(running=False, error="1 could not be read. Broken file.")
            self.assertContains(self.client.get(page_url, dates), "Last time: 1 could not be read. Broken file.")


@override_settings(ALLOWED_HOSTS=["testserver"])
class AppAlertTests(TestCase):
    def setUp(self):
        self.worker = User.objects.create_user("alert-worker")
        self.vm = VirtualMachine.objects.create(name="VM A", vm_id="ecd-alert", user=self.worker, status="Running")
        self.device = AgentDevice.objects.create(virtual_machine=self.vm)
        self.noon = timezone.make_aware(datetime(2026, 12, 24, 12, 0))

    def login(self, name, group):
        user = User.objects.create_user(name)
        user.groups.add(Group.objects.get_or_create(name=group)[0])
        self.client.force_login(user)
        return user

    def open_app(self, app, title, age_from, idle=0, start=None):
        start = start or self.noon
        record_samples(
            self.device,
            [{"age": age, "app": app, "title": title, "idle": idle} for age in range(age_from, -1, -5)],
            start,
        )

    def test_opening_a_listed_app_alerts_once_until_they_leave_it(self):
        AppRule.objects.create(app="telegram", label="Telegram")
        self.open_app("telegram", "Telegram", 10)
        self.open_app("telegram", "Saved Messages", 10, start=self.noon + timedelta(seconds=15))
        self.assertEqual(AppAlert.objects.count(), 1)
        self.open_app("chrome", "Gmail", 10, start=self.noon + timedelta(seconds=30))
        self.open_app("telegram", "Telegram", 10, start=self.noon + timedelta(seconds=45))
        self.assertEqual(list(AppAlert.objects.values_list("label", flat=True)), ["Telegram", "Telegram"])

    def test_idle_and_unlisted_apps_do_not_alert(self):
        AppRule.objects.create(app="telegram", label="Telegram")
        self.open_app("telegram", "Telegram", 5, idle=200)
        self.open_app("chrome", "Gmail", 5, start=self.noon + timedelta(seconds=20))
        self.assertFalse(AppAlert.objects.exists())

    def test_leadership_rule_stays_on_its_own_computers(self):
        lead = self.login("alert-lead", "leadership")
        company = Company.objects.create(name="Alert test", slug="alert-test")
        leadership = Leadership.objects.create(company=company, user=lead)
        self.vm.leadership = leadership
        self.vm.save()
        other = VirtualMachine.objects.create(name="VM B", vm_id="ecd-alert-b", status="Running")
        AppRule.objects.create(leadership=leadership, app="telegram", label="Telegram")
        self.open_app("telegram", "Telegram", 5)
        other_device = AgentDevice.objects.create(virtual_machine=other)
        record_samples(other_device, [{"age": 0, "app": "telegram", "title": "Telegram", "idle": 0}], self.noon)
        self.assertEqual(AppAlert.objects.count(), 1)
        page = self.client.get(reverse("view_dashboards:alert_list"))
        self.assertContains(page, "VM A")
        self.assertNotContains(page, "VM B")

    def test_leadership_cannot_remove_a_superadmin_rule(self):
        self.login("alert-admin", "superadmin")
        self.client.post(reverse("view_dashboards:app_rule_add"), {"app": "Telegram"})
        rule = AppRule.objects.get()
        self.assertEqual(rule.app, "telegram")
        lead = self.login("alert-lead", "leadership")
        company = Company.objects.create(name="Alert test", slug="alert-test")
        Leadership.objects.create(company=company, user=lead)
        self.client.post(reverse("view_dashboards:app_rule_add"), {"app": "WeChat"})
        self.assertEqual(AppRule.objects.filter(leadership__isnull=False).count(), 1)
        self.assertEqual(
            self.client.post(reverse("view_dashboards:app_rule_delete", args=[rule.pk])).status_code, 404
        )
        page = self.client.get(reverse("view_dashboards:alert_list"))
        self.assertContains(page, "Telegram")
        self.assertContains(page, "WeChat")

    def test_rule_added_while_the_app_is_already_open_alerts_once(self):
        self.open_app("telegram", "Telegram", 10)
        AgentDevice.objects.filter(pk=self.device.pk).update(last_seen=timezone.now())
        self.assertFalse(AppAlert.objects.exists())
        self.login("alert-admin", "superadmin")
        self.client.post(reverse("view_dashboards:app_rule_add"), {"app": "Telegram"})
        self.assertEqual(AppAlert.objects.count(), 1)
        self.open_app("telegram", "Telegram", 5, start=self.noon + timedelta(seconds=20))
        self.assertEqual(AppAlert.objects.count(), 1)

    def test_opening_alerts_clears_the_unread_count(self):
        self.login("alert-admin", "superadmin")
        AppAlert.objects.create(
            virtual_machine=self.vm, user=self.worker, app="telegram", label="Telegram",
            title="Telegram", started=self.noon,
        )
        page = self.client.get(reverse("view_dashboards:productivity"))
        self.assertContains(page, "sidebar-menu-badge")
        page = self.client.get(reverse("view_dashboards:alert_list"))
        self.assertContains(page, "<tbody data-live>")
        self.assertContains(page, "setInterval(refresh, 10000)")
        self.assertFalse(AppAlert.objects.filter(seen=False).exists())
        page = self.client.get(reverse("view_dashboards:productivity"))
        self.assertNotContains(page, "sidebar-menu-badge")


class TelegramBillingTests(TestCase):
    def report(self, overdue=False, error=""):
        return {
            "ok": not error, "error": error, "overdue": overdue, "cycle": "2026-12",
            "overdue_amount": 12.5 if overdue else 0.0, "overdue_amount_label": "$12.50",
            "total_label": "$30.00", "paid_label": "$10.00", "pending_label": "$20.00", "cash_label": "$0.00",
            "rows": [{"product": "Server \n", "total_label": "$30.00", "paid_label": "$10.00", "pending_label": "$20.00"}],
        }

    def test_summary_once_a_day_and_overdue_changes(self):
        from apps.virtuals.telegram_billing import notify
        morning = timezone.make_aware(datetime(2026, 12, 28, 8, 0))
        nine = morning + timedelta(hours=1)
        with patch("apps.virtuals.telegram_billing.send_message") as send:
            self.assertEqual(notify(self.report(), morning), "")
            self.assertEqual(notify(self.report(), nine), "summary")
            self.assertIn("Server: $30.00 / $10.00 / $20.00", send.call_args.args[0])
            self.assertEqual(notify(self.report(), nine + timedelta(hours=1)), "")
            self.assertEqual(notify(self.report(overdue=True), nine + timedelta(hours=2)), "overdue")
            self.assertIn("Unpaid bill: $12.50", send.call_args.args[0])
            self.assertEqual(notify(self.report(overdue=True), nine + timedelta(hours=3)), "")
            self.assertEqual(notify(self.report(), nine + timedelta(hours=4)), "cleared")
            self.assertEqual(notify(self.report(), nine + timedelta(days=1)), "summary")

    def test_failed_read_or_send_is_tried_again(self):
        from apps.virtuals.models import BillingNotice
        from apps.virtuals.telegram_billing import TelegramError, notify
        nine = timezone.make_aware(datetime(2026, 12, 28, 9, 0))
        with patch("apps.virtuals.telegram_billing.send_message", side_effect=TelegramError("down")):
            with self.assertRaises(TelegramError):
                notify(self.report(error="no access"), nine)
            with self.assertRaises(TelegramError):
                notify(self.report(overdue=True), nine)
        self.assertFalse(BillingNotice.objects.filter(overdue=True).exists())
