"""Run the three file-deleting purges on backend-django, outside the web worker (MIP-2281).

`purge_deleted_tasks`, `purge_detached_note_attachments` and `purge_orphaned_task_files` delete
uploaded files, and the media volume is mounted on `backend-django` only: a cron container would
delete the rows and leave the files. So the `file-purge` cron (`manage.py trigger_file_purge`)
only ASKS backend-django, with a signed call, and backend-django does the work in a CHILD PROCESS
(`manage.py run_file_purge`), never on a request thread: a heavy job inside the web process took
production down on 2026-11-21. The child is the same out-of-band pattern as
`search_engine/team_reindex.py`; it lowers its own CPU priority and makes itself the first process
the kernel kills if the container runs out of memory.

THE SWITCH is `FILE_PURGE_MODE` on backend-django (read there, never sent by the caller):
unset or `off` does nothing, `dry-run` counts only, `apply` deletes for good. Any other value is
off. So the caller can only say "now"; it cannot choose what happens.

THE SIGNATURE is Django's `signing` (the `SECRET_KEY` both services already share, under a salt of
its own, so it signs nothing else) with a timestamp: a call older than `TOKEN_MAX_AGE` is refused.
Replaying a fresh one can only start the same bounded run again.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading

from django.conf import settings
from django.core import signing

logger = logging.getLogger(__name__)

MODE_OFF = "off"
MODE_DRY_RUN = "dry-run"
MODE_APPLY = "apply"

# The cron's name: its heartbeat, written by backend-django (`ops_alerts.SERVER_BEAT_CRONS`).
CRON_NAME = "file-purge"
TRIGGER_PATH = "/api/v2/internal/file-purge/"

_SALT = "origin.services.file_purge.trigger"
TOKEN_MAX_AGE = 300  # seconds: the clock difference between two containers, and no more

# Small batches: the daily run drains a backlog over several days.
TASK_LIMIT = 20
NOTE_FILE_LIMIT = 100
ORPHAN_FILE_LIMIT = 100

# The child is killed after this. A kill is safe: each task purge is its own transaction, and a
# file left by a kill between the commit and its removal is what the orphan purge removes.
RUN_TIMEOUT_SECONDS = 900


def mode() -> str:
    value = str(getattr(settings, "FILE_PURGE_MODE", "") or "").strip().lower()
    return value if value in (MODE_DRY_RUN, MODE_APPLY) else MODE_OFF


def make_token() -> str:
    return signing.dumps(CRON_NAME, salt=_SALT)


def token_is_valid(token: str) -> bool:
    try:
        return signing.loads(token, salt=_SALT, max_age=TOKEN_MAX_AGE) == CRON_NAME
    except signing.BadSignature:  # also an expired one
        return False


def _spawn() -> subprocess.Popen:
    """The one place the child is created, so a test can replace it."""
    argv = [
        sys.executable,
        str(settings.BASE_DIR / "manage.py"),
        "run_file_purge",
        "--as-child",
        "--heartbeat",
        CRON_NAME,
    ]
    return subprocess.Popen(  # noqa: S603 - fixed argv, nothing from the request
        argv,
        stdin=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )


def start_run() -> None:
    """Start the child and return at once. The child takes a database lock, so a second run while
    one is going does nothing. Raises when the process cannot be created."""
    proc = _spawn()
    threading.Thread(target=_reap, args=(proc,), daemon=True, name="file-purge-reaper").start()


def _reap(proc: subprocess.Popen) -> None:
    """Wait for the child (this releases the GIL) and kill it on timeout. If this web worker is
    recycled first, the child runs on and gunicorn's master reaps it."""
    try:
        try:
            code = proc.wait(timeout=RUN_TIMEOUT_SECONDS)
            if code:
                logger.warning("file purge run exited %s", code)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            logger.error("file purge run killed after %ss", RUN_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - nothing to answer to
        logger.warning("file purge reaper failed", exc_info=True)
