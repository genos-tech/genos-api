"""Fire reminders that have come due (messages, to-dos, tasks) and the first-month trial notices.

Makes a pass every minute. Each pass takes the pending reminders whose
`remind_at` has passed, files an Inbox item in the Activities section for
each, and web-pushes the person who asked for it.

⚠️ **The cron does not run every minute — this command does.** Railway
refuses to schedule anything more often than every 5 minutes, so the
service fires `*/5` and passes `--drain-seconds`, and `drain_passes()`
makes the four one-minute passes inside that single run. The minutely
resolution is real; the *scheduling* of it is not the cron's. Asking
Railway for `* * * * *` anyway is not a degraded schedule but a dead one —
see `CronCommand.drain_passes`, and the `reminder-tick` service in `.railway/railway.ts`.

Both kinds drain in one pass, and the command keeps its message-era name so
the Railway cron service that invokes it needs no change. That is the point:
every half of a reminder's delivery is this job's work, so a second cron
service would be a second way for a whole feature to fail silently — which
is exactly how message reminders shipped broken the first time. One service
to exist means one service to notice.

This job also erases expired chat drafts (`services/chat_drafts.erase_dead_drafts`, MIP-3525),
so their 7 days need no service of their own.

And it compares the open huddles with LiveKit (`services/huddle_repair`, MIP-3531): a lost webhook,
a removal that failed and a forgotten call are put right within minutes. It runs after everything
else in a pass, for at most 20 seconds or so, and needs HUDDLES_ENABLED and LIVEKIT_* here.

The same reasoning put a third pass here (MIP-1764): the notices 5 days and
1 day before the first month of Core ends (`services/first_month_trial_notices`).
It is two indexed queries that are empty almost every minute, needs the database
and the web push keys this service already has, and a new Railway service would
start with no variables and never run. It runs LAST and its failures are logged
and counted, never raised into the reminder passes, so a bad trial row cannot
delay a reminder. No `.railway/railway.ts` change.

Modelled on `webhook_deliver_tick`, the proven outbox in this repo, minus
the retry machinery: there is nobody else's server to be unavailable here,
so a reminder either fires or the transaction rolls back and the next tick
picks it up again. `fired_at` doubles as the claim, so overlapping passes
cannot deliver the same reminder twice (see
`services/message_reminders.fire`).

⚠️ **Being a minute late is normal; being an hour late is a bug.** Minutely
passes are what make "remind me in 20 minutes" mean anything, so a backlog
is the signal worth watching — hence the `late=` figure in the summary line,
which now carries a `[pass N]` marker while draining so a wedged pass is
visible as a run that stopped counting. Individual failures log at ERROR
through the service's `logger.exception`, which `CronCommand` turns into a
failed run.
"""

from __future__ import annotations

import logging

from django.utils import timezone

from origin.management.cron_command import CronCommand
from origin.services import (
    chat_drafts,
    crypto,
    first_month_trial_notices,
    huddle_repair,
    task_reminders,
    todo_reminders,
)
from origin.services.message_reminders import due_reminders, fire_due
from origin.services.webpush_sender import vapid_configured

log = logging.getLogger("origin.reminders")

DEFAULT_LIMIT = 500
# A reminder still unfired this long after its time means the cron was down
# (or a pass is wedged). Worth a WARNING so it shows up before users report
# reminders that never came.
LATE_MINUTES = 10


