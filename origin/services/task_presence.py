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

**A named window** (MIP-4240). A caller whose run id names its window (`agent_calls.named_window`)
is shown every OTHER named window of its own credential, and none of the runs of its own window,
whatever their age: two windows of one Claude Code with the Genos plugin see each other. Its own
credential's unnamed rows stay out (they can be the same window before it had a name), and an
unnamed caller is shown no named window of its credential: both sides must say which window they
are. A named window is one row, however many of its runs are in the window.

**Bounded** (MIP-4231). One query for the calls, whatever the number of items: the database reads
the team's writes of the window and the viewer's own calls (indexes `agentcall_team_writes` and
`agentcall_user_ts`), keeps those that name one of the ASKED items and returns the newest one of
each (item, session). There is no row cap before the filter, so
a busy team cannot push a session out. Besides it, at most one query for the readable tasks. Nothing
lists what runs in a team: a caller always names the items (Ken, 2027-01-01).

It is only as good as the log: with `AGENT_CALL_LOG` off nothing is recorded and the answer is empty.
A session may have stopped; the text that publishes this says so and tells the agent to ask the person.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from django.db import connection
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
from origin.services.agent_calls import (
    REST_TOOLS,
    WINDOW_NAME_LEN,
    WINDOW_RUN_PREFIX,
    named_window,
)
from origin.views.utils.scope_guards import readable_tasks_q

#: A session shows for this long after its last call on the task.
WINDOW = timedelta(minutes=30)
MAX_SESSIONS = 5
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


def _readable(task_ids: set[int], viewer_id: Any) -> set[int]:
    return set(
        TaskMaster.objects.filter(
            readable_tasks_q(viewer_id), task_id__in=task_ids, is_deleted=False
        ).values_list("task_id", flat=True)
    )


TASK = "task"
MILESTONE = "milestone"

# The newest call of each (item, session) among the window's calls that may be shown to the viewer:
# their own (read or write) and anyone's write, successful, in this team, naming an asked item.
# A script that reads over REST is not an AI session at work (`REST_TOOLS`).
_NEWEST_SQL = """
SELECT DISTINCT ON (hit.kind, hit.ref, hit.session)
       hit.kind, hit.ref, hit.user_id, person.username, hit.app_family, hit.op, hit.ts
  FROM (
        SELECT target->>'type' AS kind,
               target->>'id' AS ref,
               CASE WHEN starts_with(call.run_id, %(named)s)
                      THEN left(call.run_id, %(named_len)s)
                    WHEN call.run_id <> '' THEN call.run_id
                    ELSE call.user_id::text || ':' || call.app_family END AS session,
               call.user_id, call.app_family, call.op, call.ts, call.id
          FROM {calls} AS call
         CROSS JOIN LATERAL jsonb_array_elements(
               CASE WHEN jsonb_typeof(call.targets) = 'array' THEN call.targets
                    ELSE '[]'::jsonb END) AS target
         WHERE call.team_id = %(team)s
           AND call.ts >= %(since)s
           AND call.outcome = %(ok)s
           AND (call.op = ANY(%(writes)s) OR (call.user_id = %(viewer)s AND call.op = %(read)s))
           AND call.tool <> ALL(%(rest_tools)s)
           {exclusions}
           AND ((target->>'type' = 'task' AND target->>'id' = ANY(%(tasks)s))
             OR (target->>'type' = 'milestone' AND target->>'id' = ANY(%(milestones)s)))
       ) AS hit
  JOIN {users} AS person ON person.id = hit.user_id
 ORDER BY hit.kind, hit.ref, hit.session, hit.ts DESC, hit.id DESC
"""


def newest_sessions(
    viewer_id: Any,
    team_id: Any,
    *,
    task_ids: Iterable[int] = (),
    milestone_ids: Iterable[int] = (),
    exclude_run_id: str | None = None,
    own_credential: tuple[str, str] | None = None,
    live_runs: set[str] | None = None,
    now: datetime | None = None,
) -> dict[tuple[str, int], list[dict[str, Any]]]:
    """`{(TASK or MILESTONE, id): [session, ...]}`, newest first, for the asked items that have a
    session in the window. ONE query, none when nothing is asked. It checks NO access: the caller
    asks only for items the viewer may open. `last_seen` is a `datetime` here."""
    tasks = [str(i) for i in task_ids]
    milestones = [str(i) for i in milestone_ids]
    if not (tasks or milestones) or not viewer_id or not team_id:
        return {}
    params: dict[str, Any] = {
        "team": str(team_id),
        "since": (now or timezone.now()) - WINDOW,
        "ok": OUTCOME_OK,
        "read": OP_READ,
        "writes": list(_WRITE_OPS),
        "viewer": str(viewer_id),
        "rest_tools": list(REST_TOOLS),
        "tasks": tasks,
        "milestones": milestones,
        "named": WINDOW_RUN_PREFIX,
        "named_len": WINDOW_NAME_LEN,
    }
    exclusions = []
    window = named_window(exclude_run_id)
    if window:  # every run of the caller's own window, whichever its session
        exclusions.append("AND NOT starts_with(call.run_id, %(excluded)s)")
        params["excluded"] = window
    elif exclude_run_id:
        exclusions.append("AND call.run_id <> %(excluded)s")
        params["excluded"] = exclude_run_id
    if own_credential is not None:
        # The caller's own credential shows only for a clearly other window: else it is the caller.
        if window:
            # The caller named its window, so another named window is clearly another one.
            other_window = "starts_with(call.run_id, %(named)s)"
        else:
            other_window = "call.run_id = ANY(%(live)s)"
            # Never empty: an empty list has no element type in SQL, and no run id is a space.
            params["live"] = [*(live_runs or ()), " "]
        exclusions.append(
            "AND NOT (call.user_id = %(viewer)s AND call.credential_kind = %(kind)s"
            f" AND call.credential_id = %(credential)s AND NOT {other_window})"
        )
        params["kind"], params["credential"] = own_credential
    sql = _NEWEST_SQL.format(
        calls=AgentCall._meta.db_table,
        users=CustomUser._meta.db_table,
        exclusions="\n           ".join(exclusions),
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    viewer = str(viewer_id)
    out: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for kind, ref, user_id, username, app, op, ts in rows:
        out.setdefault((kind, int(ref)), []).append(
            {
                "app": app,
                "user_id": str(user_id),
                "user_name": username or "",
                "last_seen": ts,
                "last_op": "write" if op in _WRITE_OPS else "read",
                "is_you": str(user_id) == viewer,
            }
        )
    for sessions in out.values():
        sessions.sort(key=lambda s: s["last_seen"], reverse=True)
    return out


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
        ids = _readable(ids, viewer_id)
    found = newest_sessions(
        viewer_id,
        team_id,
        task_ids=ids,
        exclude_run_id=exclude_run_id,
        own_credential=own_credential,
        live_runs=live_runs,
        now=now,
    )
    return {
        task_id: [{**s, "last_seen": s["last_seen"].isoformat()} for s in sessions[:MAX_SESSIONS]]
        for (_kind, task_id), sessions in found.items()
    }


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
