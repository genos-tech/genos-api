"""Which other AI sessions are on the work in an answer (MIP-3283, MIP-4231, MIP-4232), MCP only.

`augment` functions: they run after the registry tool, so the tool's access check has already run,
and they only add a field. The in-app agent shares those tools and is left as it was. The rules (who
is shown, the window, privacy) are `origin/services/task_presence.py`.

  * `get_task`: `agents_recently_on_it`, the sessions on the task, and on a milestone's own task
    `recent_agents_on_tasks`;
  * `get_milestone_summary`: `recent_agents_on_tasks` (its tasks) and `recent_agent` (itself);
  * `search_workspace`, `list_tasks`, `list_my_tasks`, and a `duplicate` of `create_task`,
    `create_task_plan` and `manage_milestone`: `recent_agent` on each item with a session.

A field is absent when there is nothing to say. The marks are read on every answer, so they are one
short line each, and an answer costs the same number of queries whatever it holds. Only items the
caller may open are named or counted. The caller's own current session is left out, and so is any
call of the caller's own credential that cannot clearly be told from another window (MIP-3293).
"""

from __future__ import annotations

from typing import Any

from django.db.models import Q
from django.utils import timezone

from origin.middleware.current_user import get_current_run_id, get_current_run_scope
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.base import wrap_workspace_content
from origin.services import agent_calls, task_presence
from origin.services.milestone_rollup import milestone_work_q
from origin.services.task_presence import MILESTONE, TASK
from origin.views.utils.scope_guards import readable_tasks_q

FIELD = "agents_recently_on_it"
MARK = "recent_agent"
TASKS_FIELD = "recent_agents_on_tasks"
#: Tasks named in `recent_agents_on_tasks`; the others are counted.
MAX_TASKS = 5
_MAX_NAME = 40

#: Added to `get_task`'s description.
DESCRIPTION = (
    "`agents_recently_on_it` (only when there is one) lists AI sessions that touched this task in "
    "the last 30 minutes (`app`, `user_name`, `last_seen`, `last_op`, `is_you` for your own other "
    "session): a hint from the call log, not a lock, and a session may have stopped. If unsure "
    "whether someone is still on it, ask the person; do not wait, and never change the task's "
    "status because of it. A milestone's own task also has `recent_agents_on_tasks`."
)
#: Added to the descriptions of the tools that mark items.
MARK_DESCRIPTION = " `recent_agent`: another AI session on it, last 30 minutes (not a lock)."
SUMMARY_DESCRIPTION = (
    " `recent_agents_on_tasks`, `recent_agent` (the milestone): other AI sessions, last 30 "
    "minutes (not a lock)."
)


def _caller() -> dict[str, Any]:
    """The arguments that leave the caller's own session out of a presence lookup."""
    run_id = get_current_run_id()
    scope = get_current_run_scope()
    own_credential = live_runs = None
    if scope is not None and not scope[3]:
        # A synthetic session (no conversation id): the run id is only as stable as the cache
        # entry, so the caller's own credential shows only for a clearly other window.
        kind, credential_id, client, _by_conversation = scope
        own_credential = (kind, str(credential_id))
        live_runs = agent_calls.window_runs(kind, credential_id, client) - {run_id}
    return {"exclude_run_id": run_id, "own_credential": own_credential, "live_runs": live_runs}


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _who(session: dict[str, Any]) -> str:
    app = session["app"] if session["app"] != "other" else "AI app"
    name = "you (other session)" if session["is_you"] else session["user_name"][:_MAX_NAME]
    return f"{app}, {name}"


