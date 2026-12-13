"""Index one team right after a sign-up, a starter seed or a team join (MIP-2374).

Those three paths used to run `opensearch_reindex --since-minutes 5` on a daemon thread inside the
gunicorn worker: every team's busy chat channels were re-chunked (about 20 s of CPU holding the
GIL), the orphan sweep ran and the ACL marks were claimed, all next to the cron. Now only the new
team is indexed, and in a child process, so its CPU, its heap and its embedding wait stay out of the
web worker (one process, 500 MB).

What a caller gets: `request_team_reindex(team_id)` returns at once and never raises. Over the cap
of child processes a team waits in a queue and starts when a slot frees (MIP-3244). If the run is
lost (a deploy, a full queue, a spawn that fails) nothing is wrong: the seeded rows are fresh, so
the 10-minute cron's window picks them up and search is at most about 10 minutes late.

`mark_indexing(team_id)` says "this team's index is not ready yet" until its run succeeds, so a
search can say so instead of answering empty (`is_indexing`). It expires with the cron's window.

Modes (`SEARCH_TEAM_REINDEX_MODE`): `subprocess` (default), `thread` (the same one-team pass on a
daemon thread: the rollback), `off` (tests).
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import uuid
from typing import Optional, Sequence

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_RUNNING: dict[str, subprocess.Popen] = {}
# A request that arrived while the team's run was in flight: re-run once when it ends.
# `None` means every team lane; a set is merged with later requests.
_PENDING: dict[str, Optional[set[str]]] = {}
# Teams over the cap, first come first served: team id -> the entity types asked for (empty: all).
_WAITING: dict[str, tuple[str, ...]] = {}
_MAX_WAITING = 50
_INDEXING_KEY = "search:indexing:{team_id}"
# The cron's interval: by then the rows are indexed whatever happened to our own run.
_INDEXING_TTL_S = 600


def mark_indexing(team_id) -> None:
    """Say that `team_id`'s search index is still being built. Never raises."""
    try:
        cache.set(_INDEXING_KEY.format(team_id=team_id), 1, _INDEXING_TTL_S)
    except Exception:  # noqa: BLE001 - a hint only
        log.warning("Could not mark team=%s as indexing", team_id, exc_info=True)


def is_indexing(team_id) -> bool:
    try:
        return bool(cache.get(_INDEXING_KEY.format(team_id=team_id)))
    except Exception:  # noqa: BLE001 - a hint only
        return False


def _clear_indexing(team_id: str) -> None:
    try:
        cache.delete(_INDEXING_KEY.format(team_id=team_id))
    except Exception:  # noqa: BLE001 - it expires by itself
        log.warning("Could not clear the indexing mark of team=%s", team_id, exc_info=True)


def request_team_reindex(team_id, *, entity_types: Optional[Sequence[str]] = None) -> None:
    """Index `team_id` once the surrounding transaction commits. Best-effort, never raises."""
    try:
        tid = str(team_id)
        types = tuple(entity_types) if entity_types else ()
        transaction.on_commit(lambda: _start(tid, types))
    except Exception:  # noqa: BLE001 - sign-up and join must not fail on search
        log.warning("Team reindex request failed for team=%s", team_id, exc_info=True)


def _mode() -> str:
    return getattr(settings, "SEARCH_TEAM_REINDEX_MODE", "subprocess")


def _start(team_id: str, entity_types: tuple[str, ...]) -> None:
    try:
        mode = _mode()
        if mode == "off":
            _clear_indexing(team_id)
            return
        if mode == "thread":
            threading.Thread(
                target=_run_in_thread,
                args=(team_id, entity_types),
                daemon=True,
                name="team-reindex",
            ).start()
            return
        _start_process(team_id, entity_types)
    except Exception:  # noqa: BLE001
        log.warning("Team reindex start failed for team=%s", team_id, exc_info=True)


