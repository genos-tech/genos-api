"""Run the three file-deleting purges on backend-django, outside the web worker (MIP-2281).

`purge_deleted_tasks`, `purge_detached_note_attachments` and `purge_orphaned_task_files` delete
uploaded files, and the media volume is mounted on `backend-django` only: a cron container would
delete the rows and leave the files. So the `file-purge` cron (`scripts/trigger_file_purge.py`)
only ASKS backend-django, with an authorized call, and backend-django does the work in a CHILD PROCESS
(`manage.py run_file_purge`), never on a request thread: a heavy job inside the web process took
production down on 2026-11-21. The child is the same out-of-band pattern as
`search_engine/team_reindex.py`; it lowers its own CPU priority and makes itself the first process
the kernel kills if the container runs out of memory.

THE SWITCH is `FILE_PURGE_MODE` on backend-django (read there, never sent by the caller):
unset or `off` does nothing, `dry-run` counts only, `apply` deletes for good. Any other value is
off. So the caller can only say "now"; it cannot choose what happens.

THE TOKEN is `FILE_PURGE_TRIGGER_TOKEN`, a secret of its own that only this service and the cron
hold, sent as a bearer token and compared in constant time. It opens this one route and nothing
else, so the cron needs none of backend-django's keys. Unset (or shorter than `MIN_TOKEN_LENGTH`)
refuses every call: the feature is off. Someone who has it can only start the same bounded run that
`FILE_PURGE_MODE` allows.
"""

from __future__ import annotations

import contextlib
import hmac
import logging
import subprocess
import sys
import threading
from datetime import datetime

from django.conf import settings
from django.db import connection
from django.utils import timezone

from origin.models.common.ops_models import CronHeartbeat
from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.services import ops_alerts
from origin.services.security_events import record_security_event

logger = logging.getLogger(__name__)

MODE_OFF = "off"
MODE_DRY_RUN = "dry-run"
MODE_APPLY = "apply"

# The cron's name: its heartbeat, written by backend-django (`ops_alerts.SERVER_BEAT_CRONS`).
CRON_NAME = "file-purge"
TRIGGER_PATH = "/api/v2/internal/file-purge/"

# A shorter value is treated as unset: the route is unauthenticated otherwise.
MIN_TOKEN_LENGTH = 32

# Small batches: the daily run drains a backlog over several days.
TASK_LIMIT = 20
NOTE_FILE_LIMIT = 100
ORPHAN_FILE_LIMIT = 100

# The child is killed after this. A kill is safe: each task purge is its own transaction, and a
# file left by a kill between the commit and its removal is what the orphan purge removes.
RUN_TIMEOUT_SECONDS = 900
# The child's own limit (SIGALRM), for when the web worker that watches it was recycled first.
# Later than the one above, so a watching worker kills it and records the failure.
CHILD_DEADLINE_SECONDS = RUN_TIMEOUT_SECONDS + 60


def mode() -> str:
    value = str(getattr(settings, "FILE_PURGE_MODE", "") or "").strip().lower()
    return value if value in (MODE_DRY_RUN, MODE_APPLY) else MODE_OFF


def token_is_valid(presented: str) -> bool:
    expected = str(getattr(settings, "FILE_PURGE_TRIGGER_TOKEN", "") or "").strip()
    if len(expected) < MIN_TOKEN_LENGTH:
        return False
    return hmac.compare_digest(presented.encode(), expected.encode())


def _spawn_argv() -> list[str]:
    """The child's command line. The operator audit (`ALLOWED_EXACT_ARGV`) knows these arguments."""
    return [
        sys.executable,
        str(settings.BASE_DIR / "manage.py"),
        "run_file_purge",
        "--as-child",
        "--heartbeat",
        CRON_NAME,
    ]


def _spawn() -> subprocess.Popen:
    """The one place the child is created, so a test can replace it."""
    argv = _spawn_argv()
    return subprocess.Popen(  # noqa: S603 - fixed argv, nothing from the request
        argv,
        stdin=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )


def start_run() -> None:
    """Start the child and return at once. The child takes a database lock, so a second run while
    one is going does nothing. Raises when the process cannot be created."""
    started = timezone.now()
    proc = _spawn()
    threading.Thread(
        target=_watch, args=(proc, started), daemon=True, name="file-purge-reaper"
    ).start()


def _watch(proc: subprocess.Popen, started: datetime) -> None:
    try:
        _reap(proc, started)
    finally:
        connection.close()  # this thread's own, opened only to record a failure


