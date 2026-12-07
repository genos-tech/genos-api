"""`python manage.py run_file_purge` - one pass of the three file-deleting purges (MIP-2281).

backend-django starts this as a child process when the `file-purge` cron asks
(`origin/services/file_purge.py` says why). It reads `FILE_PURGE_MODE` itself: unset or `off` does
nothing, `dry-run` counts only, `apply` deletes. In order, each a small batch:

  1. `purge_deleted_tasks` (tasks Deleted for more than 30 days);
  2. `purge_detached_note_attachments` (files of notes that are gone);
  3. `purge_orphaned_task_files` (task files no row names; live tasks' files are never taken).

A step that fails does not stop the others; the run then exits non-zero, so the heartbeat records
a failure and the alert tick pages. Output is the three commands' own: counts only.

By hand, on backend-django: `FILE_PURGE_MODE=dry-run python manage.py run_file_purge`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal

from django.core.management import call_command
from django.db import connection

from apis.request_id import describe_exception
from origin.management.cron_command import CronCommand
from origin.services import file_purge

logger = logging.getLogger("origin.file_purge")

# Postgres advisory lock key: one run at a time, whichever process or worker asked.
_LOCK_KEY = 2281_000_001


def _lower_priority() -> None:
    """The web process comes first: less CPU for this child, and if the container runs out of
    memory the kernel kills this one. Best-effort (no /proc on a Mac)."""
    with contextlib.suppress(OSError):
        os.nice(10)
    with contextlib.suppress(OSError):
        with open("/proc/self/oom_score_adj", "w") as handle:
            handle.write("1000")


def _set_deadline() -> None:
    """End this process even if nothing is left watching it: SIGALRM's default action kills, also
    while blocked on the database or the volume. A hung run would keep the lock for good."""
    signal.alarm(file_purge.CHILD_DEADLINE_SECONDS)


@contextlib.contextmanager
def _single_run():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [_LOCK_KEY])
        got = cursor.fetchone()[0]
    try:
        yield got
    finally:
        if got:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [_LOCK_KEY])


class Command(CronCommand):
    help = "One pass of the three file-deleting purges, as FILE_PURGE_MODE says. Counts only."

    def add_arguments(self, parser):
        parser.add_argument(
            "--as-child",
            action="store_true",
            help="Started by backend-django: lower this process's priority.",
        )

    def handle(self, *args, **options):
        mode = file_purge.mode()
        say = self.stdout.write
        if mode == file_purge.MODE_OFF:
            say("run_file_purge: off (FILE_PURGE_MODE), nothing done")
            return
        if options["as_child"]:
            _lower_priority()
            _set_deadline()
        apply_changes = mode == file_purge.MODE_APPLY
        say(f"run_file_purge: {mode}")
        flags = {"apply": apply_changes, "yes": apply_changes}
        steps_to_run = (
            ("purge_deleted_tasks", {"limit": file_purge.TASK_LIMIT}),
            ("purge_detached_note_attachments", {"limit": file_purge.NOTE_FILE_LIMIT}),
            ("purge_orphaned_task_files", {"limit": file_purge.ORPHAN_FILE_LIMIT}),
        )
        with _single_run() as got:
            if not got:
                say("run_file_purge: another run holds the lock, nothing done")
                return
            failed = 0
            with file_purge.collect_counts() as steps:
                for name, kwargs in steps_to_run:
                    try:
                        call_command(
                            name, stdout=self.stdout, stderr=self.stderr, **flags, **kwargs
                        )
                    except Exception as exc:  # noqa: BLE001 - the other steps still run
                        failed += 1
                        # The type only: an error's text can quote a file name.
                        logger.error("file purge step %s failed: %s", name, describe_exception(exc))
            for name, _ in steps_to_run:  # a step that failed or reported nothing counts as zero
                steps.setdefault(name, dict.fromkeys(file_purge.COUNT_KEYS, 0))
            meta = file_purge.record_counts(mode, steps, failed)
            say(f"run_file_purge: counts {file_purge.counts_line(meta)} failed_steps={failed}")
