"""Alerts that reach a person (MIP-772).

What's pinned, roughly in order of how silently each would break:

1. **Every cron reports.** Each cron (a `.railway/railway.ts` service) passes
   `--heartbeat` with its own service name, and each name has a schedule to be missed
   against. A cron left out is a cron whose death nobody hears about.
2. **The heartbeat tells success from failure,** including a run the
   tripwire fails after `handle()` returned normally.
3. **One incident, one message.** Recurrences update the open row; the
   tick mails everything waiting in one email, once.
4. **Each source opens an alert:** `alert.*` security events (through the
   real endpoints), 5xx bursts, missed crons, expiring certificates.
5. **The outside probe's endpoint** answers 404 without its token and
   503 when the tick has stopped.
"""

from __future__ import annotations

import json
import logging
import os
import re
import ssl
import time
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command, get_commands, load_command_class
from django.core.management.base import CommandError
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from origin.management.cron_command import CronCommand, HeartbeatCommand
from origin.models.common.ops_models import CronHeartbeat, OpsAlert, OpsAlertKind
from origin.models.common.security_event_models import SecurityAction
from origin.services import ops_alerts, retention, throttles
from origin.tests.railway_ts import env_values
from origin.tests.security_clock import MidMinute
from origin.tests.test_cron_command import _EXEC_OPTS
from origin.tests.test_security_events import SecurityEventCase

REPO = Path(settings.BASE_DIR)
# `service("name", { ... startCommand: "..." ...` in `.railway/railway.ts`.
_TS_SERVICE = re.compile(r'service\("([a-z0-9-]+)",.*?startCommand: "([^"]*)"', re.S)
_HEARTBEAT = re.compile(r"--heartbeat ([a-z0-9-]+)")

TOKEN = "probe-token-for-tests"
ALERTING_URL = "/api/v2/health/alerting/"


def _tomls():
    """Any railway-*.toml left in the repo. There must be none (MIP-2714): every
    service is configured in `.railway/railway.ts` or in its Railway settings."""
    return sorted(REPO.glob("railway*.toml"))


# Crons that beat from outside Django (MIP-1823, MIP-1858). genos-collab's sweep
# runs on Node in the collab image, which has no write access to this database,
# so it cannot write a CronHeartbeat row itself. It reports each run to
# `api/v2/health/cron/<name>/` instead (`ops_alerts.EXTERNAL_CRONS`), and its
# start command carries no `--heartbeat`. Keep this set to exactly those
# services. Pinned by test_the_collab_orphan_sweep_beats_from_outside_django.
NO_HEARTBEAT_CRONS = ops_alerts.EXTERNAL_CRONS | ops_alerts.SERVER_BEAT_CRONS


def _ts_crons() -> dict[str, str]:
    """The cron services in `.railway/railway.ts` (MIP-857), service name to
    start command, except `NO_HEARTBEAT_CRONS` (those beat from outside Django).
    This file is where every cron is defined; there are no railway-*.toml files."""
    text = (REPO / ".railway" / "railway.ts").read_text()
    return {
        name: start for name, start in _TS_SERVICE.findall(text) if name not in NO_HEARTBEAT_CRONS
    }


def _ts_blocks() -> dict[str, str]:
    """Each `service("name", { ... });` block of `.railway/railway.ts`, by
    service name, for the settings `_ts_crons` does not return (its schedule)."""
    text = (REPO / ".railway" / "railway.ts").read_text()
    blocks = re.finditer(r'  const \w+ = service\("([a-z0-9-]+)",.*?\n  \}\);', text, re.S)
    return {m.group(1): m.group(0) for m in blocks}


def _crons() -> list[tuple[str, str]]:
    """(label, start command) of every cron: the railway.ts services."""
    return [(f"railway.ts:{name}", start) for name, start in _ts_crons().items()]


def _heartbeat_names(starts) -> list[str]:
    return [_HEARTBEAT.search(start).group(1) for start in starts]


