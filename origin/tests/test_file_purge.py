"""MIP-2281: the `file-purge` cron asks backend-django, which runs the three file-deleting purges
in a child process, only as `FILE_PURGE_MODE` says."""

from __future__ import annotations

import re
import subprocess
import sys
from io import StringIO
from pathlib import Path
from unittest import mock

import requests
from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from origin.management.commands import run_file_purge
from origin.models.common.ops_models import CronHeartbeat, OpsAlert
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.services import file_purge, ops_alerts, orphaned_task_files
from origin.tests.test_base import BaseAPITestCase
from scripts import trigger_file_purge

URL = "/api/v2/internal/file-purge/"
REPO = Path(__file__).resolve().parents[2]
PURGES = ("purge_deleted_tasks", "purge_detached_note_attachments", "purge_orphaned_task_files")
TOKEN = "test-purge-token-0123456789abcdef0123456789"
SCRIPT = REPO / "scripts" / "trigger_file_purge.py"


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
        self.assertIn(
            'os.environ.get("FILE_PURGE_MODE", "")', (REPO / "apis/settings.py").read_text()
        )


@mock.patch.object(file_purge, "_spawn")
@override_settings(FILE_PURGE_TRIGGER_TOKEN=TOKEN)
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
        for token in (None, "", "nonsense", TOKEN[:-1], TOKEN + "x", TOKEN.upper(), "é" * 40):
            with self.subTest(token=token):
                self.assertRefused(self.post(token), spawn)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_an_unset_or_short_token_refuses_every_call(self, spawn):
        for configured in ("", "short", "x" * (file_purge.MIN_TOKEN_LENGTH - 1)):
            for presented in (None, "", configured, TOKEN):
                cache.clear()
                with (
                    self.subTest(configured=configured, presented=presented),
                    override_settings(FILE_PURGE_TRIGGER_TOKEN=configured),
                ):
                    self.assertRefused(self.post(presented), spawn)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_the_master_secrets_do_not_open_the_route(self, spawn):
        for secret in (settings.SECRET_KEY, settings.SIMPLE_JWT["SIGNING_KEY"]):
            self.assertRefused(self.post(secret), spawn)

    def test_the_token_is_compared_in_constant_time(self, spawn):
        with mock.patch.object(file_purge.hmac, "compare_digest", return_value=False) as compare:
            self.assertFalse(file_purge.token_is_valid(TOKEN))
        compare.assert_called_once_with(TOKEN.encode(), TOKEN.encode())

    def test_the_token_has_no_default(self, spawn):
        self.assertIn(
            'os.environ.get("FILE_PURGE_TRIGGER_TOKEN", "")',
            (REPO / "apis/settings.py").read_text(),
        )

    @override_settings(FILE_PURGE_MODE="apply")
    def test_a_members_session_is_not_the_token(self, spawn):
        response = self.client.post(URL)  # the test client's own JWT
        self.assertRefused(response, spawn)

    @override_settings(FILE_PURGE_MODE="")
    def test_off_starts_nothing_and_beats(self, spawn):
        response = self.post(TOKEN)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "off", "mode": "off"})
        spawn.assert_not_called()
        self.assertIsNotNone(CronHeartbeat.objects.get(name="file-purge").last_succeeded_at)

    @override_settings(FILE_PURGE_MODE="dry-run")
    def test_on_starts_a_child_and_does_not_claim_success(self, spawn):
        spawn.return_value.wait.return_value = 0
        response = self.post(TOKEN)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"status": "started", "mode": "dry-run"})
        spawn.assert_called_once_with()
        # The run records its own success; the accepted call is not one.
        self.assertFalse(CronHeartbeat.objects.filter(name="file-purge").exists())

    @override_settings(FILE_PURGE_MODE="apply")
    def test_a_spawn_that_fails_is_a_failed_run(self, spawn):
        spawn.side_effect = OSError("no memory")
        response = self.post(TOKEN)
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
        with (
            self.assertLogs(file_purge.logger, "ERROR"),
            mock.patch.object(file_purge.ops_alerts, "cron_failed") as failed,
        ):
            file_purge._reap(proc, timezone.now())
        proc.kill.assert_called_once_with()
        failed.assert_called_once_with("file-purge", mock.ANY)

    def test_a_child_that_dies_without_saying_so_is_a_failed_run(self):
        started = timezone.now()
        with mock.patch("origin.services.ops_alerts.close_old_connections"):
            file_purge._reap(mock.Mock(**{"wait.return_value": -9}), started)
        beat = CronHeartbeat.objects.get(name="file-purge")
        self.assertEqual(beat.last_error, "run exited -9")
        self.assertTrue(OpsAlert.objects.filter(key="cron:file-purge").exists())

    def test_a_run_that_recorded_its_own_failure_keeps_its_reason(self):
        started = timezone.now()
        with mock.patch("origin.services.ops_alerts.close_old_connections"):
            ops_alerts.cron_failed("file-purge", "the real reason")
            file_purge._reap(mock.Mock(**{"wait.return_value": 1}), started)
            file_purge._reap(mock.Mock(**{"wait.return_value": 0}), started)
        self.assertEqual(CronHeartbeat.objects.get(name="file-purge").last_error, "the real reason")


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
            # Both patched: a real alarm would kill the test process later.
            with (
                mock.patch.object(run_file_purge, "_lower_priority") as lower,
                mock.patch.object(run_file_purge.signal, "alarm") as alarm,
            ):
                self.run_it()
                lower.assert_not_called()
                alarm.assert_not_called()
                self.run_it(as_child=True)
                lower.assert_called_once_with()
                alarm.assert_called_once_with(file_purge.CHILD_DEADLINE_SECONDS)
        self.assertGreater(file_purge.CHILD_DEADLINE_SECONDS, file_purge.RUN_TIMEOUT_SECONDS)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_a_file_that_could_not_be_deleted_fails_the_run(self):
        # The purge commands count such files and carry on; the run must still not read as done.
        report = orphaned_task_files.OrphanReport(apply=True, limit=100)
        report.errors = 2
        with mock.patch.object(orphaned_task_files, "scan", return_value=report):
            with self.assertRaises(CommandError):
                call_command("run_file_purge", "--heartbeat", "file-purge", stdout=StringIO())
        self.assertIsNotNone(CronHeartbeat.objects.get(name="file-purge").last_failed_at)


