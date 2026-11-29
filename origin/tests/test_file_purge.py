"""MIP-2281: the `file-purge` cron asks backend-django, which runs the three file-deleting purges
in a child process, only as `FILE_PURGE_MODE` says."""

from __future__ import annotations

import time
from io import StringIO
from pathlib import Path
from unittest import mock

import requests
from django.core import signing
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings

from origin.management.commands import run_file_purge, trigger_file_purge
from origin.models.common.ops_models import CronHeartbeat, OpsAlert
from origin.services import file_purge, ops_alerts
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v2/internal/file-purge/"
REPO = Path(__file__).resolve().parents[2]
PURGES = ("purge_deleted_tasks", "purge_detached_note_attachments", "purge_orphaned_task_files")


class BeatBase(BaseAPITestCase):
    """The heartbeat closes idle connections, which inside a test's transaction would close it."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch("origin.services.ops_alerts.close_old_connections")
        patcher.start()
        self.addCleanup(patcher.stop)


class ModeTests(BaseAPITestCase):
    def test_off_unless_a_known_value(self):
        for value, expected in (
            ("", "off"),
            ("off", "off"),
            ("1", "off"),
            ("true", "off"),
            ("delete", "off"),
            ("dry-run", "dry-run"),
            (" Dry-Run ", "dry-run"),
            ("apply", "apply"),
        ):
            with self.subTest(value=value), override_settings(FILE_PURGE_MODE=value):
                self.assertEqual(file_purge.mode(), expected)

    def test_off_is_the_default(self):
        self.assertIn('os.environ.get("FILE_PURGE_MODE", "")', (REPO / "apis/settings.py").read_text())


@mock.patch.object(file_purge, "_spawn")
class TriggerViewTests(BeatBase):
    def setUp(self):
        super().setUp()
        cache.clear()  # the route's per-address throttle

    def post(self, token=None):
        self.client.credentials()  # no member signs this call
        headers = {} if token is None else {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        return self.client.post(URL, **headers)

    def assertRefused(self, response, spawn):
        self.assertEqual(response.status_code, 404)
        spawn.assert_not_called()
        self.assertFalse(CronHeartbeat.objects.filter(name="file-purge").exists())

    @override_settings(FILE_PURGE_MODE="apply")
    def test_no_token_or_a_wrong_one_is_404(self, spawn):
        wrong_salt = signing.dumps(file_purge.CRON_NAME, salt="something-else")
        wrong_value = signing.dumps("other", salt=file_purge._SALT)
        for token in (None, "", "nonsense", wrong_salt, wrong_value):
            with self.subTest(token=token):
                self.assertRefused(self.post(token), spawn)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_a_members_session_is_not_a_signature(self, spawn):
        response = self.client.post(URL)  # the test client's own JWT
        self.assertRefused(response, spawn)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_an_old_token_is_refused(self, spawn):
        with mock.patch("time.time", return_value=time.time() - file_purge.TOKEN_MAX_AGE - 5):
            token = file_purge.make_token()
        self.assertRefused(self.post(token), spawn)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_a_token_of_another_secret_key_is_refused(self, spawn):
        with override_settings(SECRET_KEY="another-key-another-key-another-key-xx"):
            token = file_purge.make_token()
        self.assertRefused(self.post(token), spawn)

    @override_settings(FILE_PURGE_MODE="")
    def test_off_starts_nothing_and_beats(self, spawn):
        response = self.post(file_purge.make_token())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "off", "mode": "off"})
        spawn.assert_not_called()
        self.assertIsNotNone(CronHeartbeat.objects.get(name="file-purge").last_succeeded_at)

    @override_settings(FILE_PURGE_MODE="dry-run")
    def test_on_starts_a_child_and_does_not_claim_success(self, spawn):
        spawn.return_value.wait.return_value = 0
        response = self.post(file_purge.make_token())
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"status": "started", "mode": "dry-run"})
        spawn.assert_called_once_with()
        # The run records its own success; the accepted call is not one.
        self.assertFalse(CronHeartbeat.objects.filter(name="file-purge").exists())

    @override_settings(FILE_PURGE_MODE="apply")
    def test_a_spawn_that_fails_is_a_failed_run(self, spawn):
        spawn.side_effect = OSError("no memory")
        response = self.post(file_purge.make_token())
        self.assertEqual(response.status_code, 503)
        self.assertIsNotNone(CronHeartbeat.objects.get(name="file-purge").last_failed_at)
        self.assertTrue(OpsAlert.objects.filter(key="cron:file-purge").exists())

    @override_settings(FILE_PURGE_MODE="apply")
    def test_the_route_is_throttled_per_address(self, spawn):
        cache.clear()
        self.addCleanup(cache.clear)
        codes = [self.post("nonsense").status_code for _ in range(11)]
        self.assertEqual(codes, [404] * 10 + [429])
        spawn.assert_not_called()

    def test_get_is_not_a_way_in(self, spawn):
        self.client.credentials()
        self.assertEqual(self.client.get(URL).status_code, 405)
        spawn.assert_not_called()


class SpawnTests(BaseAPITestCase):
    def test_the_child_is_a_separate_process_running_the_runner_with_its_heartbeat(self):
        with mock.patch.object(file_purge.subprocess, "Popen") as popen:
            file_purge._spawn()
        argv = popen.call_args.args[0]
        self.assertEqual(argv[2:], ["run_file_purge", "--as-child", "--heartbeat", "file-purge"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_a_child_that_overruns_is_killed(self):
        proc = mock.Mock()
        proc.wait.side_effect = [file_purge.subprocess.TimeoutExpired("x", 1), -9]
        with self.assertLogs(file_purge.logger, "ERROR"):
            file_purge._reap(proc)
        proc.kill.assert_called_once_with()


class RunnerTests(BeatBase):
    def run_it(self, **options):
        calls = []

        def fake(name, **kwargs):
            calls.append((name, kwargs))

        out = StringIO()
        with mock.patch.object(run_file_purge, "call_command", side_effect=fake):
            call_command("run_file_purge", stdout=out, **options)
        return calls, out.getvalue()

    @override_settings(FILE_PURGE_MODE="")
    def test_off_calls_no_purge(self):
        calls, out = self.run_it()
        self.assertEqual(calls, [])
        self.assertIn("off", out)

    @override_settings(FILE_PURGE_MODE="dry-run")
    def test_dry_run_never_applies(self):
        calls, _ = self.run_it()
        self.assertEqual([name for name, _ in calls], list(PURGES))
        for name, kwargs in calls:
            with self.subTest(name=name):
                self.assertFalse(kwargs["apply"])
                self.assertFalse(kwargs["yes"])

    @override_settings(FILE_PURGE_MODE="apply")
    def test_apply_applies_in_small_batches_and_never_takes_live_tasks_files(self):
        calls, _ = self.run_it()
        self.assertEqual([name for name, _ in calls], list(PURGES))
        self.assertEqual([k["limit"] for _, k in calls], [20, 100, 100])
        for name, kwargs in calls:
            with self.subTest(name=name):
                self.assertTrue(kwargs["apply"])
                self.assertTrue(kwargs["yes"])
                self.assertNotIn("include_live_tasks", kwargs)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_a_failing_step_does_not_stop_the_others_and_fails_the_run(self):
        seen = []

        def fake(name, **kwargs):
            seen.append(name)
            if name == PURGES[0]:
                raise RuntimeError("secret-file-name.pdf")

        with mock.patch.object(run_file_purge, "call_command", side_effect=fake):
            # No assertLogs: it would cut the logger off from the tripwire that fails the run.
            with self.assertRaises(CommandError) as raised:
                call_command("run_file_purge", "--heartbeat", "file-purge", stdout=StringIO())
        self.assertEqual(seen, list(PURGES))
        self.assertIn(PURGES[0], str(raised.exception))
        self.assertNotIn("secret-file-name", str(raised.exception))
        self.assertIsNotNone(CronHeartbeat.objects.get(name="file-purge").last_failed_at)

    @override_settings(FILE_PURGE_MODE="dry-run")
    def test_the_real_commands_run_end_to_end_and_beat(self):
        out = StringIO()
        call_command("run_file_purge", "--heartbeat", "file-purge", stdout=out)
        for name in ("purge_deleted_tasks: DRY RUN", "purge_orphaned_task_files: DRY RUN"):
            self.assertIn(name, out.getvalue())
        self.assertIsNotNone(CronHeartbeat.objects.get(name="file-purge").last_succeeded_at)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_a_second_run_while_one_holds_the_lock_does_nothing(self):
        # A second connection stands for the other process: the lock is per session.
        other = connection.copy()
        try:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", [run_file_purge._LOCK_KEY])
            calls, out = self.run_it()
        finally:
            other.close()
        self.assertEqual(calls, [])
        self.assertIn("holds the lock", out)

    def test_only_a_child_lowers_its_priority(self):
        with override_settings(FILE_PURGE_MODE="dry-run"):
            with mock.patch.object(run_file_purge, "_lower_priority") as lower:
                self.run_it()
                lower.assert_not_called()
                self.run_it(as_child=True)
                lower.assert_called_once_with()


@mock.patch.dict("os.environ", {"DJANGO_BASE_URL": "https://api.example.com/"})
class TriggerCommandTests(BaseAPITestCase):
    def answer(self, code=202, body=None):
        response = mock.Mock(status_code=code)
        response.json.return_value = body or {"status": "started", "mode": "apply"}
        return response

    def test_posts_a_valid_token_and_deletes_nothing_itself(self):
        out = StringIO()
        with mock.patch.object(trigger_file_purge.requests, "post") as post:
            post.return_value = self.answer()
            with mock.patch.object(run_file_purge, "call_command") as purge:
                call_command("trigger_file_purge", stdout=out)
        purge.assert_not_called()
        self.assertEqual(post.call_args.args[0], "https://api.example.com" + URL)
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        token = post.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        self.assertTrue(file_purge.token_is_valid(token))
        self.assertIn("started (mode apply)", out.getvalue())

    def test_a_refusal_or_an_unreachable_server_fails_the_cron(self):
        for effect in (self.answer(404), self.answer(500), requests.ConnectionError()):
            with self.subTest(effect=effect):
                kwargs = (
                    {"side_effect": effect}
                    if isinstance(effect, Exception)
                    else {"return_value": effect}
                )
                with mock.patch.object(trigger_file_purge.requests, "post", **kwargs):
                    with self.assertRaises(CommandError):
                        call_command("trigger_file_purge", stdout=StringIO())

    def test_the_token_never_leaves_in_plaintext_to_a_public_host(self):
        for url, ok in (
            ("", False),
            ("ftp://api.example.com", False),
            ("http://api.example.com", False),
            ("http://backend-django.railway.internal:8080", True),
        ):
            with self.subTest(url=url), mock.patch.dict("os.environ", {"DJANGO_BASE_URL": url}):
                with mock.patch.object(trigger_file_purge.requests, "post") as post:
                    post.return_value = self.answer()
                    if ok:
                        call_command("trigger_file_purge", stdout=StringIO())
                    else:
                        with self.assertRaises(CommandError):
                            call_command("trigger_file_purge", stdout=StringIO())
                        post.assert_not_called()


class CronTests(BeatBase):
    def block(self):
        text = (REPO / ".railway" / "railway.ts").read_text()
        start = text.index('service("file-purge"')
        return text[start : text.index("\n  });", start)]

    def test_the_cron_only_asks_and_does_not_beat_itself(self):
        block = self.block()
        self.assertIn('startCommand: "python /app/manage.py trigger_file_purge"', block)
        self.assertIn('cronSchedule: "50 4 * * *"', block)
        for var in ("DJANGO_BASE_URL", "DJANGO_SECRET_KEY"):
            self.assertIn(f"{var}: preserve()", block)
        # The switch is on backend-django, never on the caller.
        self.assertNotIn("FILE_PURGE_MODE", block)

    def test_it_is_watched_from_its_first_report_not_before(self):
        self.assertIn("file-purge", ops_alerts.CRON_SCHEDULES)
        CronHeartbeat.objects.create(name=ops_alerts.TICK_NAME, first_seen_at="2027-01-01T00:00Z")
        later = ops_alerts.timezone.now().replace(year=2028)
        self.assertNotIn("file-purge", ops_alerts._never_started(later))
        ops_alerts.cron_started("file-purge")
        self.assertIn("file-purge", ops_alerts.check_crons(now=later))
