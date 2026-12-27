"""`python manage.py schedule_tick` — run the members' schedules that have come due (MIP-1147).

Fires every five minutes (the `schedule-tick` service in `.railway/railway.ts`). Each pass
takes the enabled schedules whose `next_run_at` has passed, oldest first, and runs each one's
job as its member (`services.schedules.run_due`). The rules (claim, lateness, failures) live
there.

After the due runs, the tick also seeds the suggested schedules for a few members who never
opened the Schedules page (`schedule_defaults.seed_pending`, MIP-1178), inside the same time
budget. Failures here are per member and log at WARNING, so a member's broken job never turns the
cron red. Only a fault in the tick itself (the database) logs at ERROR and fails the run.
A tick that stops running shows up through its heartbeat (`CRON_SCHEDULES["schedule-tick"]`).

Usage:
    python manage.py schedule_tick
    python manage.py schedule_tick --dry-run
"""

from __future__ import annotations

import logging
import time

from django.utils import timezone

from origin.management.cron_command import CronCommand
from origin.services import (
    apple_signin,
    automation_engine,
    schedule_defaults,
    schedules,
    task_repeats,
)

log = logging.getLogger("origin.schedules")

# Under the cron interval: a tick that overran would make Railway skip the next one.
DEFAULT_BUDGET_SECONDS = 240
DEFAULT_LIMIT = 200
# A due schedule still waiting this long means the cron was down or a pass wedged.
LATE_MINUTES = 15


class Command(CronCommand):
    help = "Run the member schedules whose time has come."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
        parser.add_argument("--budget-seconds", type=int, default=DEFAULT_BUDGET_SECONDS)
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Run nothing and write nothing; just report what is due.",
        )

    def handle(self, *args, **options):
        now = timezone.now()
        if options["dry_run"]:
            rows = schedules.due_schedules(now=now, limit=options["limit"])
            self.stdout.write(f"[dry-run] {len(rows)} schedule(s) due")
            for row in rows:
                self.stdout.write(
                    f"[dry-run] {row.pk} job={row.job} due={row.next_run_at.isoformat()}"
                )
            pending = schedule_defaults.pending_members(now=now)
            self.stdout.write(f"[dry-run] {len(pending)} member(s) would be seeded")
            return

        # Automation rules nobody flushed (MIP-2498): a worker that died between a change and
        # its rules, or a command that wrote tasks.
        if swept := automation_engine.sweep():
            self.stdout.write(f"schedule_tick: {swept} pending automation task(s) run")
        # Sign in with Apple grants of deleted accounts that Apple has not taken yet.
        if ended := apple_signin.retry_revocations():
            self.stdout.write(f"schedule_tick: {ended} Apple grant(s) ended")
        # Repeating tasks (MIP-4105), before the reports: a date that is due must not wait for one.
        # Their own budget, which with the reports' stays under the cron interval.
        try:
            if (made := task_repeats.run_due(now=now)).due or made.resumed:
                self.stdout.write(f"schedule_tick: repeating tasks: {made}")
        except Exception:  # noqa: BLE001 - the reports still run; ERROR turns the run red
            log.exception("schedule_tick: the repeating tasks failed")
        started = time.monotonic()
        # Schedules follow the plan (MIP-1213): pause Free members', resume the ones paused for
        # the plan whose member has it again. Before the run, so nothing runs that should not.
        plan = schedules.sync_plan(now=now)
        summary = schedules.run_due(
            now=now, budget_seconds=options["budget_seconds"], limit=options["limit"]
        )
        seeded = schedule_defaults.seed_pending(
            now=now, deadline=started + options["budget_seconds"]
        )
        if summary.max_late_seconds > LATE_MINUTES * 60:
            log.warning(
                "schedule_tick: oldest due schedule was %d minutes late "
                "(cron down, or a pass wedged?)",
                summary.max_late_seconds // 60,
            )
        self.stdout.write(
            f"schedule_tick: {summary.ran} ran, {summary.failed} failed, "
            f"{summary.skipped_late} skipped late, {summary.skipped_access} skipped access, "
            f"{summary.paused} paused, {summary.claimed_elsewhere} claimed elsewhere, "
            f"{summary.deferred} deferred (of {summary.due} due, "
            f"oldest {summary.max_late_seconds}s late); "
            f"seeded {seeded.members} member(s) with {seeded.schedules} schedule(s), "
            f"{seeded.failed} seeding failed; plan: {plan.paused} paused, {plan.resumed} resumed, "
            f"{summary.skipped_plan} skipped"
        )