class RunCountsTests(BeatBase):
    """MIP-2986: each run leaves one audit row of COUNTS, so it can be read without the logs."""

    @staticmethod
    def rows():
        return list(
            SecurityEvent.objects.filter(
                action=SecurityAction.OPS_COMMAND, metadata__phase="counts"
            ).order_by("event_id")
        )

    def run_real(self, *extra):
        out = StringIO()
        call_command("run_file_purge", *extra, stdout=out)
        return out.getvalue()

    @override_settings(FILE_PURGE_MODE="dry-run")
    def test_a_dry_run_writes_one_row_of_counts(self):
        out = self.run_real()
        (row,) = self.rows()
        meta = row.metadata
        self.assertEqual(meta["command"], "run_file_purge")
        self.assertEqual(meta["mode"], "dry-run")
        for key in ("seen", "selected", "deleted", "bytes_freed", "errors", "failed_steps"):
            self.assertIsInstance(meta[key], int, key)
        self.assertEqual(meta["deleted"], 0)
        self.assertEqual(set(meta["steps"]), set(PURGES))
        self.assertIn("run_file_purge: counts mode=dry-run", out)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_an_apply_run_writes_the_counts_of_what_it_deleted(self):
        report = orphaned_task_files.OrphanReport(apply=True, limit=100)
        report.scanned, report.selected, report.removed = 7, 3, 3
        report.removed_bytes, report.errors = 2048, 0
        with mock.patch.object(orphaned_task_files, "scan", return_value=report):
            out = self.run_real()
        (row,) = self.rows()
        meta = row.metadata
        self.assertEqual(meta["mode"], "apply")
        self.assertEqual(meta["steps"]["purge_orphaned_task_files"]["deleted"], 3)
        self.assertEqual(meta["deleted"], 3)
        self.assertEqual(meta["bytes_freed"], 2048)
        self.assertGreaterEqual(meta["seen"], 7)
        self.assertIn("deleted=3", out)
        self.assertIn("bytes_freed=2048", out)

    @override_settings(FILE_PURGE_MODE="apply")
    def test_the_row_holds_numbers_only_never_a_name_or_path(self):
        report = orphaned_task_files.OrphanReport(apply=True, limit=100)
        report.errors = 1
        report.kept["secret-name.pdf under tasks/5/"] = 2  # a reason key must never be copied
        with mock.patch.object(orphaned_task_files, "scan", return_value=report):
            with self.assertRaises(CommandError):
                self.run_real()
        (row,) = self.rows()
        self.assertEqual(row.metadata["errors"], 1)
        # The step logs the undeleted file at ERROR, which fails it (and so the run).
        self.assertEqual(row.metadata["failed_steps"], 1)
        self.assertNotIn("secret-name", str(row.metadata) + row.target_label + row.actor_label)
        allowed = {"command", "phase", "mode", "seen", "selected", "deleted", "bytes_freed"}
        allowed |= {"errors", "failed_steps", "steps"}
        self.assertEqual(set(row.metadata), allowed)
        for step in row.metadata["steps"].values():
            self.assertTrue(all(isinstance(v, int) for v in step.values()))

    @override_settings(FILE_PURGE_MODE="apply")
    def test_a_failed_step_is_counted_and_the_row_is_still_written(self):
        def fake(name, **kwargs):
            if name == PURGES[0]:
                raise RuntimeError("secret-file-name.pdf")

        with mock.patch.object(run_file_purge, "call_command", side_effect=fake):
            with self.assertRaises(CommandError):
                call_command("run_file_purge", stdout=StringIO())
        (row,) = self.rows()
        self.assertEqual(row.metadata["failed_steps"], 1)
        self.assertNotIn("secret-file-name", str(row.metadata))

    @override_settings(FILE_PURGE_MODE="")
    def test_off_and_a_held_lock_write_no_row(self):
        self.run_real()
        self.assertEqual(self.rows(), [])

    @override_settings(FILE_PURGE_MODE="dry-run")
    def test_the_next_trigger_answers_with_the_last_run_counts(self):
        self.run_real()
        with (
            mock.patch.object(file_purge, "_spawn") as spawn,
            override_settings(FILE_PURGE_TRIGGER_TOKEN=TOKEN),
        ):
            spawn.return_value.wait.return_value = 0
            self.client.credentials()
            cache.clear()
            body = self.client.post(URL, HTTP_AUTHORIZATION=f"Bearer {TOKEN}").json()
        self.assertEqual(body["last_run"]["mode"], "dry-run")
        self.assertEqual(body["last_run"]["deleted"], 0)
        self.assertNotIn("steps", body["last_run"])

    def test_the_cron_script_prints_the_counts_on_one_line(self):
        last = {"mode": "apply", "seen": 9, "selected": 4, "deleted": 4, "bytes_freed": 512}
        last["errors"] = 0
        response = mock.Mock(status_code=202)
        response.json.return_value = {"status": "started", "mode": "apply", "last_run": last}
        with mock.patch.object(trigger_file_purge.requests, "post", return_value=response):
            line = trigger_file_purge.trigger(TriggerScriptTests.ENV)
        self.assertEqual(
            line,
            "trigger_file_purge: started (mode apply); last run: mode=apply seen=9 selected=4 "
            "deleted=4 bytes_freed=512 errors=0",
        )
        self.assertNotIn("\n", line)


