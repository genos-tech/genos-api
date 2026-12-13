"""Audit of operator management commands in production (MIP-2260)."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
from unittest import mock

from django.conf import settings
from django.core.management import get_commands
from django.core.management.base import BaseCommand, CommandError
from django.test import TestCase

from origin.models.common.ops_models import OpsAlert
from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.services import operator_audit

PROD = {"RAILWAY_ENVIRONMENT": "production"}
TEAM = "0f8b6a52-1c2d-4e3f-9a4b-5c6d7e8f9012"
SCHEDULE = "1a9c7b63-2d3e-4f50-8b5c-6d7e8f901234"


class _Cmd(BaseCommand):
    """A stand-in command whose body is set per test."""

    body = staticmethod(lambda: None)

    def add_arguments(self, parser):
        parser.add_argument("pos", nargs="*")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--email", default="")
        parser.add_argument("--reason", default="")
        parser.add_argument("--heartbeat", default="")
        parser.add_argument("-c", dest="c", default="")

    def handle(self, *args, **options):
        type(self).body()


def _accept_real_flags(self, parser):
    parser.add_argument("--recreate", action="store_true")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--as-child", action="store_true")
    parser.add_argument("--team-id", default="")
    parser.add_argument("--entity-types", nargs="+")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--repair", action="store_true")
    parser.add_argument("--schedule", default="")
    parser.add_argument("--claim", default="")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--days", default="")
    parser.add_argument("--heartbeat", default="")


def _run(name, *args, body=lambda: None, env=PROD):
    _Cmd.body = staticmethod(body)
    cmd = _Cmd(stdout=io.StringIO(), stderr=io.StringIO())
    # `run_from_argv` closes every connection when it ends, which would end the test's own.
    with (
        mock.patch.dict("os.environ", env, clear=False),
        mock.patch("django.core.management.base.connections.close_all"),
    ):
        # The class method installed by AppConfig.ready() is what manage.py goes through.
        BaseCommand.run_from_argv(cmd, ["manage.py", name, *args])


def _rows(action=None):
    qs = SecurityEvent.objects.all().order_by("event_id")
    return list(qs.filter(action=action) if action else qs)


class RedactArgsTests(TestCase):
    def test_sensitive_flag_values_are_dropped(self):
        out = operator_audit.redact_args(
            ["--email", "someone@example.com", "--token=abc", "--dry-run", "--reason", "cleanup"]
        )
        self.assertEqual(
            out, ["--email", "[REDACTED]", "--token=[REDACTED]", "--dry-run", "--reason", "cleanup"]
        )
        self.assertNotIn("someone", " ".join(out))

    def test_email_and_secret_in_a_positional_or_plain_value_are_masked(self):
        out = operator_audit.redact_args(["me@example.com", "--note=mail me@example.com"])
        joined = " ".join(out)
        self.assertNotIn("me@example.com", joined)

    def test_long_argument_lists_and_values_are_cut(self):
        out = operator_audit.redact_args(["x" * 500] + ["a"] * 40)
        self.assertLessEqual(len(out[0]), 120)
        self.assertEqual(out[-1], "...(+21 more)")


class OperatorAuditTests(TestCase):
    def test_not_production_writes_nothing(self):
        _run("somecmd", env={"RAILWAY_ENVIRONMENT": "staging"})
        _run("somecmd", env={"RAILWAY_ENVIRONMENT": ""})
        self.assertEqual(_rows(), [])

    def test_listed_command_writes_started_and_finished_without_alert(self):
        _run("migrate", "--reason", "deploy")
        rows = _rows()
        self.assertEqual([r.action for r in rows], [SecurityAction.OPS_COMMAND] * 2)
        self.assertEqual([r.metadata["phase"] for r in rows], ["started", "finished"])
        self.assertEqual(rows[0].source, SecuritySource.OPERATOR)
        self.assertEqual(rows[0].target_id, "migrate")
        self.assertTrue(rows[0].actor_label.startswith("os:"))
        self.assertEqual(rows[0].metadata["args"], ["--reason", "deploy"])
        self.assertIn("duration_seconds", rows[1].metadata)
        self.assertFalse(OpsAlert.objects.exists())

    def test_email_flag_value_never_reaches_the_row(self):
        _run("migrate", "--email", "victim@example.com", "--reason=x victim@example.com")
        for row in _rows():
            self.assertNotIn("victim", str(row.metadata) + row.target_label)

    def test_unlisted_interactive_command_alerts(self):
        _run("repair_everything", "--reason", "x")
        actions = [r.action for r in _rows()]
        self.assertIn(SecurityAction.ALERT_OPS_COMMAND_UNLISTED, actions)
        alert = OpsAlert.objects.get()
        self.assertIn("repair_everything", alert.summary)
        self.assertEqual(alert.kind, "security")

    def test_planned_runbook_commands_do_not_alert(self):
        runs = [
            ("operator_cutoff",),
            ("sync_official_skills",),
            ("sync_official_skills", "--apply"),
            ("sync_official_skills", "--reason", "x"),
            ("throttle_denials", "--reason", "x"),
            ("media_check",),
            ("opensearch_setup",),
        ]
        for argv in runs:
            with self.subTest(argv=argv):
                seen = len(_rows())  # append-only: only the rows of this run
                _run(*argv)
                new = [r.action for r in _rows()[seen:]]
                self.assertEqual(new, [SecurityAction.OPS_COMMAND] * 2)
        self.assertFalse(OpsAlert.objects.exists())

    def test_command_allowed_only_bare_alerts_with_any_argument(self):
        runs = [
            ("opensearch_setup", "--recreate"),
            ("opensearch_setup", "--recr"),  # argparse accepts the abbreviation
            ("media_check", "--list"),
        ]
        for argv in runs:
            with self.subTest(argv=argv):
                seen = len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
                # `_Cmd` does not take these flags; the audit runs before parsing anyway.
                with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
                    _run(*argv)
                self.assertEqual(len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED)), seen + 1)

    def test_triggered_file_purge_run_does_not_alert_but_is_recorded(self):
        from origin.services import file_purge

        argv = file_purge._spawn_argv()[3:]  # after python, manage.py, command name
        self.assertEqual(tuple(argv), operator_audit.ALLOWED_EXACT_ARGV["run_file_purge"])
        with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
            _run("run_file_purge", *argv, env={**PROD, "RAILWAY_SERVICE_NAME": "backend-django"})
        self.assertFalse(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
        self.assertEqual(len(_rows(SecurityAction.OPS_COMMAND)), 2)
        self.assertFalse(OpsAlert.objects.exists())

    def test_api_key_expiry_notice_as_the_cron_declares_it_does_not_alert(self):
        """MIP-795: the argv of the `api-key-expiry-notice` cron, read from the railway config."""
        import re
        from pathlib import Path

        config = (Path(settings.BASE_DIR) / ".railway" / "railway.ts").read_text()
        found = re.search(
            r'startCommand: "python /app/manage\.py (notify_expiring_api_keys[^"]*)"', config
        )
        self.assertIsNotNone(found)
        name, *argv = found.group(1).split()
        self.assertEqual(tuple(argv), operator_audit.ALLOWED_EXACT_ARGV[name])
        for env in (
            {**PROD, "RAILWAY_SERVICE_NAME": "backend-django"},
            {**PROD, "RAILWAY_SERVICE_NAME": "api-key-expiry-notice"},
        ):
            with self.subTest(service=env["RAILWAY_SERVICE_NAME"]):
                with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
                    _run(name, *argv, env=env)
                self.assertFalse(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
        self.assertFalse(OpsAlert.objects.exists())

    def test_api_key_expiry_dry_run_is_quiet_but_sending_and_backfill_alert(self):
        """The bare command only counts; `--apply` sends mail and the backfill writes expiry dates."""
        web = {**PROD, "RAILWAY_SERVICE_NAME": "backend-django"}
        with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
            _run("notify_expiring_api_keys", env=web)
        self.assertFalse(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
        by_hand = (
            ("notify_expiring_api_keys", "--apply"),
            ("notify_expiring_api_keys", "--apply", "--heartbeat", "other"),
            ("backfill_api_key_expiry", "--days", "90"),
            ("backfill_api_key_expiry", "--days", "90", "--apply"),
        )
        for args in by_hand:
            with self.subTest(args=args):
                seen = len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
                with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
                    _run(*args, env=web)
                self.assertEqual(len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED)), seen + 1)

    def test_file_purge_run_by_hand_still_alerts(self):
        web = {**PROD, "RAILWAY_SERVICE_NAME": "backend-django"}
        by_hand = (
            [],
            ["--as-child"],
            ["--heartbeat", "file-purge"],
            ["--as-child", "--heartbeat", "x"],
        )
        for args in by_hand:
            with self.subTest(args=args):
                seen = len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
                with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
                    _run("run_file_purge", *args, env=web)
                self.assertEqual(len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED)), seen + 1)

    def test_team_index_run_the_service_starts_does_not_alert_but_is_recorded(self):
        from origin.search_engine import team_reindex
        from origin.search_engine.ingestion import TEAM_SCOPED_ENTITY_TYPES

        web = {**PROD, "RAILWAY_SERVICE_NAME": "backend-django"}
        for types in ((), ("note",), TEAM_SCOPED_ENTITY_TYPES):
            with self.subTest(types=types):
                # After python and manage.py: what `run_from_argv` sees.
                name, *argv = team_reindex._spawn_argv(TEAM, types)[2:]
                with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
                    _run(name, *argv, env=web)
                self.assertFalse(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
        self.assertEqual(len(_rows(SecurityAction.OPS_COMMAND)), 6)
        self.assertFalse(OpsAlert.objects.exists())

    def test_reindex_typed_by_hand_or_with_anything_else_still_alerts(self):
        web = {**PROD, "RAILWAY_SERVICE_NAME": "backend-django"}
        child = ["--as-child", "--team-id", TEAM, "--skip-checks"]
        by_hand = (
            [],
            ["--team-id", TEAM],
            ["--as-child"],
            ["--as-child", "--team-id", TEAM],
            ["--as-child", "--team-id"],
            ["--as-child", "--team-id", "not-a-uuid"],
            ["--as-child", "--team-id", TEAM.replace("-", "")],
            ["--as-child", f"--team-id={TEAM}"],
            ["--team-id", TEAM, "--as-child"],
            [*child, "--dry-run"],
            [*child, "--repair"],
            [*child, "--apply"],
            [*child, "--team-id", TEAM],
            [*child, "--entity-types"],
            [*child, "--entity-types", "conversation"],
            [*child, "--entity-types", "note", "--repair"],
        )
        for args in by_hand:
            with self.subTest(args=args):
                seen = len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
                with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
                    # argparse refuses some of these; the audit has already run by then.
                    with contextlib.suppress(SystemExit):
                        _run("opensearch_reindex", *args, env=web)
                self.assertEqual(len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED)), seen + 1)

    def test_run_now_child_the_service_starts_does_not_alert_but_is_recorded(self):
        from django.utils import timezone

        from origin.services import schedule_runner

        web = {**PROD, "RAILWAY_SERVICE_NAME": "backend-django"}
        claims = (timezone.now(), timezone.now().replace(microsecond=0))
        for claim in claims:
            with self.subTest(claim=claim):
                # After python and manage.py: what `run_from_argv` sees.
                name, *argv = schedule_runner._spawn_argv(SCHEDULE, claim.isoformat())[2:]
                with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
                    _run(name, *argv, env=web)
                self.assertFalse(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
        self.assertEqual(len(_rows(SecurityAction.OPS_COMMAND)), 4)
        self.assertFalse(OpsAlert.objects.exists())

    def test_run_now_typed_by_hand_or_with_anything_else_still_alerts(self):
        web = {**PROD, "RAILWAY_SERVICE_NAME": "backend-django"}
        claim = "2026-01-02T03:04:05.000006+00:00"
        pair = ["--schedule", SCHEDULE, "--claim", claim]
        child = ["--as-child", *pair]
        by_hand = (
            [],
            pair,
            ["--as-child"],
            child[:-1],
            [*pair, "--as-child"],
            ["--as-child", "--claim", claim, "--schedule", SCHEDULE],
            ["--as-child", f"--schedule={SCHEDULE}", "--claim", claim],
            ["--as-child", "--schedule", "not-a-uuid", "--claim", claim],
            ["--as-child", "--schedule", SCHEDULE.replace("-", ""), "--claim", claim],
            ["--as-child", "--schedule", SCHEDULE.upper(), "--claim", claim],
            ["--as-child", "--schedule", SCHEDULE, "--claim", "now"],
            ["--as-child", "--schedule", SCHEDULE, "--claim", "2026-01-02"],
            [*child, "--traceback"],
            [*child, "--claim", claim],
        )
        for args in by_hand:
            with self.subTest(args=args):
                seen = len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED))
                with mock.patch.object(_Cmd, "add_arguments", _accept_real_flags):
                    # argparse refuses some of these; the audit has already run by then.
                    with contextlib.suppress(SystemExit):
                        _run("schedule_run_now", *args, env=web)
                self.assertEqual(len(_rows(SecurityAction.ALERT_OPS_COMMAND_UNLISTED)), seen + 1)

    def test_every_allowed_name_is_a_real_command(self):
        """A typo or a renamed command would silently start alerting again."""
        listed = (
            operator_audit.ALLOWED_INTERACTIVE
            | operator_audit.ALLOWED_WITHOUT_ARGS
            | set(operator_audit.ALLOWED_EXACT_ARGV)
        )
        # `help` and `version` are handled by `ManagementUtility`, not by a command module.
        self.assertEqual(listed - set(get_commands()) - {"help", "version"}, set())

    def test_failed_command_is_recorded_failed_and_still_raises(self):
        def boom():
            raise CommandError("nope")

        with self.assertRaises(SystemExit):
            _run("migrate", body=boom)
        phases = [r.metadata["phase"] for r in _rows(SecurityAction.OPS_COMMAND)]
        self.assertEqual(phases, ["started", "failed"])

    def test_cron_writes_no_row_only_a_log_line(self):
        with self.assertLogs("origin.services.operator_audit", "INFO") as logs:
            _run("some_tick", "--heartbeat", "some-tick")
        self.assertEqual(_rows(), [])
        self.assertFalse(OpsAlert.objects.exists())
        self.assertIn("cron=some-tick", logs.output[0])

    def test_shell_is_opened_and_closed_without_its_content(self):
        _run("shell", "-c", "User.objects.all().delete()")
        rows = _rows()
        actions = [r.action for r in rows]
        self.assertIn(SecurityAction.OPS_SHELL_OPENED, actions)
        self.assertEqual(actions[-1], SecurityAction.OPS_SHELL_CLOSED)
        self.assertIn(SecurityAction.ALERT_OPS_COMMAND_UNLISTED, actions)
        opened = rows[0]
        self.assertFalse(opened.metadata["content_captured"])
        self.assertEqual(opened.metadata["args"], [])
        self.assertNotIn("delete", str([r.metadata for r in rows]))

    def test_audit_failure_never_stops_the_command(self):
        ran = []
        with mock.patch.object(
            operator_audit, "record_security_event", side_effect=RuntimeError("db")
        ):
            _run("migrate", body=lambda: ran.append(1))
        self.assertEqual(ran, [1])

    def test_a_raising_command_runs_once_with_the_audit_off_or_on(self):
        """MIP-2501: outside production the command's own error used to run it again."""
        for env in ({"RAILWAY_ENVIRONMENT": ""}, {"RAILWAY_ENVIRONMENT": "staging"}, PROD):
            for heartbeat in ((), ("--heartbeat", "some-tick")):
                with self.subTest(env=env, heartbeat=heartbeat):
                    ran = []

                    def boom():
                        ran.append(1)
                        raise RuntimeError("partway")

                    cmd = _Cmd(stdout=io.StringIO(), stderr=io.StringIO())
                    # `run_audited` directly: `run_from_argv` prints a traceback and, for a
                    # CommandError, exits; the exception must reach the caller unchanged.
                    with mock.patch.dict("os.environ", env):
                        with self.assertRaisesMessage(RuntimeError, "partway"):
                            operator_audit.run_audited(
                                cmd, ["manage.py", "migrate", *heartbeat], boom
                            )
                    self.assertEqual(ran, [1])

    def test_a_failing_audit_setup_still_runs_the_command_once(self):
        ran = []
        with mock.patch.object(operator_audit, "redact_args", side_effect=RuntimeError("redact")):
            _run("migrate", body=lambda: ran.append(1))
        self.assertEqual(ran, [1])

    def test_command_started_without_run_from_argv_is_not_counted(self):
        """`call_command` (a command inside a command) is not an operator action."""
        from django.core.management import call_command

        with mock.patch.dict("os.environ", PROD):
            call_command("check")
        self.assertEqual(_rows(), [])

    def test_heartbeat_typed_on_the_web_service_is_still_audited(self):
        """No cron runs on the web service, so `--heartbeat` there is a person."""
        _run(
            "repair_everything",
            "--heartbeat",
            "some-tick",
            env={**PROD, "RAILWAY_SERVICE_NAME": "backend-django"},
        )
        self.assertIn(SecurityAction.ALERT_OPS_COMMAND_UNLISTED, [r.action for r in _rows()])
        self.assertEqual(len(_rows(SecurityAction.OPS_COMMAND)), 2)