class Command(CronCommand):
    help = "Deliver message, to-do and task reminders whose time has come."

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=DEFAULT_LIMIT,
            help="Max reminders per pass. A brake, not a scheduler.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Fire nothing; just report what is due.",
        )

    def handle(self, *args, **options):
        limit = options["limit"]

        if options["dry_run"]:
            # One report, never a drain: "what is due" is a question, and
            # asking it four times over four minutes answers a different one.
            now = timezone.now()
            due = due_reminders(now=now, limit=limit)
            todo_due = todo_reminders.due_reminders(now=now, limit=limit)
            self.stdout.write(f"{len(due)} message reminder(s) due")
            self.stdout.write(f"{len(todo_due)} to-do reminder(s) due")
            task_due = task_reminders.due_reminders(now=now, limit=limit)
            self.stdout.write(f"{len(task_due)} task reminder(s) due")
            trials_due = first_month_trial_notices.due_trials(now=now, limit=limit)
            self.stdout.write(f"{len(trials_due)} first-month trial notice(s) due")
            return

        # Push keys are encrypted (MIP-618). Without the key every push
        # fails inside the dispatcher, which logs and carries on, so the
        # run would stay green while no reminder reached a phone.
        if vapid_configured():
            crypto.require_keyring()

        # The marker is empty for a single pass, so a hand-run keeps the
        # exact output the runbook tells people to read.
        draining = (options.get("drain_seconds") or 0) > 0
        for number in self.drain_passes(**options):
            marker = f" [pass {number}]" if draining else ""
            self._fire_pass(limit=limit, marker=marker)
            self._repair_huddles(marker)

    def _repair_huddles(self, marker: str) -> None:
        try:
            done = huddle_repair.repair()
        except Exception:  # noqa: BLE001 - the reminders of the next pass must not suffer
            log.exception("huddles: pass failed")
            return
        if done and (done.ended or done.rooms_closed or done.corrected):
            self.stdout.write(
                f"huddles: {done.ended} ended, {done.rooms_closed} rooms closed, "
                f"{done.corrected} corrected{marker}"
            )

    def _fire_pass(self, *, limit: int, marker: str) -> None:
        # `now` is per pass, not per run: a four-minute drain whose passes
        # all shared one timestamp would keep re-asking for the same due
        # set and never see the reminders that came due while it ran.
        now = timezone.now()

        # Each kind gets its own `--limit` rather than sharing one budget: a
        # backlog of one kind must not be able to starve the other, since
        # they belong to different people and both are late by definition.
        # A raised exception from either would fail the run, so they are
        # reported together and the second still runs — the services already
        # swallow per-row failures.
        counts = fire_due(now=now, limit=limit)
        todo_counts = todo_reminders.fire_due(now=now, limit=limit)
        late_seconds = max(counts["max_late_seconds"], todo_counts["max_late_seconds"])

        if late_seconds > LATE_MINUTES * 60:
            log.warning(
                "message_reminder: oldest due reminder was %s minutes late "
                "(cron down, or a pass wedged?)",
                late_seconds // 60,
            )
        self.stdout.write(
            f"message_reminder: {counts['fired']} fired, {counts['skipped']} skipped "
            f"(of {counts['due']} due, oldest {counts['max_late_seconds']}s late){marker}"
        )
        self.stdout.write(
            f"todo_reminder: {todo_counts['fired']} fired, {todo_counts['skipped']} skipped "
            f"(of {todo_counts['due']} due, oldest {todo_counts['max_late_seconds']}s late){marker}"
        )
        # Task and milestone reminders (MIP-3058), walled off like the pass below.
        try:
            task_counts = task_reminders.fire_due(now=now, limit=limit)
        except Exception:  # noqa: BLE001 - the query itself failed
            log.exception("task_reminder: pass failed")
        else:
            if task_counts["max_late_seconds"] > LATE_MINUTES * 60:
                log.warning(
                    "task_reminder: oldest due reminder was %s minutes late",
                    task_counts["max_late_seconds"] // 60,
                )
            self.stdout.write(
                f"task_reminder: {task_counts['fired']} fired, {task_counts['skipped']} skipped "
                f"(of {task_counts['due']} due, "
                f"oldest {task_counts['max_late_seconds']}s late){marker}"
            )
        # Chat drafts that may no longer be kept (MIP-3525): one delete, walled off like the rest.
        try:
            erased = chat_drafts.erase_dead_drafts()
        except Exception:  # noqa: BLE001 - reminders must not suffer
            log.exception("chat_drafts: erase failed")
        else:
            if erased:
                self.stdout.write(f"chat_drafts: {erased} erased{marker}")
        # Last, and walled off: whatever this does, the reminders above are already delivered.
        try:
            trial_counts = first_month_trial_notices.fire_due(now=now, limit=limit)
        except Exception:  # noqa: BLE001 - the query itself failed; reminders must not suffer
            log.exception("trial_notice: pass failed")
            return
        self.stdout.write(
            f"trial_notice: {trial_counts['sent']} sent, {trial_counts['skipped']} skipped "
            f"(of {trial_counts['due']} due){marker}"
        )