class TriggerScriptTests(SimpleTestCase):
    ENV = {"DJANGO_BASE_URL": "https://api.example.com/", "FILE_PURGE_TRIGGER_TOKEN": TOKEN}

    def answer(self, code=202, body=None):
        response = mock.Mock(status_code=code)
        response.json.return_value = body or {"status": "started", "mode": "apply"}
        return response

    def test_posts_the_token_to_the_route_and_follows_no_redirect(self):
        with mock.patch.object(trigger_file_purge.requests, "post") as post:
            post.return_value = self.answer()
            line = trigger_file_purge.trigger(self.ENV)
        self.assertEqual(post.call_args.args[0], "https://api.example.com" + URL)
        self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": f"Bearer {TOKEN}"})
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(line, "trigger_file_purge: started (mode apply)")

    def test_it_agrees_with_the_server(self):
        self.assertEqual(trigger_file_purge.TRIGGER_PATH, file_purge.TRIGGER_PATH)
        self.assertEqual(trigger_file_purge.TRIGGER_PATH, URL)
        self.assertEqual(trigger_file_purge.COUNT_KEYS, file_purge.COUNT_KEYS)

    def test_a_refusal_or_an_unreachable_server_fails_without_naming_the_token(self):
        for effect in (
            self.answer(404),
            self.answer(500),
            self.answer(301),
            requests.ConnectionError(f"Bearer {TOKEN}"),
            requests.exceptions.InvalidHeader(f"Bearer {TOKEN}"),
        ):
            with self.subTest(effect=effect):
                kwargs = (
                    {"side_effect": effect}
                    if isinstance(effect, Exception)
                    else {"return_value": effect}
                )
                err = StringIO()
                with (
                    mock.patch.object(trigger_file_purge.requests, "post", **kwargs),
                    mock.patch.dict("os.environ", self.ENV),
                    mock.patch("sys.stderr", err),
                ):
                    self.assertEqual(trigger_file_purge.main(), 1)
                self.assertIn("trigger_file_purge:", err.getvalue())
                self.assertNotIn(TOKEN, err.getvalue())

    def test_a_200_that_is_not_our_answer_is_a_failure(self):
        html = self.answer(200)
        html.json.side_effect = ValueError("not json")
        for response in (html, self.answer(200, {"x": 1}), self.answer(200, ["started"])):
            with (
                self.subTest(response=response.json),
                mock.patch.object(trigger_file_purge.requests, "post", return_value=response),
                self.assertRaises(trigger_file_purge.TriggerError),
            ):
                trigger_file_purge.trigger(self.ENV)

    def test_nothing_is_sent_without_a_token_or_in_plaintext_to_a_public_host(self):
        for url, token, ok in (
            ("", TOKEN, False),
            ("ftp://api.example.com", TOKEN, False),
            ("http://api.example.com", TOKEN, False),
            ("https://api.example.com", "", False),
            ("http://backend-django.railway.internal:8080", TOKEN, True),
        ):
            env = {"DJANGO_BASE_URL": url, "FILE_PURGE_TRIGGER_TOKEN": token}
            with (
                self.subTest(url=url, token=bool(token)),
                mock.patch.object(trigger_file_purge.requests, "post") as post,
            ):
                post.return_value = self.answer()
                if ok:
                    trigger_file_purge.trigger(env)
                else:
                    with self.assertRaises(trigger_file_purge.TriggerError):
                        trigger_file_purge.trigger(env)
                    post.assert_not_called()

    def test_it_runs_as_a_script_with_no_django_and_none_of_the_apps_secrets(self):
        # The cron's container holds two variables. `-I` and an empty environment: a settings
        # import would fail or would need more than these.
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT)], env={}, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("DJANGO_BASE_URL", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        imports = re.findall(r"^(?:from|import) +([\w.]+)", SCRIPT.read_text(), re.M)
        for module in imports:
            self.assertNotIn(module.split(".")[0], {"django", "apis", "origin"})


class CronTests(BeatBase):
    def block(self):
        text = (REPO / ".railway" / "railway.ts").read_text()
        start = text.index('service("file-purge"')
        return text[start : text.index("\n  });", start)]

    def test_the_cron_only_asks_and_does_not_beat_itself(self):
        block = self.block()
        self.assertIn('startCommand: "python /app/scripts/trigger_file_purge.py"', block)
        self.assertIn('cronSchedule: "50 4 * * *"', block)

    def test_the_cron_holds_its_address_and_its_own_token_only(self):
        # No master secret, no database, and the switch is on backend-django, never the caller.
        env = re.search(r"env: \{(.*?)\}", self.block(), re.S).group(1)
        self.assertEqual(
            sorted(re.findall(r"(\w+): preserve\(\)", env)),
            ["DJANGO_BASE_URL", "FILE_PURGE_TRIGGER_TOKEN"],
        )
        self.assertEqual(len(env.strip().splitlines()), 2)

    def test_it_is_watched_from_its_first_report_not_before(self):
        self.assertIn("file-purge", ops_alerts.CRON_SCHEDULES)
        CronHeartbeat.objects.create(name=ops_alerts.TICK_NAME, first_seen_at="2027-01-01T00:00Z")
        later = ops_alerts.timezone.now().replace(year=2028)
        self.assertNotIn("file-purge", ops_alerts._never_started(later))
        ops_alerts.cron_started("file-purge")
        self.assertIn("file-purge", ops_alerts.check_crons(now=later))
