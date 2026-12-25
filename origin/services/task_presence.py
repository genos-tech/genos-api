"""Which AI sessions worked on a task in the last minutes (MIP-3283): a hint, never a lock.

Read from the agent call log (`AgentCall`); there is no table of its own and nothing for an agent to
set or clear: a session shows while its last call on the task is younger than `WINDOW` and drops off
by itself. Task status is never read or changed here.

**What shows, to whom** (Ken, 2026-12-18; rules of MIP-2833 D3):
  * the viewer's OWN agents show from their reads and writes;
  * ANOTHER member's agent shows from its WRITES only: what a teammate's agent read stays private;
  * only calls that succeeded count, and only the viewer's current team (the call's `team`);
  * the viewer must be able to open the task now (`readable_tasks_q`), else nothing is returned.
    Callers that already scoped their rows (a list view, `get_task`) pass `already_readable=True`.

**One row per session** (`run_id`): `app` (claude / chatgpt / other), `user_id` and `user_name` (whose
agent), `last_seen` (ISO time of its last call on the task), `last_op` (`read` or `write`) and
`is_you` (the same person as the viewer; another window of the viewer's own app is `is_you` too).
Newest first, at most `MAX_SESSIONS` per task. The viewer's current MCP session is left out through
`exclude_run_id`.

**A session that cannot be matched** (MIP-3293). A run id is only as stable as the cache entry that
names it: after 20 quiet minutes, a reconnect with a new session id, or more than five windows, the
caller's own earlier calls carry another run id. For a call over MCP (`own_credential` and
`live_runs` given), a row of the viewer's own CREDENTIAL is therefore shown only when its run is
one of `live_runs`: a window of that credential and client with a session id other than the
caller's. Anything else of the same credential is taken to be the caller and left out. A reconnect
with a NEW session id looks like a second window and shows (they cannot be told apart); a window
pushed out of the five remembered ids, or a second client app on the same key, is left out.
Another credential or another person is unaffected, and so are the REST routes (the chip means
"your Claude is on it").

**Bounded.** One indexed query (`agentcall_ts`, the window is a short range) for all the tasks asked
about, capped at `SCAN_LIMIT` rows, one query for the readable tasks and one for the names.

It is only as good as the log: with `AGENT_CALL_LOG` off nothing is recorded and the answer is empty.
A session may have stopped; the text that publishes this says so and tells the agent to ask the person.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Q
from django.utils import timezone

from origin.models.common.agent_call_models import (
    OP_DELETE,
    OP_READ,
    OP_WRITE,
    OUTCOME_OK,
    AgentCall,
)
from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskMaster
from origin.services.agent_calls import REST_TOOLS
from origin.views.utils.scope_guards import readable_tasks_q

#: A session shows for this long after its last call on the task.
WINDOW = timedelta(minutes=30)
MAX_SESSIONS = 5
SCAN_LIMIT = 2000
#: Calls that change something count as a write (`op` of a delete is its own class in the log).
_WRITE_OPS = (OP_WRITE, OP_DELETE)

HINT = "A hint from the call log, not a lock: a session may have stopped. Ask the person if unsure."


def _task_ids(raw: Iterable[Any]) -> set[int]:
    out: set[int] = set()
    for value in raw:
        try:
            out.add(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _readable(task_ids: set[int], viewer_id: Any, team_id: Any) -> set[int]:
    return set(
        TaskMaster.objects.filter(
            readable_tasks_q(viewer_id), task_id__in=task_ids, is_deleted=False
        ).values_list("task_id", flat=True)
    )


def _calls(task_ids: set[int], viewer_id: Any, team_id: Any, since: datetime):
    """The window's calls that may be shown to the viewer: their own (read or write) and anyone's
    write, successful, in this team, naming a task."""
    qs = AgentCall.objects.filter(ts__gte=since, team_id=team_id, outcome=OUTCOME_OK).filter(
        Q(user_id=viewer_id, op__in=(OP_READ, *_WRITE_OPS)) | Q(op__in=_WRITE_OPS)
    )
    # A script that reads over REST is not an AI session at work.
    qs = qs.exclude(tool__in=REST_TOOLS)
    if len(task_ids) == 1:
        (only,) = task_ids
        qs = qs.filter(targets__contains=[{"type": "task", "id": str(only)}])
    else:
        qs = qs.exclude(targets=[])
    return qs.order_by("-ts", "-id").values_list(
        "ts",
        "targets",
        "run_id",
        "user_id",
        "app_family",
        "op",
        "credential_kind",
        "credential_id",
    )[:SCAN_LIMIT]


def presence_for_tasks(
    task_ids: Iterable[Any],
    viewer_id: Any,
    team_id: Any,
    *,
    exclude_run_id: str | None = None,
    own_credential: tuple[str, str] | None = None,
    live_runs: set[str] | None = None,
    already_readable: bool = False,
    now: datetime | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """`{task_id: [session, ...]}` for the tasks with a session in the window; a task nobody
    worked on is not a key. `viewer_id` is the person asking."""
    ids = _task_ids(task_ids)
    if not ids or not viewer_id or not team_id:
        return {}
    if not already_readable:
        ids = _readable(ids, viewer_id, team_id)
        if not ids:
            return {}
    since = (now or timezone.now()) - WINDOW
    viewer = str(viewer_id)
    # (task_id, run_id) -> newest call; rows arrive newest first, so the first one seen wins.
    seen: dict[tuple[int, str], dict[str, Any]] = {}
    for ts, targets, run_id, user_id, app, op, cred_kind, cred_id in _calls(
        ids, viewer_id, team_id, since
    ):
        if exclude_run_id and run_id and run_id == exclude_run_id:
            continue
        if (
            own_credential is not None
            and str(user_id) == viewer
            and (cred_kind, str(cred_id)) == own_credential
            and run_id not in (live_runs or ())
        ):
            continue  # the caller's own credential and not a clearly other window: the caller
        for target in targets if isinstance(targets, list) else ():
            if not isinstance(target, dict) or target.get("type") != "task":
                continue
            try:
                task_id = int(target.get("id"))
            except (TypeError, ValueError):
                continue
            if task_id not in ids:
                continue
            # A call with no run id is one session of its own per person and app.
            key = (task_id, run_id or f"{user_id}:{app}")
            if key not in seen:
                seen[key] = {
                    "app": app,
                    "user_id": user_id,
                    "last_seen": ts,
                    "last_op": "write" if op in _WRITE_OPS else "read",
                    "is_you": str(user_id) == viewer,
                }
    if not seen:
        return {}
    names = dict(
        CustomUser.objects.filter(id__in={s["user_id"] for s in seen.values()}).values_list(
            "id", "username"
        )
    )
    out: dict[int, list[dict[str, Any]]] = {}
    for (task_id, _run), session in seen.items():
        out.setdefault(task_id, []).append(
            {
                **session,
                "user_id": str(session["user_id"]),
                "user_name": names.get(session["user_id"]) or "",
                "last_seen": session["last_seen"].isoformat(),
            }
        )
    for sessions in out.values():
        sessions.sort(key=lambda s: s["last_seen"], reverse=True)
        del sessions[MAX_SESSIONS:]
    return out


def presence_for_task(task_id: Any, viewer_id: Any, team_id: Any, **kwargs) -> list[dict[str, Any]]:
    """The sessions on one task, newest first (an empty list when nobody)."""
    try:
        key = int(task_id)
    except (TypeError, ValueError):
        return []
    return presence_for_tasks([key], viewer_id, team_id, **kwargs).get(key, [])


def rest_rows(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A task's sessions as the web client reads them (camelCase)."""
    return [
        {
            "app": s["app"],
            "userId": s["user_id"],
            "userName": s["user_name"],
            "lastSeen": s["last_seen"],
            "lastOp": s["last_op"],
            "isYou": s["is_you"],
        }
        for s in sessions
    ]