class TestEveryCronReports(TestCase):
    def test_every_cron_passes_its_heartbeat(self):
        crons = _crons()
        # Not vacuous: the ts file was found and lists the crons, the ten that
        # used to have a toml among them (MIP-2714).
        self.assertGreaterEqual(len(_ts_crons()), 20)
        for name in (
            "agent-judge-sampler",
            "ai-cost-dashboard-daily",
            "ai-cost-dashboard-weekly",
            "ai-cost-dashboard-monthly",
            "demo-user-cleanup",
            "email-notify",
            "opensearch-maintenance",
            "opensearch-reindexer",
            "ops-alert-tick",
            "reminder-tick",
            "security-event-prune",
            "webhook-deliver",
        ):
            self.assertIn(name, _ts_crons())
        for label, start in crons:
            with self.subTest(cron=label):
                self.assertTrue(start, "no startCommand")
                names = _HEARTBEAT.findall(start)
                self.assertEqual(len(names), 1, "expected exactly one --heartbeat")

    def test_a_railway_ts_service_beats_under_its_own_name(self):
        for name, start in _ts_crons().items():
            with self.subTest(service=name):
                self.assertEqual(_HEARTBEAT.findall(start), [name])

    def test_heartbeat_names_are_unique(self):
        names = _heartbeat_names(_ts_crons().values())
        self.assertEqual(len(names), len(set(names)), names)

    def test_no_cron_has_a_railway_toml(self):
        # MIP-2714: Railway stops reading config files on 2027-01-01 and a
        # root railway.toml would be picked up by a cron service. Everything
        # lives in `.railway/railway.ts`, so a new toml means a cron is being
        # defined where Railway will not read it.
        self.assertEqual(_tomls(), [])
        self.assertIn("reconcile-pr-deliveries", _ts_crons())

    def test_the_stale_run_reaper_is_an_hourly_cron_that_beats_and_is_watched(self):
        # MIP-964: `reap_stale_agent_runs` was never scheduled (its docstring
        # pointed at a destroyed GCP stack), so a run whose worker died stayed
        # `running` for good. It is defined in railway.ts only (a new service
        # cannot have a toml), hourly, under its own heartbeat name, and
        # watched with the same slack as the other hourly crons.
        name = "reap-stale-agent-runs"
        self.assertIn(name, _ts_blocks())
        block = _ts_blocks()[name]
        self.assertIn('cronSchedule: "0 * * * *"', block)
        self.assertIn(
            f'startCommand: "python /app/manage.py reap_stale_agent_runs --heartbeat {name}"',
            block,
        )
        self.assertIn('restartPolicyType: "NEVER"', block)
        self.assertEqual(_HEARTBEAT.findall(_ts_crons()[name]), [name])
        self.assertEqual(ops_alerts.CRON_SCHEDULES[name], timedelta(hours=3))

    def test_the_ai_app_notice_prune_is_a_daily_cron_that_applies_beats_and_is_watched(self):
        # MIP-1541: the retention command defaults to a DRY RUN, so the cron
        # must pass `--apply` or it deletes nothing and still beats green. A
        # new service cannot have a toml. 04:30 UTC sits between
        # schedule-report-prune (04:15) and opensearch-maintenance (05:00).
        name = "ai-app-notice-prune"
        self.assertIn(name, _ts_blocks())
        block = _ts_blocks()[name]
        self.assertIn('cronSchedule: "30 4 * * *"', block)
        self.assertIn(
            f'startCommand: "python /app/manage.py prune_ai_app_notices --apply --heartbeat {name}"',
            block,
        )
        self.assertIn('restartPolicyType: "NEVER"', block)
        self.assertEqual(_HEARTBEAT.findall(_ts_crons()[name]), [name])
        self.assertFalse((REPO / f"railway-{name}.toml").exists())
        self.assertEqual(ops_alerts.CRON_SCHEDULES[name], timedelta(hours=26))
        # The 8 variables a Django cron needs to boot (a service created by
        # `config apply` has none until they are set; see the PR description).
        for var in (
            "ALLOWED_HOSTS",
            "BLIND_INDEX_KEYS",
            "DATABASE_URL",
            "DJANGO_DEBUG",
            "DJANGO_SECRET_KEY",
            "FIELD_ENCRYPTION_KEYS",
            "JWT_SECRET_KEY",
            "LOG_FORMAT",
        ):
            self.assertIn(var, env_values(block, name))

    def test_the_data_retention_crons_are_scheduled_apply_beat_and_are_watched(self):
        # MIP-2251: these commands existed and were never scheduled, so every retention period
        # was "forever". Each passes `--apply` (they default to a dry run), beats under its own
        # name, is watched, and has no toml (a new service cannot use one).
        expected = {
            "retention-purge": ("0 4 * * *", "retention_purge --apply"),
            "housekeeping-prune": ("10 3 * * *", "prune_housekeeping --apply"),
            "tombstone-prune": ("20 3 * * *", "prune_old_tombstones --apply"),
            "member-memory-sweep": ("25 3 * * *", "prune_member_memory --apply"),
        }
        for name, (schedule, command) in expected.items():
            with self.subTest(service=name):
                block = _ts_blocks()[name]
                self.assertIn(f'cronSchedule: "{schedule}"', block)
                self.assertIn(
                    f'startCommand: "python /app/manage.py {command} --heartbeat {name}"', block
                )
                self.assertIn('restartPolicyType: "NEVER"', block)
                self.assertFalse((REPO / f"railway-{name}.toml").exists())
                self.assertEqual(ops_alerts.CRON_SCHEDULES[name], timedelta(hours=26))
                self.assertIn("DATABASE_URL", env_values(block, name))
        block = _ts_blocks()["retention-purge"]
        for var in (
            "RETENTION_AGENT_RUNS_DAYS",
            "RETENTION_EMAIL_NOTIFICATION_EVENTS_DAYS",
            "RETENTION_SECURITY_EVENTS_HIGH_VOLUME_DAYS",
            "RETENTION_HUDDLES_DAYS",
        ):
            self.assertEqual(env_values(block, "retention-purge")[var], "preserve()")

    def test_every_approved_retention_period_has_its_variable_declared(self):
        # MIP-3705: an approved period is applied only when its variable is set on the cron,
        # and a config apply keeps only the variables that are declared.
        declared = env_values((REPO / ".railway" / "railway.ts").read_text(), "retention-purge")
        approved = [p for p in retention.POLICIES if p.approved_days is not None]
        self.assertTrue(approved)
        for policy in approved:
            with self.subTest(policy=policy.name):
                self.assertEqual(declared.get(policy.env_var), "preserve()")

    def test_commands_that_delete_uploaded_files_are_not_crons(self):
        # The media volume is mounted on backend-django only: a cron container would delete
        # the rows and leave the files. The `file-purge` cron only asks backend-django (MIP-2281).
        text = (REPO / ".railway" / "railway.ts").read_text()
        for command in (
            "purge_deleted_tasks",
            "purge_orphaned_task_files",
            "purge_detached_note_attachments",
        ):
            self.assertNotIn(command, text)

    def test_the_collab_orphan_sweep_beats_from_outside_django(self):
        # MIP-1823 / MIP-1858: genos-collab's sweep is not a Django command, so it
        # cannot pass `--heartbeat`. It reports through the external-cron endpoint
        # instead, and has a schedule to be missed against, like every other cron.
        # The exemption is pinned to that one service, and its block is pinned too:
        # daily, dry run until COLLAB_SWEEP_DELETE is set by hand, no `--heartbeat`,
        # and nothing secret written in the file.
        # `file-purge` (MIP-2281) is the other: backend-django records its heartbeat.
        self.assertEqual(NO_HEARTBEAT_CRONS, {"collab-orphan-sweep", "file-purge"})
        text = (REPO / ".railway" / "railway.ts").read_text()
        every = {name for name, _start in _TS_SERVICE.findall(text)}
        self.assertEqual(every - set(_ts_crons()), {"collab-orphan-sweep", "file-purge"})
        block = _ts_blocks()["collab-orphan-sweep"]
        self.assertIn('cronSchedule: "20 4 * * *"', block)
        self.assertIn('startCommand: "node cron-sweep-orphans.js"', block)
        self.assertIn('restartPolicyType: "NEVER"', block)
        self.assertNotIn("--heartbeat", block)
        self.assertNotIn('COLLAB_SWEEP_DELETE: "', block)
        # MIP-1891: the variables it beats with are set live; omit means delete in Railway IaC.
        for var in ("EXTERNAL_CRON_HEARTBEAT_TOKEN", "DJANGO_BASE_URL"):
            self.assertRegex(
                env_values(block, "collab-orphan-sweep")[var],
                r'^(preserve\(\)|"\$\{\{[^{}"]+\}\}")$',
            )
        self.assertNotIn("collab-orphan-sweep", _ts_crons())
        self.assertNotIn("collab-orphan-sweep", _heartbeat_names(s for _l, s in _crons()))
        self.assertEqual(ops_alerts.CRON_SCHEDULES["collab-orphan-sweep"], timedelta(hours=26))

    def test_every_railway_ts_service_is_in_the_project(self):
        # A `service(...)` that `project(...)` does not list is never planned:
        # `railway config plan` would show nothing to add and the cron would
        # silently never exist.
        text = (REPO / ".railway" / "railway.ts").read_text()
        declared = set(re.findall(r"  const (\w+) = service\(", text))
        listed = set(re.findall(r"\w+", re.search(r"resources: \[([^\]]*)\]", text).group(1)))
        self.assertIn("reapStaleAgentRuns", declared)
        self.assertEqual(declared, listed)

    def test_every_watched_cron_has_a_schedule_and_every_schedule_a_cron(self):
        # The tick is the one cron nothing inside can watch: the outside
        # probe does, through AlertingHealthView.
        names = set(_heartbeat_names(start for _label, start in _crons()))
        self.assertIn(ops_alerts.TICK_NAME, names)
        # The probe beats through AlertingHealthView, not a cron.
        self.assertEqual(
            names - {ops_alerts.TICK_NAME},
            set(ops_alerts.CRON_SCHEDULES) - {ops_alerts.PROBE_NAME} - NO_HEARTBEAT_CRONS,
        )

    def test_every_cron_command_takes_the_flag(self):
        # A plain BaseCommand would refuse `--heartbeat` and fail every run.
        # Followed through the entrypoint, which must pass "$@" on.
        manage = re.compile(r"manage\.py (\w+)(?: \\\n\s*)? \"\$@\"")
        for label, start in _crons():
            with self.subTest(cron=label):
                direct = re.match(r"python /app/manage\.py (\w+) ", start)
                if direct:
                    command = direct.group(1)
                else:
                    script = re.match(r"sh /app/(\S+\.sh) ", start).group(1)
                    found = manage.findall((REPO / script).read_text())
                    self.assertEqual(len(found), 1, f'{script} must exec one command with "$@"')
                    command = found[0]
                app = get_commands()[command]
                cmd = load_command_class(app, command)
                self.assertIsInstance(cmd, HeartbeatCommand, command)


