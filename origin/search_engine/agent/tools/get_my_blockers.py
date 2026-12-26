"""`get_my_blockers` tool — bidirectional dependency graph scoped to me.

Two halves:
  * `blocked_on_me`  — my open tasks that have an open blocker.
    Answers "what's blocking me?".
  * `blocking_others` — open tasks where I'm the assignee on the blocker
    side, downstream task still open. Answers "who am I holding up?".

Sourced from the same `TaskDependency` model + querysets as
`get_task_blockers`. The per-edge ACL redaction is identical: if the
OTHER endpoint of a dependency lives in a project the caller cannot
see, the edge is dropped and `redacted_count` is incremented so the
agent can mention the graph is partial.

Walks every open task assigned to the caller, then queries dependencies
in two batched lookups (one for `blocker_task_id__in=...`, one for
`blocked_task_id__in=...`) so the cost is O(my-open-tasks + edges) and
not O(my-open-tasks * edges).

CLOSED-ANCESTOR RULE (MIP-1544, behind `AGENT_CLOSED_ANCESTOR_RULE`): a task under a Closed or Deleted
parent, grandparent or milestone reads as Closed (`services/task_ancestry.py`), so such a task is not
"open work" (my own, or the other side of an edge) and an edge to one is left out, exactly as one
whose own status is Closed. The auto-Blocked flip (`services/task_blocking.py`) reads the same rule, so
the board and this tool agree. One extra query per call (`ancestor_rule.rule_for_projects` over the
projects the caller is in); a task in a project the caller is not in keeps its own status, its edge
is redacted either way. Flag off: nothing here runs.

ACL contract:
  * Walked tasks: `assignee_id == ctx.user_id` AND project in
    `member_project_ids`.
  * Per-edge: other endpoint's project must be in `member_project_ids`, or, with no project, it
    must be one the caller may open, or the edge is redacted (`project_scope.end_is_outside`).
"""

from __future__ import annotations

from typing import Any

from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.search_engine.agent.tools import ancestor_rule
from origin.search_engine.agent.tools.base import Tool, ToolContext
from origin.search_engine.agent.tools.project_scope import (
    end_is_outside,
    member_or_owned_project_ids,
)
from origin.services.task_fields import TASK_BODY_FIELDS
from origin.services.task_status_values import FINISHED_STATUSES

_INACTIVE_STATUSES = list(FINISHED_STATUSES)


def _serialize_my_task(t: TaskMaster) -> dict[str, Any]:
    return {
        "task_id": t.task_id,
        "display_id": t.display_id,
        "title": t.title or "",
        "status": t.status or "",
        "due_date": t.due_date.isoformat() if t.due_date else None,
        "project_id": t.project_id,
        "project_name": t.project.project_name if t.project_id else None,
    }


def _serialize_edge(dep_id: int, other: TaskMaster) -> dict[str, Any]:
    return {
        "dependency_id": dep_id,
        "task_id": other.task_id,
        "display_id": other.display_id,
        "title": other.title or "",
        "status": other.status or "",
        "project_id": other.project_id,
        "project_name": other.project.project_name if other.project_id else None,
        "assignee_id": str(other.assignee_id) if other.assignee_id else None,
    }


def blocked_on_me(ctx: ToolContext) -> list[dict[str, Any]]:
    """The `blocked_on_me` half alone, without reading the edges where I am the blocker: for a
    page that draws only what blocks the caller (MIP-3854). Same rules, same rows."""
    return _run({}, ctx, blocking=False)["blocked_on_me"]