def _run_in_thread(team_id: str, entity_types: tuple[str, ...]) -> None:
    try:
        from origin.search_engine.ingestion import ingest_all

        ingest_all(team_id=team_id, entity_types=list(entity_types) or None)
        _clear_indexing(team_id)
    except Exception:  # noqa: BLE001
        log.warning("Team reindex (thread) failed for team=%s", team_id, exc_info=True)
    finally:
        connection.close()


def _spawn_argv(team_id: str, entity_types: tuple[str, ...]) -> list[str]:
    """The child's command line. `operator_audit._is_team_index_child` accepts this exact shape as
    a planned run, so a change here needs one there (a test ties the two)."""
    argv = [
        sys.executable,
        str(settings.BASE_DIR / "manage.py"),
        "opensearch_reindex",
        "--as-child",
        "--team-id",
        str(uuid.UUID(team_id)),
        # Django's system checks: the web process and the release already run them, and they
        # delayed the child's work by seconds (MIP-3258).
        "--skip-checks",
    ]
    if entity_types:
        argv += ["--entity-types", *entity_types]
    return argv


def _spawn_process(team_id: str, entity_types: tuple[str, ...]) -> subprocess.Popen:
    """The one place a child is created, so a test can replace it."""
    return subprocess.Popen(  # noqa: S603 - fixed argv, the team id is validated as a UUID below
        _spawn_argv(team_id, entity_types),
        stdin=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )


def _start_process(team_id: str, entity_types: tuple[str, ...]) -> None:
    uuid.UUID(team_id)  # refuses anything that is not a UUID before it reaches an argv
    with _LOCK:
        if team_id in _RUNNING:
            merged = _PENDING.get(team_id, set())
            _PENDING[team_id] = (
                None if (merged is None or not entity_types) else merged | set(entity_types)
            )
            return
        cap = int(getattr(settings, "SEARCH_TEAM_REINDEX_MAX_PROCS", 2))
        if len(_RUNNING) >= cap:
            _enqueue(team_id, entity_types)
            return
        proc = _spawn_process(team_id, entity_types)
        _RUNNING[team_id] = proc
    threading.Thread(
        target=_reap, args=(team_id, proc), daemon=True, name="team-reindex-reaper"
    ).start()


def _enqueue(team_id: str, entity_types: tuple[str, ...]) -> None:
    """Keep a team over the cap for the next free slot. Call with `_LOCK` held."""
    if team_id in _WAITING:
        before = _WAITING[team_id]
        merged = tuple(sorted({*before, *entity_types})) if before and entity_types else ()
        _WAITING[team_id] = merged
    elif len(_WAITING) < _MAX_WAITING:
        _WAITING[team_id] = entity_types
    else:
        log.info("Team reindex queue is full: the cron will index team=%s", team_id)


def _start_waiting() -> None:
    """Give free slots to the teams that wait, oldest first."""
    cap = int(getattr(settings, "SEARCH_TEAM_REINDEX_MAX_PROCS", 2))
    while True:
        with _LOCK:
            if not _WAITING or len(_RUNNING) >= cap:
                return
            team_id = next(iter(_WAITING))
            entity_types = _WAITING.pop(team_id)
        _start(team_id, entity_types)


def _reap(team_id: str, proc: subprocess.Popen) -> None:
    """Wait for the child (this releases the GIL), kill it on timeout, then run any queued re-run."""
    timeout = int(getattr(settings, "SEARCH_TEAM_REINDEX_TIMEOUT_S", 600))
    code = None
    try:
        try:
            code = proc.wait(timeout=timeout)
            if code:
                log.warning("Team reindex exited %s for team=%s", code, team_id)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            log.warning("Team reindex killed after %ss for team=%s", timeout, team_id)
    except Exception:  # noqa: BLE001
        log.warning("Team reindex reaper failed for team=%s", team_id, exc_info=True)
    finally:
        with _LOCK:
            _RUNNING.pop(team_id, None)
            pending = _PENDING.pop(team_id, False)
        if pending is not False:
            _start(team_id, tuple(sorted(pending)) if pending else ())
        elif code == 0:
            _clear_indexing(team_id)
        _start_waiting()