def _reap(proc: subprocess.Popen, started: datetime) -> None:
    """Wait for the child (this releases the GIL), kill it on timeout, and record a run that ended
    badly without saying so itself: killed, or dead before its heartbeat began. If this web worker
    is recycled first, the child runs on to its own deadline and gunicorn's master reaps it."""
    try:
        try:
            code = proc.wait(timeout=RUN_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            logger.error("file purge run killed after %ss", RUN_TIMEOUT_SECONDS)
            ops_alerts.cron_failed(CRON_NAME, f"killed after {RUN_TIMEOUT_SECONDS}s")
            return
        if not code:
            return
        logger.warning("file purge run exited %s", code)
        # A run that failed by itself has already recorded why: keep that.
        if not CronHeartbeat.objects.filter(name=CRON_NAME, last_failed_at__gte=started).exists():
            ops_alerts.cron_failed(CRON_NAME, f"run exited {code}")
    except Exception:  # noqa: BLE001 - nothing to answer to
        logger.warning("file purge reaper failed", exc_info=True)


# ---------------------------------------------------------------------------------------------
# The counts of a run (MIP-2986)
# ---------------------------------------------------------------------------------------------
# A run that ends leaves ONE audit row of numbers, so it can be read from `SecurityEvent` without
# the logs (the cron's stream and the API logs roll over). Numbers only: never a file name, a path,
# a kept-reason or an error text. Each purge command reports its own with `note_counts` while
# `run_file_purge` collects; run by hand outside it, `note_counts` does nothing.

COUNT_KEYS = ("seen", "selected", "deleted", "bytes_freed", "errors")
COUNTS_COMMAND = "run_file_purge"
_counts: dict[str, dict[str, int]] | None = None


@contextlib.contextmanager
def collect_counts():
    """Collect what the purge commands report inside the block. Yields the per-step dict."""
    global _counts  # noqa: PLW0603 - one run per process (the advisory lock keeps it so)
    steps: dict[str, dict[str, int]] = {}
    _counts = steps
    try:
        yield steps
    finally:
        _counts = None


def note_counts(step: str, **counts: int) -> None:
    """Called by a purge command at the end of its pass. `seen` is what it looked at (tasks, rows
    or files, as its step counts), `selected` what it took (or would take in a dry run), `deleted`
    the stored files really removed (0 in a dry run), `bytes_freed` their size when the step knows
    it, `errors` the files it could not delete."""
    if _counts is None:
        return
    _counts[step] = {key: int(counts.get(key, 0) or 0) for key in COUNT_KEYS}


def counts_metadata(run_mode: str, steps: dict[str, dict[str, int]], failed_steps: int) -> dict:
    meta: dict = {"command": COUNTS_COMMAND, "phase": "counts", "mode": run_mode}
    for key in COUNT_KEYS:
        meta[key] = sum(step[key] for step in steps.values())
    meta["failed_steps"] = failed_steps
    meta["steps"] = {name: dict(step) for name, step in steps.items()}
    return meta


def counts_line(meta: dict) -> str:
    """The one line both the run and the cron print: `mode=apply seen=9 selected=4 ...`."""
    parts = [f"mode={meta.get('mode', '?')}"]
    parts += [f"{key}={int(meta.get(key, 0) or 0)}" for key in COUNT_KEYS]
    return " ".join(parts)


def record_counts(run_mode: str, steps: dict[str, dict[str, int]], failed_steps: int) -> dict:
    """Write the row (never raises) and return its metadata."""
    meta = counts_metadata(run_mode, steps, failed_steps)
    record_security_event(
        SecurityAction.OPS_COMMAND,
        actor_label="system:file-purge",
        target_type="command",
        target_id=COUNTS_COMMAND,
        target_label=COUNTS_COMMAND,
        metadata=meta,
        force_source=SecuritySource.OPERATOR,
    )
    return meta


def last_run_counts() -> dict | None:
    """The totals of the latest finished run (no per-step detail), or None."""
    try:
        row = (
            SecurityEvent.objects.filter(
                action=SecurityAction.OPS_COMMAND,
                target_id=COUNTS_COMMAND,
                metadata__phase="counts",
            )
            .order_by("-event_id")
            .first()
        )
    except Exception:  # noqa: BLE001 - the answer is only a courtesy
        return None
    if row is None:
        return None
    meta = row.metadata or {}
    return {"mode": str(meta.get("mode", "")), **{k: int(meta.get(k, 0) or 0) for k in COUNT_KEYS}}
