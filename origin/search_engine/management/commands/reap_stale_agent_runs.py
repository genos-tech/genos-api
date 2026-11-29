"""`python manage.py reap_stale_agent_runs` — close abandoned runs.

It also clears `resume_context` (private prompt content kept for a decision) from every paused run
whose approval card expired over an hour ago (MIP-2631; `--hours` does not affect this). Such a run is otherwise left as it is: still
`awaiting_approval`, with its pending step, so History and `/decide/` say it expired.

An `AgentRun` is created `status="running"` and closed by the streaming
view at end-of-stream. Two things can leave a row stuck in `running`
with a NULL `finished_at` forever:

  * the worker process died mid-run (deploy, OOM, Cloud Run scale-in) —
    nothing is left alive to write the terminal state;
  * a pre-cancellation disconnect, for rows created before the
    `GeneratorExit` handler in `_stream_ndjson` existed.

Stuck rows are not cosmetic. Every "cost per completed run" or "runs by
outcome" figure divides by a denominator that these silently inflate on
one side and never on the other, and they accumulate forever because
nothing else looks at them: the chunkers and the judge sampler both
filter `status="done"` exactly, so an abandoned row is invisible right
up until someone tries to do arithmetic with it.

This marks them `status="error"` with an explicit message, which is
honest — we do not know what happened, only that nobody closed it.
Deliberately NOT `cancelled`: that status means "the client
disconnected and we observed it", which is a thing we can prove only
from the live handler.

    python manage.py reap_stale_agent_runs                 # older than 2h
    python manage.py reap_stale_agent_runs --hours 6
    python manage.py reap_stale_agent_runs --dry-run

Scheduled hourly by the `reap-stale-agent-runs` cron service in
`.railway/railway.ts`, which beats as `reap-stale-agent-runs` so a missed run
raises an ops alert. Safe to re-run: it only touches rows still in
`running`, and paused rows still holding a `resume_context`, so a second pass
finds nothing.

The threshold must comfortably exceed the longest legitimate run. A run
is bounded by AGENT_MAX_STEPS model calls plus tools; two hours is
orders of magnitude above that, because the cost of reaping a LIVE run
(a user watching their answer get marked failed underneath them) is far
worse than the cost of a stale row living an extra hour.

What "stale" means (`STALE_RUN_HOURS`, `stale_running_q`) lives in
`origin.search_engine.stale_runs`, because deleting a person's conversations
asks the same question and must not wait for this job: a `running` run older
than the threshold does not block that delete. The `--hours` default is that
same constant.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

from origin.management.cron_command import CronCommand
from origin.search_engine import stale_runs
from origin.search_engine.models import AgentRun

log = logging.getLogger(__name__)

# A `/decide/` that passed its expiry check a moment before the card expired has not consumed the
# token yet: the row is still `awaiting_approval`, and a resumed leg that pauses again relies on the
# column (a skill run's tool ceiling is kept in it). So the context goes only well after expiry.
_EXPIRED_CARD_GRACE = timedelta(hours=1)

_STALE_MESSAGE = (
    "Run never reached a terminal state — closed by reap_stale_agent_runs. "
    "The worker most likely died mid-run (deploy, OOM, or scale-in)."
)


class Command(CronCommand):
    help = (
        "Close AgentRun rows stuck in 'running' past a cutoff, and clear the saved prompt "
        "context of expired approval cards."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--hours",
            type=int,
            default=stale_runs.STALE_RUN_HOURS,
            help=(
                "Age in hours past which a still-running run is considered stale "
                f"(default {stale_runs.STALE_RUN_HOURS})."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be closed without writing.",
        )

    def handle(self, *args, **options):
        hours = max(1, int(options["hours"]))
        dry_run = bool(options["dry_run"])
        self._close_stale_runs(hours, dry_run)
        # After the sweep, so a failure here cannot leave stuck runs open.
        self._clear_expired_cards(dry_run)

    def _close_stale_runs(self, hours: int, dry_run: bool) -> None:
        cutoff = stale_runs.stale_cutoff(hours)

        stale = AgentRun.objects.filter(stale_runs.stale_running_q(cutoff))
        rows = list(stale.values_list("run_id", "team_id", "started_at")[:200])
        if not rows:
            self.stdout.write(f"No runs stuck in 'running' older than {hours}h.")
            return

        self.stdout.write(f"Found {len(rows)} stale run(s) older than {hours}h:")
        for run_id, team_id, started in rows:
            self.stdout.write(
                f"  {run_id}  team={team_id or '(none)'}  started={started:%Y-%m-%d %H:%M}"
            )

        if dry_run:
            self.stdout.write(self.style.NOTICE("--dry-run: nothing written."))
            return

        # A single UPDATE, re-filtered on status so a run that closed
        # itself between the SELECT above and now is left alone.
        #
        # `resume_context` goes with it: a resumed run whose worker died is
        # `running`, and a queryset UPDATE never passes the stream close-out
        # that clears the private summary kept for its decision (MIP-977).
        closed = stale.update(
            status="error",
            error_message=_STALE_MESSAGE,
            finished_at=timezone.now(),
            resume_context=None,
        )
        # WARNING, not ERROR: stale rows are an expected consequence of
        # deploys and scale-in, and reaping them is this job succeeding.
        # An ERROR here would red the cron every time it did its job
        # (see CronCommand's tripwire).
        log.warning("reap_stale_agent_runs closed %s stale run(s) older than %sh", closed, hours)
        self.stdout.write(self.style.SUCCESS(f"Closed {closed} stale run(s)."))

    def _clear_expired_cards(self, dry_run: bool) -> None:
        """Drop the prompt context kept for a decision nobody can make any more (MIP-2631).

        One UPDATE filtered on status: a run already approved is `running` and is left alone."""
        expired = AgentRun.objects.filter(
            stale_runs.expired_card_q("run_id", grace=_EXPIRED_CARD_GRACE),
            status="awaiting_approval",
            resume_context__isnull=False,
        )
        if dry_run:
            count = expired.count()
            self.stdout.write(f"Would clear the saved context of {count} expired approval card(s).")
            return
        cleared = expired.update(resume_context=None)
        if cleared:
            log.info("reap_stale_agent_runs cleared %s expired card(s) saved context", cleared)
            self.stdout.write(f"Cleared the saved context of {cleared} expired approval card(s).")
