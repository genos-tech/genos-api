"""`get_change_reads` (MIP-2833): MCP-only, see `change_reads/__init__.py`.

For one change on a task (a `TaskActivity` row) that the caller's own AI app made, the items the
same agent session read just before it: tasks, notes and chat threads, as links. It answers "why did
my agent do this? what did it look at?" with what Genos already records, and nothing else: no model
call, no text of the reads (titles of items the caller can open now, as every other tool shows them).

**Whose rows.** The reads come from the agent call log (`AgentCall`), filtered on the caller and the
caller's team, and only for a change whose actor is the caller. For any other change the answer has
no reads, the same shape as a change with nothing to show. Every item is checked against the caller's
CURRENT access, by the rule of the tool that opens it (`get_task`, `get_note`, `get_chat_thread`), so
an item the caller can no longer open is left out, title and id included.

**The join.** A write made over MCP stamps its activity row's `via.run_id` with the call's run id
(`services/write_via.with_run_id`, MIP-2053); every call of that run has the same `AgentCall.run_id`.
A run is keyed loosely (`services/agent_calls`: a ChatGPT conversation, else one id per credential and
client until it is quiet for 20 minutes), so a long run can hold reads unrelated to the change: only
reads in the `WINDOW` before the change are listed, newest first, decision notes ahead, at most
`MAX_ITEMS`; `earlier_in_session` counts the distinct items read before that.

**Bounded.** One query for the task, one for the activity row, one for the run's reads (index
`agentcall_run`, capped at `SCAN_LIMIT` rows), then one batch per item kind for access and titles.

**Retention.** Call log rows are kept `agent_calls.RETENTION_DAYS` days; an older change, or one made
while the log was off, has no run id or no rows, and says so in `note`.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from origin.models.chat.unified_models import Channel
from origin.models.common.agent_call_models import OP_READ, OUTCOME_OK, AgentCall
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.acl import task_acl_user_ids
from origin.search_engine.agent.tools import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.project_gone import in_deleted_project
from origin.services.agent_calls import RETENTION_DAYS
from origin.services.channel_scope import can_read_chat
from origin.services.note_scope import readable_note_rows
from origin.views.utils.scope_guards import readable_tasks_q

#: Reads this long before the change are listed. Longer runs hold reads for other work.
WINDOW = timedelta(minutes=30)
#: A read row's time is when the call was logged, which can trail the call by a moment.
SLACK = timedelta(seconds=5)
MAX_ITEMS = 10
SCAN_LIMIT = 2000
DECISION_PREFIX = "decision:"
#: The note families a call log target names (`member_events._NOTE_FAMILY`), as note types.
_NOTE_TYPES = {"personal": 1, "task": 2, "chat": 3}
_NOTE_TYPE_NAMES = {1: "personal", 2: "task", 3: "chat"}
_KINDS = ("task", "note", "chat_thread")

NOTE_NO_RUN = (
    "This change has no agent session on record: it was not made by your AI app, or it is older "
    f"than {RETENTION_DAYS} days, or it was made while the session log was off."
)
NOTE_NOT_YOURS = (
    "This change was made by someone else's app or by a person. What a session read is shown "
    "only to the person whose app made the change; see `anchors` for what is on the task."
)
NOTE_NOTHING_READ = (
    "The session read no other task, note or chat thread shortly before this change."
)


def _int(raw: Any, name: str) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ToolError(f"`{name}` must be an integer (got {raw!r}).")


def _task(task_id: int, ctx: ToolContext) -> TaskMaster:
    try:
        task = TaskMaster.objects.select_related("project").get(task_id=task_id)
    except TaskMaster.DoesNotExist:
        raise ToolError(f"Task {task_id} not found.")
    if str(getattr(task, "team_id", "") or "") != ctx.team_id:
        raise ToolForbidden(f"Task {task_id} not found.")
    if in_deleted_project(task):
        raise ToolError(f"Task {task_id} not found.")
    allowed = task_acl_user_ids(task.project_id, task.assignee_id, task.reporter_id)
    if ctx.user_id not in allowed:
        raise ToolForbidden(f"Not authorized to view task {task_id}.")
    return task


def _activity(task: TaskMaster, raw_activity_id: Any, ctx: ToolContext) -> TaskActivity | None:
    rows = TaskActivity.objects.filter(task_id=task.task_id)
    if raw_activity_id not in (None, ""):
        activity_id = _int(raw_activity_id, "activity_id")
        row = rows.filter(activity_id=activity_id).first()
        if row is None:
            raise ToolError(
                f"Change {activity_id} is not on task {task.task_id}: take `activity_id` from "
                "`get_task_history` for this task."
            )
        return row
    # No id: the newest change on the task that the caller's own app made in a logged session.
    return (
        rows.filter(actor_id=ctx.user_id, metadata__via__run_id__isnull=False)
        .order_by("-ts_created_at", "-activity_id")
        .first()
    )


def _run_id(row: TaskActivity) -> str:
    via = (row.metadata or {}).get("via") if isinstance(row.metadata, dict) else None
    run_id = via.get("run_id") if isinstance(via, dict) else None
    return run_id if isinstance(run_id, str) else ""


def _reads(run_id: str, at, ctx: ToolContext) -> list[tuple[Any, str, str]]:
    """`(ts, type, id)` of the run's successful reads up to `at`, newest first, the caller's only."""
    rows = (
        AgentCall.objects.filter(
            run_id=run_id,
            user_id=ctx.user_id,
            team_id=ctx.team_id,
            op=OP_READ,
            outcome=OUTCOME_OK,
            ts__lte=at + SLACK,
        )
        .exclude(targets=[])
        .order_by("-ts", "-id")
        .values_list("ts", "targets")[:SCAN_LIMIT]
    )
    out = []
    for ts, targets in rows:
        for target in targets if isinstance(targets, list) else ():
            if isinstance(target, dict) and target.get("type") in _KINDS and target.get("id"):
                out.append((ts, str(target["type"]), str(target["id"])))
    return out


def _note_key(ident: str) -> tuple[int, int] | None:
    family, _, raw = ident.partition(":")
    note_type = _NOTE_TYPES.get(family)
    return (note_type, int(raw)) if note_type and raw.isdigit() else None


def _items(keys: list[tuple[str, str]], ctx: ToolContext) -> dict[tuple[str, str], dict]:
    """The rows to show for `keys`, only those the caller can open now."""
    out: dict[tuple[str, str], dict] = {}
    task_ids = {int(i) for t, i in keys if t == "task" and i.isdigit()}
    if task_ids:
        for task in (
            TaskMaster.objects.filter(readable_tasks_q(ctx.user_id), task_id__in=task_ids)
            .filter(team_id=ctx.team_id, is_deleted=False)
            .select_related("project")
        ):
            if in_deleted_project(task):
                continue
            out[("task", str(task.task_id))] = {
                "type": "task",
                "task_id": task.task_id,
                "display_id": task.display_id,
                "title": task.title,
                "project_id": task.project_id,
            }
    notes = {k: _note_key(k[1]) for k in keys if k[0] == "note"}
    readable = readable_note_rows(ctx, {n for n in notes.values() if n})
    for key, note in notes.items():
        row = readable.get(note) if note else None
        if row is not None:
            title = row.title or ""
            out[key] = {
                "type": "note",
                "note_id": note[1],
                "note_type": _NOTE_TYPE_NAMES[note[0]],
                "title": title,
                "is_decision": title.strip().lower().startswith(DECISION_PREFIX),
            }
    for kind, ident in keys:
        if kind != "chat_thread":
            continue
        chat_id, _, thread_id = ident.partition(":")
        try:
            uuid.UUID(chat_id)
        except ValueError:
            continue
        channel = Channel.objects.filter(id=chat_id, is_deleted=False).first()
        if channel is not None and can_read_chat(channel, ctx.team_id, ctx.user_id):
            row = {"type": "chat_thread", "chat_id": chat_id}
            if thread_id:
                row["thread_id"] = thread_id
            out[(kind, ident)] = row
    return out


def _anchors(task: TaskMaster, ctx: ToolContext) -> list[dict[str, str]]:
    from origin.search_engine.agent.tools.task_anchors import task_anchors  # noqa: PLC0415

    return task_anchors(task, ctx)


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    task = _task(_int(args.get("task_id"), "task_id"), ctx)
    row = _activity(task, args.get("activity_id"), ctx)
    base: dict[str, Any] = {
        "task_id": task.task_id,
        "display_id": task.display_id,
        "title": task.title,
        "anchors": _anchors(task, ctx),
        "read_before": [],
        "earlier_in_session": 0,
    }
    if row is None:
        return {**base, "change": None, "note": NOTE_NO_RUN}
    via = (row.metadata or {}).get("via") if isinstance(row.metadata, dict) else None
    change = {
        "activity_id": row.activity_id,
        "action_type": row.action_type,
        "field": row.field_name,
        "at": row.ts_created_at.isoformat(),
    }
    if str(row.actor_id or "") != str(ctx.user_id):
        return {**base, "change": change, "note": NOTE_NOT_YOURS}
    if isinstance(via, dict) and via.get("app"):
        change["app"] = via["app"]
    run_id = _run_id(row)
    if not run_id:
        return {**base, "change": change, "note": NOTE_NO_RUN}

    changed = ("task", str(task.task_id))
    recent: list[tuple[str, str]] = []
    earlier: set[tuple[str, str]] = set()
    for ts, kind, ident in _reads(run_id, row.ts_created_at, ctx):
        key = (kind, ident)
        if key == changed:
            continue
        if ts >= row.ts_created_at - WINDOW:
            if key not in recent:
                recent.append(key)
        else:
            earlier.add(key)
    shown = _items(recent, ctx)
    rows = [shown[k] for k in recent if k in shown]
    # Decisions first, then newest read first (the order `recent` is already in).
    rows.sort(key=lambda r: not r.get("is_decision", False))
    listed = {k for k in recent if k in shown}
    hidden_recent = len(listed) - min(len(listed), MAX_ITEMS)
    out = {
        **base,
        "change": change,
        "read_before": rows[:MAX_ITEMS],
        "earlier_in_session": len(earlier - listed) + hidden_recent,
    }
    if not rows:
        out["note"] = NOTE_NOTHING_READ
    return out


GET_CHANGE_READS = Tool(
    name="get_change_reads",
    description="What the same AI app session read just before one of your changes on a task.",
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "task_id": {"type": "INTEGER", "description": "The task the change is on."},
            "activity_id": {
                "type": "INTEGER",
                "description": "The change, from get_task_history. Omit for your app's newest.",
            },
        },
        "required": ["task_id"],
    },
    run=_run,
    mcp_only=True,
)