def _ago(session: dict[str, Any]) -> str:
    minutes = int((timezone.now() - session["last_seen"]).total_seconds() // 60)
    return f"{minutes} min ago" if minutes > 0 else "just now"


def _mark(session: dict[str, Any]) -> str:
    return f"{_who(session)}, {_ago(session)}"


def _newest(found: dict, *refs: tuple[str, int | None]) -> dict[str, Any] | None:
    """The newest session among these items (a milestone is itself and its own task)."""
    sessions = [found[ref][0] for ref in refs if ref in found]
    return max(sessions, key=lambda s: s["last_seen"]) if sessions else None


def _marks(
    task_ids: set[int], milestone_ids: set[int], ctx: ToolContext
) -> tuple[dict[int, str], dict[int, str]]:
    """`({task_id: mark}, {milestone_id: mark})` for the items of one answer: at most three
    queries (which tasks are milestones' own, the calls, and only after a hit what may be read).
    A milestone and its own task are one thing: a session on either marks both."""
    if not (task_ids or milestone_ids):
        return {}, {}
    pairs = list(
        MilestoneMaster.objects.filter(
            Q(task_id__in=task_ids) | Q(milestone_id__in=milestone_ids),
            team_id=ctx.team_id,
            is_deleted=False,
        ).values_list("milestone_id", "task_id")
    )
    own_task = {milestone_id: task_id for milestone_id, task_id in pairs if task_id}
    backs = {task_id: milestone_id for milestone_id, task_id in own_task.items()}
    found = task_presence.newest_sessions(
        ctx.user_id,
        ctx.team_id,
        task_ids=task_ids | {own_task[m] for m in milestone_ids if m in own_task},
        milestone_ids=milestone_ids | {backs[t] for t in task_ids if t in backs},
        **_caller(),
    )
    if not found:
        return {}, {}
    # A milestone is opened through its own task: one without it gets no mark.
    wanted = {(TASK, t): _newest(found, (TASK, t), (MILESTONE, backs.get(t))) for t in task_ids} | {
        (MILESTONE, m): _newest(found, (MILESTONE, m), (TASK, own_task[m]))
        for m in milestone_ids
        if m in own_task
    }
    hits = {ref: session for ref, session in wanted.items() if session}
    if not hits:
        return {}, {}
    opened = set(
        TaskMaster.objects.filter(
            readable_tasks_q(ctx.user_id),
            task_id__in={i if kind == TASK else own_task[i] for kind, i in hits},
            is_deleted=False,
        ).values_list("task_id", flat=True)
    )
    tasks = {i: _mark(s) for (kind, i), s in hits.items() if kind == TASK and i in opened}
    milestones = {
        i: _mark(s) for (kind, i), s in hits.items() if kind == MILESTONE and own_task[i] in opened
    }
    return tasks, milestones


def _marked(rows: list, ctx: ToolContext) -> list:
    """The rows with `recent_agent` on those that have one. A row is a milestone when it is a
    search hit of one (`entity_type`), else it is the task of its `task_id`."""

    def ref(row: Any) -> tuple[str, int] | None:
        if not isinstance(row, dict):
            return None
        kind = row.get("entity_type", TASK)
        if kind not in (TASK, MILESTONE):
            return None  # a note or a chat hit names a task it is not
        ident = _int(row.get("task_id" if kind == TASK else "milestone_id"))
        return (kind, ident) if ident else None

    refs = [ref(row) for row in rows]
    tasks, milestones = _marks(
        {i for r in refs if r for kind, i in [r] if kind == TASK},
        {i for r in refs if r for kind, i in [r] if kind == MILESTONE},
        ctx,
    )
    out = []
    for row, r in zip(rows, refs):
        mark = r and (tasks if r[0] == TASK else milestones).get(r[1])
        out.append({**row, MARK: mark} if mark else row)
    return out


def with_recent_agent_marks(payload: dict, args: dict, mcp_args: dict, ctx: ToolContext) -> dict:
    """`search_workspace`, `list_tasks`, `list_my_tasks`. Never fails the read."""
    if not isinstance(payload, dict):
        return payload
    try:
        for key in ("tasks", "matches", "just_created"):
            if isinstance(rows := payload.get(key), list):
                payload = {**payload, key: _marked(rows, ctx)}
    except Exception:  # noqa: BLE001 - a hint must never break the read
        pass
    return payload


def _fenced_mark(row: dict) -> dict:
    """A write's answer carries the untrusted-content notice only when fenced text comes back, and
    the mark holds a teammate's typed name. The fence is taken off before the answer goes."""
    return {**row, MARK: wrap_workspace_content(row[MARK])} if MARK in row else row


def with_recent_agent_on_duplicates(
    payload: dict, args: dict, mcp_args: dict, ctx: ToolContext
) -> dict:
    """`create_task`, `create_task_plan`, `manage_milestone`: the likely duplicates it names say when another session is on them. The task
    is made either way."""
    try:
        suggestions = payload.get("suggestions") or []
        if not any(s.get("kind") == "duplicate" for s in suggestions):
            return payload
        return {
            **payload,
            "suggestions": [
                {**s, "candidates": [_fenced_mark(c) for c in _marked(s["candidates"], ctx)]}
                if s.get("kind") == "duplicate"
                else s
                for s in suggestions
            ],
        }
    except Exception:  # noqa: BLE001 - the task exists; a hint must never break the answer
        return payload


def _milestone_fields(milestone_id: int, ctx: ToolContext) -> tuple[dict, dict | None]:
    """`({TASKS_FIELD: lines} or {}, the newest session on the milestone itself)`. Three queries:
    the milestone, its tasks the caller may open, their calls."""
    milestone = MilestoneMaster.objects.filter(
        milestone_id=milestone_id, team_id=ctx.team_id, is_deleted=False
    ).first()
    if milestone is None:
        return {}, None
    mine = milestone_work_q(milestone)
    if milestone.task_id:
        mine |= Q(task_id=milestone.task_id)
    display_ids = {
        task_id: f"{code}-{number}" if code and number is not None else f"#{task_id}"
        for task_id, number, code in TaskMaster.objects.filter(
            mine, readable_tasks_q(ctx.user_id), is_deleted=False
        ).values_list("task_id", "project_task_number", "project__code")
    }
    # Without its own task the caller may open, the milestone itself is not asked about.
    own = milestone.task_id if milestone.task_id in display_ids else None
    found = task_presence.newest_sessions(
        ctx.user_id,
        ctx.team_id,
        task_ids=display_ids,
        milestone_ids=[milestone.milestone_id] if own else [],
        **_caller(),
    )
    itself = _newest(found, (MILESTONE, milestone.milestone_id), (TASK, own))
    on_tasks = sorted(
        ((sessions[0], i) for (kind, i), sessions in found.items() if kind == TASK and i != own),
        key=lambda pair: pair[0]["last_seen"],
        reverse=True,
    )
    lines = [
        f"{display_ids[i]}: {_who(s)}, {'wrote' if s['last_op'] == 'write' else 'read'} {_ago(s)}"
        for s, i in on_tasks[:MAX_TASKS]
    ]
    if more := len(on_tasks) - MAX_TASKS:
        if more > 0:
            lines.append(f"+{more} more task(s)")
    return ({TASKS_FIELD: lines} if lines else {}), itself


def with_agents_on_milestone(payload: dict, args: dict, mcp_args: dict, ctx: ToolContext) -> dict:
    """`get_milestone_summary`: who is on its tasks, and on itself. Never fails the read."""
    try:
        fields, itself = _milestone_fields(payload["milestone_id"], ctx)
        if itself:
            fields[MARK] = _mark(itself)
    except Exception:  # noqa: BLE001 - a hint must never break the read
        return payload
    return {**payload, **fields}


def with_agents_recently_on_it(payload: dict, args: dict, mcp_args: dict, ctx: ToolContext) -> dict:
    """`get_task`: the other sessions on the task, and on a milestone's own task those on its
    tasks. Never fails the read."""
    if "comment_id" in mcp_args or not isinstance(payload, dict):
        return payload
    try:
        sessions = task_presence.presence_for_task(
            payload.get("task_id"),
            ctx.user_id,
            ctx.team_id,
            already_readable=True,
            **_caller(),
        )
        if sessions:
            payload = {**payload, FIELD: sessions}
        if milestone_id := payload.get("backs_milestone_id"):
            fields, itself = _milestone_fields(milestone_id, ctx)
            if itself and not sessions:  # a session on the milestone, not on this task
                fields[MARK] = _mark(itself)
            payload = {**payload, **fields}
    except Exception:  # noqa: BLE001 - a hint must never break the read
        pass
    return payload
