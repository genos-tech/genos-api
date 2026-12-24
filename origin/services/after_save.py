"""A small thread pool for the work a save causes but its response need not wait for (MIP-2731):
the live-update posts to genos-sockets, Web Push gating, the Google Calendar sync and the GitHub
webhook registration.

Submit from inside a `transaction.on_commit` callback, so a rolled-back write queues nothing and
jobs are queued in commit order.

* Each lane has its own threads, so a slow Google call cannot hold up a chat update.
* Within a lane, jobs with the same `key` run one at a time, in the order they were submitted.
* Each queue is bounded. A job that does not fit is dropped and logged: running it on the
  caller instead would overtake the jobs queued before it. A live update that has waited
  longer than its lane allows is dropped too.
* A job that takes something away (`submit_removal`) is never dropped for room or age.
* Best-effort: work still queued when the process is killed is lost. A normal worker exit
  waits a few seconds for it.
* Only the web process has threads (`settings.AFTER_SAVE_THREADS`). Everywhere else (tests,
  management commands, crons) `submit` runs the job at once on the caller.

Do not queue here anything that cuts off access; that must not wait behind other work.
"""

from __future__ import annotations

import atexit
import logging
import os
import queue
import threading
import time
from typing import Any, Callable, NamedTuple

from django.conf import settings
from django.db import connections

from apis.request_id import (
    bind_request_id,
    current_request_id,
    describe_exception,
    reset_request_id,
)

logger = logging.getLogger(__name__)

LIVE = "live"
WEBPUSH = "webpush"
CALENDAR = "calendar"
REINDEX = (
    "reindex"  # a long search-index refresh (MIP-3295); a lane of its own, so it holds up no other
)
GITHUB = "github"  # webhook registration for a task's PR links (MIP-3615)


class Lane(NamedTuple):
    threads: int
    queue_size: int  # per thread
    max_age_s: float | None  # None: run however late


LANES = {
    LIVE: Lane(threads=2, queue_size=1000, max_age_s=10.0),
    WEBPUSH: Lane(threads=1, queue_size=500, max_age_s=None),
    CALENDAR: Lane(threads=1, queue_size=500, max_age_s=None),
    REINDEX: Lane(threads=1, queue_size=20, max_age_s=None),
    # Two, with jobs keyed by team: a team whose calls are slow holds up only its own thread.
    GITHUB: Lane(threads=2, queue_size=200, max_age_s=None),
}

# How long a worker that is exiting waits for queued work. Kept short: with one gunicorn
# worker, its replacement starts only after it has gone.
EXIT_DRAIN_S = 3.0


class _Job(NamedTuple):
    lane: str
    key: str
    fn: Callable[..., Any]
    args: tuple
    request_id: str | None
    queued_at: float
    removal: bool


_lock = threading.Lock()
_queues: dict[str, list[queue.Queue]] = {}
_pid: int | None = None


def _reset() -> None:
    """Forget the threads and queues (a forked child has neither the threads nor, safely,
    the locks)."""
    global _lock, _pid
    _lock = threading.Lock()
    _queues.clear()
    _pid = None


os.register_at_fork(after_in_child=_reset)


def _queues_for(lane: str) -> list[queue.Queue]:
    global _pid
    with _lock:
        if _pid != os.getpid():
            _queues.clear()
            _pid = os.getpid()
        if lane not in _queues:
            spec = LANES[lane]
            _queues[lane] = []
            for n in range(spec.threads):
                jobs: queue.Queue = queue.Queue()  # `_submit` applies the bound
                _queues[lane].append(jobs)
                threading.Thread(
                    target=_work, args=(jobs,), name=f"after-save-{lane}-{n}", daemon=True
                ).start()
        return _queues[lane]


def submit(lane: str, key: str, fn: Callable[..., Any], *args: Any) -> None:
    """Run `fn(*args)` off the request thread (at once where there are no threads).

    Pass ids or values the caller will not change afterwards, never an object it goes on
    using. Never raises once threads are in use.
    """
    _submit(lane, key, fn, args, removal=False)


def submit_removal(lane: str, key: str, fn: Callable[..., Any], *args: Any) -> None:
    """`submit` for a job that takes something away (a deleted message, a calendar event):
    it keeps its place in the key's order and is never dropped for room or age."""
    _submit(lane, key, fn, args, removal=True)


def _submit(lane: str, key: str, fn: Callable[..., Any], args: tuple, *, removal: bool) -> None:
    if not settings.AFTER_SAVE_THREADS:
        fn(*args)
        return
    job = _Job(lane, key, fn, args, current_request_id(), time.monotonic(), removal)
    try:
        queues = _queues_for(lane)
        jobs = queues[hash(key) % len(queues)]
        if not removal and jobs.qsize() >= LANES[lane].queue_size:
            logger.warning("after-save job dropped, queue full lane=%s key=%s", lane, key)
            return
        jobs.put_nowait(job)
    except Exception as exc:  # noqa: BLE001 — e.g. no thread could be started
        logger.warning(
            "after-save job not queued lane=%s key=%s: %s", lane, key, describe_exception(exc)
        )


def _work(jobs: queue.Queue) -> None:
    while True:
        job = jobs.get()
        try:
            _run(job)
        finally:
            jobs.task_done()


def _run(job: _Job) -> None:
    max_age = LANES[job.lane].max_age_s
    if not job.removal and max_age is not None and time.monotonic() - job.queued_at > max_age:
        logger.warning("after-save job dropped, too old lane=%s key=%s", job.lane, job.key)
        return
    token = bind_request_id(job.request_id)
    try:
        job.fn(*job.args)
    except Exception as exc:  # noqa: BLE001 — the save is done; one job costs only itself
        # The type only: an error's text can carry content or an address (MIP-622).
        logger.warning(
            "after-save job failed lane=%s key=%s: %s", job.lane, job.key, describe_exception(exc)
        )
    finally:
        reset_request_id(token)
        # This thread has its own connection. Between jobs nothing keeps it healthy.
        connections.close_all()


def drain(timeout: float) -> bool:
    """Wait until every queued job has run. False if `timeout` seconds were not enough."""
    deadline = time.monotonic() + timeout
    while True:
        with _lock:
            pending = sum(q.unfinished_tasks for lane in _queues.values() for q in lane)
        if not pending:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


@atexit.register
def _drain_at_exit() -> None:
    if _pid == os.getpid() and not drain(EXIT_DRAIN_S):
        logger.warning("after-save work left unfinished at exit")
