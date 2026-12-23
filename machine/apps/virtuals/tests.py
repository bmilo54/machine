import json
from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.profiles.models import Company, Leadership
from apps.virtuals.agent import agent_script, agent_token, day_totals, record_samples
from apps.virtuals.models import AgentDevice, AgentSpan, VirtualMachine
from apps.virtuals.screen_summary import _read_frames, job_key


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

    def test_write_report_starts_reading_and_returns(self):
        admin = User.objects.create_user("report-admin")
        admin.groups.add(Group.objects.get_or_create(name="superadmin")[0])
        self.client.force_login(admin)
        rows = [{"file_path": "a.mp4"}, {"file_path": "b.mp4"}]
        with patch("view_dashboards.reports.views.recording_rows", return_value=rows), \
                patch("view_dashboards.reports.views.start_reading", return_value=True) as start:
            response = self.client.post(reverse("view_dashboards:report_summarize"), {
                "from": "17/12/2026",
                "to": "23/12/2026",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["remaining"], 2)
        self.assertTrue(response.json()["started"])
        start.assert_called_once()

    def test_status_uses_the_running_job_count(self):
        admin = User.objects.create_user("report-admin")
        admin.groups.add(Group.objects.get_or_create(name="superadmin")[0])
        self.client.force_login(admin)
        from django.core.cache import cache
        cache.set(job_key(admin.pk, "17/12/2026", "23/12/2026"), {"state": "running", "remaining": 4}, 60)
        with patch("view_dashboards.reports.views.recording_rows") as rows:
            response = self.client.get(reverse("view_dashboards:report_status"), {
                "from": "17/12/2026",
                "to": "23/12/2026",
            })
        rows.assert_not_called()
        self.assertEqual(response.json()["remaining"], 4)
        self.assertTrue(response.json()["running"])