# ── heartbeats ──────────────────────────────────────────────────────────


class _Clean(CronCommand):
    requires_system_checks = []

    def handle(self, *args, **options):
        pass


class _LogsError(CronCommand):
    requires_system_checks = []

    def handle(self, *args, **options):
        logging.getLogger("origin.tests.ops").error("pass failed for %s", "x@example.com")


class _Crashes(CronCommand):
    requires_system_checks = []

    def handle(self, *args, **options):
        raise ValueError("leaks x@example.com")


class _PlainCrashes(HeartbeatCommand):
    requires_system_checks = []

    def handle(self, *args, **options):
        logging.getLogger("origin.tests.ops").error("tolerated")
        raise CommandError("render failed")


class _NoReconnect:
    """`_beat` closes stale connections first, as a cron should after a long
    pass. Inside a TestCase that would close the test's own transaction."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch("origin.services.ops_alerts.close_old_connections")
        patcher.start()
        self.addCleanup(patcher.stop)


class TestHeartbeat(_NoReconnect, TestCase):
    def beat(self, name="demo-user-cleanup"):
        return CronHeartbeat.objects.get(name=name)

    def test_no_flag_records_nothing(self):
        _Clean().execute(**_EXEC_OPTS)
        self.assertFalse(CronHeartbeat.objects.exists())

    def test_a_clean_run_records_success(self):
        _Clean().execute(**_EXEC_OPTS, heartbeat="demo-user-cleanup")
        beat = self.beat()
        self.assertIsNotNone(beat.last_started_at)
        self.assertIsNotNone(beat.last_succeeded_at)
        self.assertIsNone(beat.last_failed_at)
        self.assertFalse(OpsAlert.objects.exists())

    def test_the_flag_goes_through_the_parser(self):
        # The wiring the cron start commands rely on: `--heartbeat` on a command
        # that never declared it.
        call_command(_Clean(), "--heartbeat", "demo-user-cleanup")
        self.assertIsNotNone(self.beat().last_succeeded_at)

    def test_a_tripwire_failure_is_a_failure(self):
        # handle() returned normally; the run failed afterwards, in the
        # tripwire. Recorded as a success, this cron would never alert.
        with self.assertRaises(CommandError):
            _LogsError().execute(**_EXEC_OPTS, heartbeat="demo-user-cleanup")
        beat = self.beat()
        self.assertIsNone(beat.last_succeeded_at)
        self.assertIsNotNone(beat.last_failed_at)
        self.assertNotIn("example.com", beat.last_error)
        alert = OpsAlert.objects.get(key="cron:demo-user-cleanup")
        self.assertEqual(alert.kind, OpsAlertKind.CRON_FAILED)
        self.assertEqual(alert.detail["service"], "demo-user-cleanup")

    def test_a_crash_keeps_the_type_not_the_text(self):
        with self.assertRaises(ValueError):
            _Crashes().execute(**_EXEC_OPTS, heartbeat="demo-user-cleanup")
        self.assertEqual(self.beat().last_error, "ValueError")

    def test_a_heartbeat_command_has_no_tripwire(self):
        # ai_cost_dashboard and the judge sampler: an ERROR line alone doesn't
        # fail them, but a raise does, and is recorded.
        with self.assertRaises(CommandError):
            _PlainCrashes().execute(**_EXEC_OPTS, heartbeat="agent-judge-sampler")
        self.assertEqual(self.beat("agent-judge-sampler").last_error, "CommandError: render failed")

    def test_success_resolves_the_failure(self):
        with self.assertRaises(CommandError):
            _LogsError().execute(**_EXEC_OPTS, heartbeat="demo-user-cleanup")
        _Clean().execute(**_EXEC_OPTS, heartbeat="demo-user-cleanup")
        alert = OpsAlert.objects.get(key="cron:demo-user-cleanup")
        self.assertIsNotNone(alert.resolved_at)

    def test_a_failing_cron_is_one_incident(self):
        for _ in range(3):
            with self.assertRaises(CommandError):
                _LogsError().execute(**_EXEC_OPTS, heartbeat="demo-user-cleanup")
        alert = OpsAlert.objects.get(key="cron:demo-user-cleanup")
        self.assertEqual(alert.occurrences, 3)

    def test_a_missing_table_does_not_fail_the_run(self):
        # A cron deployed before backend-django migrated 0205.
        with mock.patch.object(CronHeartbeat.objects, "filter", side_effect=RuntimeError("no")):
            with self.assertLogs("origin.services.ops_alerts", "WARNING") as logs:
                _Clean().execute(**_EXEC_OPTS, heartbeat="demo-user-cleanup")
        self.assertFalse([r for r in logs.records if r.levelno >= logging.ERROR])


# ── incidents ───────────────────────────────────────────────────────────


class TestIncidents(TestCase):
    def test_a_recurrence_updates_the_open_row(self):
        first = ops_alerts.raise_alert(OpsAlertKind.CRON_MISSED, "cron:x", "one")
        second = ops_alerts.raise_alert(OpsAlertKind.CRON_MISSED, "cron:x", "two")
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(second.occurrences, 2)
        self.assertEqual(second.summary, "two")

    def test_a_flapping_cron_reopens_the_sent_row(self):
        alert = ops_alerts.raise_alert(OpsAlertKind.CRON_FAILED, "cron:x", "failed")
        OpsAlert.objects.filter(pk=alert.pk).update(notified_at=timezone.now())
        ops_alerts.resolve_alert("cron:x")
        again = ops_alerts.raise_alert(OpsAlertKind.CRON_FAILED, "cron:x", "failed")
        self.assertEqual(again.pk, alert.pk)
        self.assertIsNone(again.resolved_at)
        self.assertIsNotNone(again.notified_at, "a reopened incident must not mail again")

    def test_a_cron_failing_again_much_later_is_a_new_incident(self):
        alert = ops_alerts.raise_alert(OpsAlertKind.CRON_FAILED, "cron:x", "failed")
        ops_alerts.resolve_alert("cron:x", now=timezone.now() - timedelta(hours=7))
        again = ops_alerts.raise_alert(OpsAlertKind.CRON_FAILED, "cron:x", "failed")
        self.assertNotEqual(again.pk, alert.pk)
        self.assertIsNone(again.notified_at)

    def test_a_new_security_alert_after_a_quiet_one_is_news(self):
        alert = ops_alerts.raise_alert(OpsAlertKind.SECURITY, "security:a", "export")
        ops_alerts.resolve_alert("security:a")
        again = ops_alerts.raise_alert(OpsAlertKind.SECURITY, "security:a", "export")
        self.assertNotEqual(again.pk, alert.pk)

    def test_quiet_alerts_resolve_only_once_sent(self):
        long_ago = timezone.now() - timedelta(hours=2)
        unsent = ops_alerts.raise_alert(OpsAlertKind.SECURITY, "security:a", "a", now=long_ago)
        sent = ops_alerts.raise_alert(
            OpsAlertKind.SERVER_ERRORS, "server_errors", "b", now=long_ago
        )
        state = ops_alerts.raise_alert(OpsAlertKind.CRON_FAILED, "cron:x", "c", now=long_ago)
        OpsAlert.objects.filter(pk__in=[sent.pk, state.pk]).update(notified_at=long_ago)
        self.assertEqual(ops_alerts.resolve_quiet(), 1)
        unsent.refresh_from_db()
        sent.refresh_from_db()
        state.refresh_from_db()
        self.assertIsNone(unsent.resolved_at)
        self.assertIsNotNone(sent.resolved_at)
        self.assertIsNone(state.resolved_at, "a cron alert resolves on success, not on silence")

    def test_a_failed_write_never_raises(self):
        with mock.patch.object(OpsAlert.objects, "select_for_update", side_effect=RuntimeError):
            with self.assertLogs("origin.services.ops_alerts", "WARNING"):
                self.assertIsNone(ops_alerts.raise_alert(OpsAlertKind.SECURITY, "k", "s"))


# ── missed crons ────────────────────────────────────────────────────────


class TestMissedCrons(_NoReconnect, TestCase):
    def test_a_cron_past_its_schedule_alerts(self):
        now = timezone.now()
        CronHeartbeat.objects.create(
            name="email-notify",
            first_seen_at=now - timedelta(days=3),
            last_succeeded_at=now - timedelta(minutes=21),
        )
        CronHeartbeat.objects.create(
            name="agent-judge-sampler",
            first_seen_at=now - timedelta(days=3),
            last_succeeded_at=now - timedelta(minutes=70),
        )
        self.assertEqual(ops_alerts.check_crons(now=now), ["email-notify"])
        alert = OpsAlert.objects.get(key="cron:email-notify")
        self.assertEqual(alert.kind, OpsAlertKind.CRON_MISSED)
        self.assertIn("21 min", alert.summary)

    def test_a_cron_that_never_succeeded_counts_from_its_first_start(self):
        now = timezone.now()
        CronHeartbeat.objects.create(name="reminder-tick", first_seen_at=now - timedelta(hours=1))
        ops_alerts.check_crons(now=now)
        self.assertIn("never succeeded", OpsAlert.objects.get(key="cron:reminder-tick").summary)

    def test_a_cron_that_never_started_is_missed_once_the_tick_has_run_a_schedule_long(self):
        # MIP-2251: a service that was never created has no row, and used to page nobody.
        now = timezone.now()
        CronHeartbeat.objects.create(
            name=ops_alerts.TICK_NAME, first_seen_at=now - timedelta(days=3)
        )
        overdue = ops_alerts.check_crons(now=now)
        self.assertIn("email-notify", overdue)
        alert = OpsAlert.objects.get(key="cron:email-notify")
        self.assertEqual(alert.kind, OpsAlertKind.CRON_MISSED)
        self.assertIn("never reported", alert.summary)

    def test_a_cron_that_has_reported_is_not_reported_as_never_started(self):
        now = timezone.now()
        CronHeartbeat.objects.create(
            name=ops_alerts.TICK_NAME, first_seen_at=now - timedelta(days=3)
        )
        CronHeartbeat.objects.create(
            name="email-notify",
            first_seen_at=now - timedelta(days=3),
            last_succeeded_at=now - timedelta(minutes=1),
        )
        self.assertNotIn("email-notify", ops_alerts.check_crons(now=now))

    def test_nothing_is_never_started_before_the_tick_itself_has_run_a_schedule_long(self):
        now = timezone.now()
        CronHeartbeat.objects.create(
            name=ops_alerts.TICK_NAME, first_seen_at=now - timedelta(minutes=10)
        )
        self.assertEqual(ops_alerts.check_crons(now=now), [])

    def test_without_a_tick_row_nothing_is_never_started(self):
        self.assertEqual(ops_alerts.check_crons(), [])

    def test_a_cron_added_to_the_code_before_its_service_is_waited_for_until_its_date(self):
        expected = ops_alerts.CRON_FIRST_EXPECTED["retention-purge"]
        # The tick ran before the date, whatever day the test runs.
        tick_since = expected - timedelta(days=30)
        CronHeartbeat.objects.create(name=ops_alerts.TICK_NAME, first_seen_at=tick_since)
        before = ops_alerts.check_crons(now=expected + timedelta(hours=1))
        self.assertNotIn("retention-purge", before)
        after = ops_alerts.check_crons(now=expected + timedelta(hours=27))
        self.assertIn("retention-purge", after)

    def test_an_unknown_name_is_not_checked(self):
        # A hand run with a made-up --heartbeat must not page forever.
        CronHeartbeat.objects.create(
            name="by-hand", first_seen_at=timezone.now() - timedelta(days=30)
        )
        self.assertEqual(ops_alerts.check_crons(), [])

    def test_missed_then_failed_is_one_incident(self):
        now = timezone.now()
        CronHeartbeat.objects.create(name="email-notify", first_seen_at=now - timedelta(hours=2))
        ops_alerts.check_crons(now=now)
        ops_alerts.cron_failed("email-notify", "ValueError")
        alert = OpsAlert.objects.get(key="cron:email-notify")
        self.assertEqual(alert.kind, OpsAlertKind.CRON_FAILED, "the email must say it failed")


# ── 5xx bursts ──────────────────────────────────────────────────────────


@override_settings(OPS_5XX_BURST=3)
class TestServerErrorBurst(MidMinute, TestCase):
    # The burst counts in fixed one-minute windows, read through `ops_alerts.time` (MIP-999).
    clock_modules = (ops_alerts,)

    def setUp(self):
        super().setUp()  # the pin; a setUp that skips it shadows the mixin's
        cache.clear()
        self.addCleanup(cache.clear)
        self.addCleanup(setattr, throttles, "_down_until", 0.0)
        self.factory = RequestFactory()

    def answer(self, status, n=1):
        middleware = ops_alerts.ServerErrorBurstMiddleware(lambda r: HttpResponse(status=status))
        for _ in range(n):
            middleware(self.factory.get("/api/v2/task/1/"))

    def test_a_burst_opens_one_alert(self):
        with self.assertLogs("origin.services.ops_alerts", "WARNING"):
            self.answer(500, n=10)
        alert = OpsAlert.objects.get(key="server_errors")
        self.assertEqual(alert.occurrences, 1)
        self.assertEqual(alert.detail["status"], 500)

    def test_under_the_threshold_nothing_opens(self):
        self.answer(500, n=2)
        self.assertFalse(OpsAlert.objects.exists())

    def test_deliberate_503s_and_client_errors_are_not_counted(self):
        self.answer(503, n=10)
        self.answer(404, n=10)
        self.assertFalse(OpsAlert.objects.exists())

    def test_an_unhandled_exception_is_counted(self):
        # Through the real stack: the middleware sits outside Django's
        # exception-to-500 conversion.
        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        self.client.raise_request_exception = False
        with mock.patch("origin.views.common.health_views.HealthView.get", boom):
            with self.assertLogs("django.request", "ERROR"):
                for _ in range(3):
                    self.assertEqual(self.client.get("/api/v2/health/").status_code, 500)
        self.assertTrue(OpsAlert.objects.filter(key="server_errors").exists())

    def test_a_dead_cache_leaves_the_request_alone(self):
        with mock.patch.object(throttles, "throttle_cache", side_effect=throttles.CacheDown):
            self.answer(500, n=10)
        self.assertFalse(OpsAlert.objects.exists())


# ── security alerts, through the real endpoints ─────────────────────────


class TestSecurityAlertsPage(SecurityEventCase):
    def test_an_export_opens_an_alert(self):
        self.authenticate(self.user)
        with self.assertLogs("origin.services.security_events", "WARNING"):
            self.download_account()
        alert = OpsAlert.objects.get(kind=OpsAlertKind.SECURITY)
        self.assertEqual(alert.key, f"security:{SecurityAction.ALERT_EXPORT}:user:{self.user.id}")
        self.assertEqual(alert.detail["action"], SecurityAction.ALERT_EXPORT)

    @override_settings(SECURITY_FORBIDDEN_BURST=3)
    def test_a_long_scan_is_one_incident(self):
        # Four minutes of a scan: the burst alert fires each minute. Only
        # the burst counter's clock moves; `time.time` itself is everyone's.
        self.authenticate(self.user2)
        start = 60.0 * int(time.time() // 60)
        with self.assertLogs("origin.services.security_events", "WARNING"):
            for minute in range(4):
                clock = mock.Mock(time=mock.Mock(return_value=start + 60.0 * minute))
                with mock.patch("origin.services.security_events.time", clock):
                    for _ in range(3):
                        self.client.put(
                            "/api/v2/team/profile/",
                            {"team_id": str(self.team.team_id), "team_name": "Mine now"},
                            format="json",
                        )
        self.assertEqual(len(self.events(SecurityAction.ALERT_FORBIDDEN_BURST)), 4)
        alert = OpsAlert.objects.get(kind=OpsAlertKind.SECURITY)
        self.assertEqual(alert.occurrences, 4)
        self.assertIn("3 in 60 s", alert.summary)
        self.assertNotIn("example.com", alert.summary)


# ── certificates ────────────────────────────────────────────────────────


def _ca_b64(not_after: datetime) -> str:
    import base64

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test ca")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(not_after - timedelta(days=1825))
        .not_valid_after(not_after)
        .sign(key, hashes.SHA256())
    )
    return base64.b64encode(cert.public_bytes(serialization.Encoding.PEM)).decode()


class TestCertificates(TestCase):
    now = datetime(2027, 1, 1, tzinfo=UTC)

    def run_check(self, ca_days=400, node=None):
        cfg = {
            **settings.SEARCH_ENGINE,
            "OPENSEARCH_USE_SSL": True,
            "OPENSEARCH_CA_CERT": _ca_b64(self.now + timedelta(days=ca_days)),
        }
        node = node or (lambda cfg: self.now + timedelta(days=400))
        with override_settings(SEARCH_ENGINE=cfg):
            with mock.patch.object(ops_alerts, "_node_not_after", side_effect=node):
                return ops_alerts.check_opensearch_certs(now=self.now)

    def test_far_from_expiry_nothing_opens(self):
        self.assertEqual(self.run_check(), [])
        self.assertFalse(OpsAlert.objects.exists())

    def test_the_ca_alerts_thirty_days_out(self):
        self.run_check(ca_days=29)
        alert = OpsAlert.objects.get(key="cert:opensearch-ca")
        self.assertEqual(alert.kind, OpsAlertKind.CERT_EXPIRY)
        self.assertIn("expires in 29 days", alert.summary)

    def test_the_node_alerts_and_an_expired_one_says_so(self):
        self.run_check(node=lambda cfg: self.now - timedelta(days=1))
        self.assertIn("expired", OpsAlert.objects.get(key="cert:opensearch-node").summary)

    def test_a_node_that_no_longer_verifies_alerts(self):
        def fails(cfg):
            raise ssl.SSLCertVerificationError("certificate has expired")

        self.run_check(node=fails)
        self.assertTrue(OpsAlert.objects.filter(key="cert:opensearch-node").exists())

    def test_an_unreachable_node_is_reported_not_alerted(self):
        def down(cfg):
            raise ConnectionRefusedError

        skipped = self.run_check(node=down)
        self.assertEqual(len(skipped), 1)
        self.assertFalse(OpsAlert.objects.exists())

    def test_a_renewal_resolves_the_alert(self):
        self.run_check(ca_days=10)
        self.run_check(ca_days=1825)
        self.assertIsNotNone(OpsAlert.objects.get(key="cert:opensearch-ca").resolved_at)

    def test_no_tls_means_no_check(self):
        with override_settings(
            SEARCH_ENGINE={**settings.SEARCH_ENGINE, "OPENSEARCH_USE_SSL": False}
        ):
            self.assertEqual(len(ops_alerts.check_opensearch_certs()), 1)


# ── the tick ────────────────────────────────────────────────────────────


@override_settings(
    OPS_ALERT_EMAIL="ken@example.com",
    OPS_RUNBOOK_URL="https://docs.example/ALERTS.md",
    SEARCH_ENGINE={**settings.SEARCH_ENGINE, "OPENSEARCH_USE_SSL": False},
)
class TestTick(_NoReconnect, TestCase):
    def tick(self, *args):
        out = StringIO()
        call_command("ops_alert_tick", *args, stdout=out)
        return out.getvalue()

    def test_nothing_waiting_sends_nothing(self):
        self.assertIn("No alerts to send", self.tick())
        self.assertEqual(mail.outbox, [])

    def test_everything_waiting_goes_in_one_email_once(self):
        ops_alerts.raise_alert(
            OpsAlertKind.CRON_FAILED, "cron:x", "Cron x failed", {"service": "x"}
        )
        ops_alerts.raise_alert(OpsAlertKind.SECURITY, "security:y", "Account data exported")
        self.tick()
        self.tick()
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["ken@example.com"])
        self.assertEqual(message.subject, "[Genos alert] Cron x failed (+1 more)")
        self.assertIn("Account data exported", message.body)
        self.assertIn("https://docs.example/ALERTS.md#cron-failed-or-missed", message.body)
        self.assertIn("https://docs.example/ALERTS.md#security-alerts", message.body)
        self.assertFalse(OpsAlert.objects.filter(notified_at__isnull=True).exists())

    def test_a_recurrence_of_a_sent_alert_is_not_resent(self):
        ops_alerts.raise_alert(OpsAlertKind.SERVER_ERRORS, "server_errors", "10+ server errors")
        self.tick()
        ops_alerts.raise_alert(OpsAlertKind.SERVER_ERRORS, "server_errors", "10+ server errors")
        self.tick()
        self.assertEqual(len(mail.outbox), 1)

    def test_only_listed_detail_reaches_the_email(self):
        ops_alerts.raise_alert(
            OpsAlertKind.SECURITY, "k", "s", {"caller": "user:1", "secret": "do-not-mail"}
        )
        self.tick()
        self.assertIn("user:1", mail.outbox[0].body)
        self.assertNotIn("do-not-mail", mail.outbox[0].body)
        self.assertNotIn("do-not-mail", mail.outbox[0].alternatives[0][0])

    def test_the_text_part_is_not_html_escaped_and_the_html_part_is(self):
        # A cron's error usually quotes something: CommandError's
        # "'gs://' names no bucket" arrived as "&#x27;gs://&#x27;".
        ops_alerts.raise_alert(
            OpsAlertKind.CRON_FAILED,
            "cron:x",
            "Cron x failed",
            {"service": "x", "error": "CommandError: 'gs://' <b>&"},
        )
        self.tick()
        message = mail.outbox[0]
        self.assertIn("Error: CommandError: 'gs://' <b>&", message.body)
        self.assertIn("&#x27;gs://&#x27; &lt;b&gt;&amp;", message.alternatives[0][0])

    def test_a_failed_send_fails_the_run_and_keeps_the_rows(self):
        ops_alerts.raise_alert(OpsAlertKind.SECURITY, "k", "s")
        with mock.patch(
            "origin.services.email.send_templated_email",
            side_effect=OSError("mail to ken@example.com refused"),
        ):
            with self.assertRaises(CommandError) as ctx:
                self.tick()
        self.assertNotIn("example.com", str(ctx.exception))
        self.assertTrue(OpsAlert.objects.filter(notified_at__isnull=True).exists())

    @override_settings(OPS_ALERT_EMAIL="")
    def test_no_recipient_fails_the_run_while_alerts_wait(self):
        ops_alerts.raise_alert(OpsAlertKind.SECURITY, "k", "s")
        with self.assertRaises(CommandError):
            self.tick()

    def test_a_dry_run_sends_and_stamps_nothing(self):
        ops_alerts.raise_alert(OpsAlertKind.SECURITY, "k", "s")
        self.assertIn("Would send", self.tick("--dry-run"))
        self.assertEqual(mail.outbox, [])
        self.assertTrue(OpsAlert.objects.filter(notified_at__isnull=True).exists())

    def test_the_tick_finds_missed_crons_and_records_its_own_heartbeat(self):
        CronHeartbeat.objects.create(
            name="email-notify", first_seen_at=timezone.now() - timedelta(hours=2)
        )
        self.tick("--heartbeat", ops_alerts.TICK_NAME)
        self.assertIn("email-notify", mail.outbox[0].subject)
        self.assertIsNotNone(CronHeartbeat.objects.get(name=ops_alerts.TICK_NAME).last_succeeded_at)


# ── a cron that beats from outside Django (MIP-1858) ─────────────────────

HEARTBEAT_TOKEN = "collab-sweep-heartbeat-token"
CRON = "collab-orphan-sweep"


@mock.patch.dict(os.environ, {"EXTERNAL_CRON_HEARTBEAT_TOKEN": HEARTBEAT_TOKEN})
class TestExternalCronHeartbeat(_NoReconnect, TestCase):
    def post(self, body, *, name=CRON, token=HEARTBEAT_TOKEN):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.post(
            f"/api/v2/health/cron/{name}/",
            json.dumps(body),
            content_type="application/json",
            **headers,
        )

    def test_without_the_token_it_is_not_there(self):
        self.assertEqual(self.post({"phase": "started"}, token=None).status_code, 404)
        self.assertEqual(self.post({"phase": "started"}, token="guess").status_code, 404)
        self.assertFalse(CronHeartbeat.objects.filter(name=CRON).exists())

    @mock.patch.dict(os.environ, {"EXTERNAL_CRON_HEARTBEAT_TOKEN": ""})
    def test_unconfigured_it_is_not_there(self):
        self.assertEqual(self.post({"phase": "started"}, token="").status_code, 404)
        self.assertFalse(CronHeartbeat.objects.filter(name=CRON).exists())

    def test_only_the_external_crons_may_report(self):
        # A token holder cannot beat for any other service, Django's own included.
        self.assertEqual(self.post({"phase": "started"}, name="email-notify").status_code, 404)
        self.assertFalse(CronHeartbeat.objects.filter(name="email-notify").exists())

    def test_a_start_and_a_success_are_recorded(self):
        self.assertEqual(self.post({"phase": "started"}).status_code, 200)
        self.assertIsNotNone(CronHeartbeat.objects.get(name=CRON).last_started_at)
        self.assertEqual(self.post({"phase": "succeeded"}).status_code, 200)
        beat = CronHeartbeat.objects.get(name=CRON)
        self.assertIsNotNone(beat.last_succeeded_at)

    def test_a_success_resolves_the_failure_it_followed(self):
        self.post({"phase": "failed", "error": "SweepAbort"})
        self.assertTrue(
            OpsAlert.objects.filter(key=f"cron:{CRON}", resolved_at__isnull=True).exists()
        )
        self.post({"phase": "succeeded"})
        self.assertFalse(
            OpsAlert.objects.filter(key=f"cron:{CRON}", resolved_at__isnull=True).exists()
        )

    def test_a_failure_keeps_only_the_error_type(self):
        self.assertEqual(self.post({"phase": "failed", "error": "SweepAbort"}).status_code, 200)
        beat = CronHeartbeat.objects.get(name=CRON)
        self.assertIsNotNone(beat.last_failed_at)
        self.assertEqual(beat.last_error, "SweepAbort")
        alert = OpsAlert.objects.get(key=f"cron:{CRON}")
        self.assertEqual(alert.kind, OpsAlertKind.CRON_FAILED)

    def test_an_error_that_is_not_a_plain_type_name_is_not_kept(self):
        # The sender is ours, but the field is free text: anything but a bare name is dropped.
        for raw in ("Error: user@example.com\nsecret", "x" * 300, ["list"], None):
            with self.subTest(error=raw):
                self.post({"phase": "failed", "error": raw})
                self.assertEqual(CronHeartbeat.objects.get(name=CRON).last_error, "unknown")

    def test_a_phase_it_does_not_know_is_refused_and_records_nothing(self):
        self.assertEqual(self.post({"phase": "exploded"}).status_code, 400)
        self.assertEqual(self.post({}).status_code, 400)
        self.assertFalse(CronHeartbeat.objects.filter(name=CRON).exists())

    def test_a_run_that_never_reports_again_is_missed(self):
        # The point of the heartbeat: silence after a day is an alert.
        CronHeartbeat.objects.create(
            name=CRON,
            first_seen_at=timezone.now() - timedelta(days=3),
            last_succeeded_at=timezone.now() - timedelta(hours=27),
        )
        self.assertEqual(ops_alerts.check_crons(), [CRON])
        self.assertTrue(
            OpsAlert.objects.filter(key=f"cron:{CRON}", kind=OpsAlertKind.CRON_MISSED).exists()
        )


# ── the outside probe's endpoint ────────────────────────────────────────


@override_settings(OPS_HEALTH_TOKEN=TOKEN)
class TestAlertingHealth(TestCase):
    def get(self, token=TOKEN):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.get(ALERTING_URL, **headers)

    def beat(self, minutes_ago):
        CronHeartbeat.objects.create(
            name=ops_alerts.TICK_NAME,
            last_succeeded_at=timezone.now() - timedelta(minutes=minutes_ago),
        )

    def test_without_the_token_it_is_not_there(self):
        self.beat(1)
        self.assertEqual(self.get(token=None).status_code, 404)
        self.assertEqual(self.get(token="wrong").status_code, 404)

    @override_settings(OPS_HEALTH_TOKEN="")
    def test_unconfigured_it_is_not_there(self):
        self.assertEqual(self.get(token="").status_code, 404)
        self.assertEqual(self.get(token="anything").status_code, 404)

    def test_a_recent_tick_is_healthy(self):
        self.beat(4)
        res = self.get()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["status"], "ok")

    def test_a_stale_tick_is_unhealthy(self):
        self.beat(16)
        self.assertEqual(self.get().status_code, 503)

    def test_a_tick_that_never_ran_is_unhealthy(self):
        self.assertEqual(self.get().status_code, 503)

    def test_an_alert_stuck_unsent_is_unhealthy(self):
        # The tick runs, but can't send: no recipient, a dead Resend key.
        self.beat(1)
        ops_alerts.raise_alert(
            OpsAlertKind.SECURITY, "k", "s", now=timezone.now() - timedelta(minutes=20)
        )
        res = self.get()
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data["unsent_alerts"], 1)

    def test_the_answer_names_nothing(self):
        self.beat(1)
        ops_alerts.raise_alert(OpsAlertKind.SECURITY, "security:x:user:1", "Account data exported")
        self.assertEqual(
            set(self.get().data), {"status", "tick_age_seconds", "unsent_alerts", "redis"}
        )


@override_settings(OPS_HEALTH_TOKEN=TOKEN)
class TestTheProbeIsWatchedBack(_NoReconnect, TestCase):
    """GitHub disables a schedule quietly; the tick has to notice."""

    def probe(self, token=TOKEN):
        return self.client.get(ALERTING_URL, HTTP_AUTHORIZATION=f"Bearer {token}")

    def test_an_authorized_call_is_the_probe_heartbeat(self):
        self.probe()
        beat = CronHeartbeat.objects.get(name=ops_alerts.PROBE_NAME)
        self.assertIsNotNone(beat.last_succeeded_at)

    def test_a_refused_call_is_not(self):
        # Anyone can GET the URL; only the probe has the token.
        self.probe(token="guess")
        self.assertFalse(CronHeartbeat.objects.filter(name=ops_alerts.PROBE_NAME).exists())

    def test_a_silent_probe_alerts_and_its_return_resolves(self):
        self.probe()
        later = timezone.now() + timedelta(hours=3)
        self.assertEqual(ops_alerts.check_crons(now=later), [ops_alerts.PROBE_NAME])
        alert = OpsAlert.objects.get(key=f"cron:{ops_alerts.PROBE_NAME}")
        self.assertIn("uptime probe", alert.summary)
        self.probe()
        alert.refresh_from_db()
        self.assertIsNotNone(alert.resolved_at)