def _run(args: dict[str, Any], ctx: ToolContext, *, blocking: bool = True) -> dict[str, Any]:  # noqa: ARG001
    # Imported here: `label_acl` imports `tools.base`, which runs this package's `__init__`.
    from origin.search_engine.agent.label_acl import LabelAccess  # noqa: PLC0415

    member_project_ids = member_or_owned_project_ids(ctx)
    access = LabelAccess(ctx)

    # None = flag off: every filter below is the old one.
    rule = (
        ancestor_rule.rule_for_projects(member_project_ids, ctx.team_id)
        if ancestor_rule.enabled()
        else None
    )
    not_open = rule.not_open if rule is not None else frozenset()

    mine = TaskMaster.objects.filter(
        team_id=ctx.team_id,
        assignee_id=ctx.user_id,
        project_id__in=member_project_ids,
        is_deleted=False,
        is_init_task=False,
    ).exclude(status__in=_INACTIVE_STATUSES)
    # Ids only: whole rows are read further down, for the few that have an edge to show. A busy
    # member has hundreds of open tasks (MIP-3854).
    my_task_ids = [t for t in mine.values_list("task_id", flat=True) if t not in not_open]

    if not my_task_ids:
        return {
            "blocked_on_me_count": 0,
            "blocking_others_count": 0,
            "blocked_on_me": [],
            "blocking_others": [],
            "redacted_count": 0,
            "__summary__": "No open tasks assigned to you.",
        }

    # Edges where one of MY tasks is BLOCKED → the OTHER side is the
    # blocker (something I'm waiting on).
    blocked_rows = (
        TaskDependency.objects.filter(blocked_task_id__in=my_task_ids)
        .select_related("blocker_task", "blocker_task__project")
        .defer(*(f"blocker_task__{name}" for name in TASK_BODY_FIELDS))
        .exclude(blocker_task__is_deleted=True)
    )
    # Edges where one of MY tasks is BLOCKING → the OTHER side is the
    # blocked task (someone waiting on me).
    blocking_rows = (
        TaskDependency.objects.filter(blocker_task_id__in=my_task_ids if blocking else [])
        .select_related("blocked_task", "blocked_task__project")
        .defer(*(f"blocked_task__{name}" for name in TASK_BODY_FIELDS))
        .exclude(blocked_task__is_deleted=True)
    )

    redacted_count = 0
    blocked_on_me_by_task: dict[int, list[dict[str, Any]]] = {}
    blocking_others_by_task: dict[int, list[dict[str, Any]]] = {}

    for dep in blocked_rows:
        blocker = dep.blocker_task
        if blocker is None:
            continue
        # Only surface still-active blockers; a Closed/Deleted blocker is
        # no longer in the user's way.
        if (blocker.status or "") in _INACTIVE_STATUSES:
            continue
        if end_is_outside(blocker, member_project_ids, access):
            redacted_count += 1
            continue
        if blocker.task_id in not_open:
            continue
        blocked_on_me_by_task.setdefault(dep.blocked_task_id, []).append(
            _serialize_edge(dep.id, blocker)
        )

    for dep in blocking_rows:
        blocked = dep.blocked_task
        if blocked is None:
            continue
        if (blocked.status or "") in _INACTIVE_STATUSES:
            continue
        if end_is_outside(blocked, member_project_ids, access):
            redacted_count += 1
            continue
        if blocked.task_id in not_open:
            continue
        blocking_others_by_task.setdefault(dep.blocker_task_id, []).append(
            _serialize_edge(dep.id, blocked)
        )

    task_by_id = (
        TaskMaster.objects.filter(task_id__in={*blocked_on_me_by_task, *blocking_others_by_task})
        .select_related("project")
        .defer(*TASK_BODY_FIELDS)
        .in_bulk()
    )

    blocked_on_me: list[dict[str, Any]] = []
    for task_id, edges in blocked_on_me_by_task.items():
        t = task_by_id.get(task_id)
        if t is None:
            continue
        row = _serialize_my_task(t)
        row["blocked_by"] = edges
        blocked_on_me.append(row)

    blocking_others: list[dict[str, Any]] = []
    for task_id, edges in blocking_others_by_task.items():
        t = task_by_id.get(task_id)
        if t is None:
            continue
        row = _serialize_my_task(t)
        row["blocking"] = edges
        blocking_others.append(row)

    # Stable sort: tasks with the most blockers first (most urgent to
    # unblock); ties broken by task_id for determinism.
    blocked_on_me.sort(key=lambda r: (-len(r["blocked_by"]), r["task_id"]))
    blocking_others.sort(key=lambda r: (-len(r["blocking"]), r["task_id"]))

    summary_bits: list[str] = []
    if blocked_on_me:
        summary_bits.append(f"{len(blocked_on_me)} task(s) blocked")
    if blocking_others:
        summary_bits.append(f"blocking {len(blocking_others)} task(s) for others")
    if not summary_bits:
        summary_bits.append("no active dependencies")
    if redacted_count:
        summary_bits.append(f"{redacted_count} edge(s) redacted")

    return {
        "blocked_on_me_count": len(blocked_on_me),
        "blocking_others_count": len(blocking_others),
        "blocked_on_me": blocked_on_me,
        "blocking_others": blocking_others,
        "redacted_count": redacted_count,
        "__summary__": "; ".join(summary_bits),
    }


GET_MY_BLOCKERS = Tool(
    name="get_my_blockers",
    description=(
        "Bidirectional dependency graph for the current user's open "
        "tasks. Returns two lists: `blocked_on_me` (my open tasks with "
        "still-active blockers) and `blocking_others` (open tasks I am "
        "the blocker for and that are still open). Use for 'what's "
        "blocking me?', 'am I blocked on anything?', 'who am I holding "
        "up?', or 'what should others know I owe them?'. Each edge "
        "includes the other task's display_id, title, status, project, "
        "and assignee. Cross-project edges to projects the caller "
        "cannot see are dropped and counted in `redacted_count` — "
        "mention the partial-graph caveat to the user when "
        "`redacted_count > 0`."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {},
        "required": [],
    },
    run=_run,
)