class InlineScriptTests(TestCase):
    """`python -c` / stdin / `python x.py` that loads Django (MIP-2260)."""

    def test_which_interpreter_runs_are_inline_scripts(self):
        py = "/usr/local/bin/python"
        found = {
            ("-c", "print(1)"): ("python -c", []),
            ("-c", "print(1)", "a"): ("python -c", ["a"]),
            ("-Ic", "print(1)"): ("python -c", []),
            ("-cprint(1)",): ("python -c", []),
            ("-u", "-W", "ignore", "-c", "print(1)"): ("python -c", []),
            ("-Xutf8", "-c", "print(1)"): ("python -c", []),
            (): ("python -", []),
            ("-u",): ("python -", []),
            ("-", "a"): ("python -", ["a"]),
            ("/tmp/count.py", "--x"): ("python count.py", ["--x"]),
        }
        for argv, expected in found.items():
            with self.subTest(argv=argv):
                self.assertEqual(operator_audit.inline_script([py, *argv]), expected)
        for argv in (
            ("manage.py", "shell", "-c", "1"),
            ("/app/manage.py", "schedule_tick"),
            ("-m", "gunicorn", "apis.wsgi"),
            ("-um", "django", "check"),
            ("/usr/local/bin/gunicorn", "apis.wsgi"),
            ("/usr/local/bin/django-admin", "check"),
            ("-c", "from multiprocessing.spawn import spawn_main; spawn_main()"),
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(operator_audit.inline_script([py, *argv]))

    def test_rows_and_alert_without_the_code(self):
        code = "print(User.objects.get(email='victim@example.com'))"
        at_exit = []
        with (
            mock.patch.dict("os.environ", PROD),
            mock.patch.object(operator_audit.atexit, "register", at_exit.append),
        ):
            operator_audit.record_inline_script(["python", "-c", code, "victim@example.com"])
            at_exit[0]()
        rows = _rows()
        self.assertEqual(
            [r.action for r in rows],
            [
                SecurityAction.OPS_COMMAND,
                SecurityAction.ALERT_OPS_COMMAND_UNLISTED,
                SecurityAction.OPS_COMMAND,
            ],
        )
        self.assertEqual(
            [rows[0].metadata["phase"], rows[2].metadata["phase"]], ["started", "exited"]
        )
        self.assertEqual(rows[0].target_id, "python -c")
        self.assertEqual(rows[0].source, SecuritySource.OPERATOR)
        self.assertFalse(rows[0].metadata["content_captured"])
        stored = str([(r.metadata, r.target_label) for r in rows])
        self.assertNotIn("victim", stored)
        self.assertNotIn("objects", stored)
        self.assertIn("python -c", OpsAlert.objects.get().summary)

    def test_nothing_outside_production_or_for_the_web_server(self):
        with mock.patch.object(operator_audit.atexit, "register") as register:
            with mock.patch.dict("os.environ", {"RAILWAY_ENVIRONMENT": "staging"}):
                operator_audit.record_inline_script(["python", "-c", "1"])
            with mock.patch.dict("os.environ", PROD):
                operator_audit.record_inline_script(["python", "/usr/local/bin/gunicorn"])
        self.assertEqual(_rows(), [])
        register.assert_not_called()

    def test_a_failing_write_never_raises(self):
        with (
            mock.patch.dict("os.environ", PROD),
            mock.patch.object(operator_audit.atexit, "register"),
            mock.patch.object(operator_audit, "record_security_event", side_effect=RuntimeError),
        ):
            operator_audit.record_inline_script(["python", "-c", "1"])

    def test_django_setup_in_a_real_interpreter_is_what_records(self):
        """The hook itself: `OriginConfig.ready` under a real `python -c`.

        The child's database is pointed at a closed port, so the write fails and says so:
        that line is the proof the hook ran, and nothing is written anywhere."""
        code = (
            "import os, django\n"
            "from django.conf import settings\n"
            "settings.DATABASES['default'].update(HOST='127.0.0.1', PORT='1')\n"
            # Set here, after the settings: production settings would refuse to load in CI.
            "os.environ['RAILWAY_ENVIRONMENT'] = 'production'\n"
            "django.setup()\n"
            "print('script ran')\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", code],
            cwd=settings.BASE_DIR,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "apis.settings_test"},
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, output[-2000:])
        self.assertIn("script ran", done.stdout)
        self.assertIn("security.event write failed action=ops.command", output)
        self.assertIn("security.event write failed action=alert.ops_command_unlisted", output)
        self.assertNotIn("RuntimeWarning", done.stderr)
