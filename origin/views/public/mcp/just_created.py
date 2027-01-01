"""Tasks made minutes ago, on a `search_workspace` answer (MIP-4275), MCP only.

Search reads an index that a job fills about every 10 minutes, so a task made just now is not in it:
a second AI session that searched for the first one's task found nothing and filed it again. This
`augment` reads the newest tasks from the database and lists, under `just_created`, the ones whose
title matches the query. No model, no index, no credits: one query. A row is shown to
whoever may open the task (`readable_tasks_q`), and the search's own narrowing arguments apply.
The in-app agent shares the search tool and is left as it was.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from django.db.models import Q
from django.utils import timezone

from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.search_window import SearchWindow
from origin.services import task_duplicates
from origin.views.utils.scope_guards import readable_tasks_q

log = logging.getLogger(__name__)

FIELD = "just_created"
#: Longer than the index takes to hold a task, with room for a late run of the job.
WINDOW = task_duplicates.JUST_MADE
MAX_ROWS = 5
#: Newest tasks of the window whose titles are read.
SCAN_LIMIT = 200
#: Words of the query a title must hold (all of them when the query has fewer).
MIN_SHARED = 2.0


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def score(query: task_duplicates.TitleKey, title: task_duplicates.TitleKey) -> float:
    """How well a task's title answers a query, 0.0 for not at all. Looser than "the same work":
    few tasks are this new, and a search that shows one row too many costs little."""
    if not query.plain or not title.plain:
        return 0.0
    if f" {query.plain} " in f" {title.plain} ":
        return 2.0
    shared = sum(
        min(query.weights[word], title.weights[word])
        for word in query.weights.keys() & title.weights.keys()
    )
    if not shared or shared < min(MIN_SHARED, query.total) - 1e-9:
        return 0.0
    return 2 * shared / (query.total + title.total)


def _scope(args: dict[str, Any], ctx: ToolContext) -> Q | None:
    """The search's narrowing arguments as a `Q`; None when they leave no task to show."""
    types = args.get("entity_types")
    types = types if isinstance(types, list) and types else ["task", "milestone"]
    tasks, milestones = "task" in types, "milestone" in types
    # A note tag narrows to notes.
    if args.get("note_tags") or not (tasks or milestones):
        return None
    q = Q()
    if not milestones:
        q &= ~Q(is_milestone=True)
    if not tasks:
        q &= Q(is_milestone=True)
    for name in ("project_id", "milestone_id"):
        if value := _int(args.get(name)):
            q &= Q(**{name: value})
    if person := str(args.get("person_id") or "").strip():
        try:
            person = str(uuid.UUID(person))
        except ValueError:
            return None  # the search matches nothing for such an id too
        q &= Q(assignee_id=person) | Q(reporter_id=person)
    window = SearchWindow.from_args(args, ctx)
    if window.after:
        q &= Q(ts_updated_at__gte=window.after)
    if window.before:
        q &= Q(ts_updated_at__lte=window.before)
    return q


def _ago(made: Any) -> str:
    minutes = int((timezone.now() - made).total_seconds() // 60)
    return f"{minutes} min ago" if minutes > 0 else "just now"


def _rows(args: dict[str, Any], ctx: ToolContext, found: set[int]) -> list[dict[str, Any]]:
    """The newest tasks whose titles match, best first, without the ones the search found."""
    query = task_duplicates.title_key(str(args.get("query") or ""))
    scope = _scope(args, ctx)
    if not query.plain or scope is None:
        return []
    recent = (
        TaskMaster.objects.filter(
            scope,
            team_id=ctx.team_id,
            ts_created_at__gte=timezone.now() - WINDOW,
            is_deleted=False,
            is_init_task=False,  # a form somebody has not submitted
        )
        .filter(readable_tasks_q(ctx.user_id))
        .order_by("-ts_created_at")
        .values_list(
            "task_id",
            "title",
            "status",
            "project_id",
            "project_task_number",
            "project__code",
            "ts_created_at",
        )[:SCAN_LIMIT]
    )
    matches = []
    for row in recent:
        if row[0] not in found and (match := score(query, task_duplicates.title_key(row[1] or ""))):
            matches.append((match, row))
    # A stable sort: equal matches stay newest first.
    matches.sort(key=lambda pair: -pair[0])
    return [
        {
            "task_id": task_id,
            "display_id": f"{code}-{number}" if code and number is not None else f"#{task_id}",
            "title": title,
            "status": status,
            "project_id": project_id,
            "created": _ago(made),
        }
        for _score, (task_id, title, status, project_id, number, code, made) in matches[:MAX_ROWS]
    ]


def with_just_created(payload: dict, args: dict, mcp_args: dict, ctx: ToolContext) -> dict:
    """`search_workspace`: add `just_created` and say so in the summary. Never fails the search."""
    if not isinstance(payload, dict):
        return payload
    try:
        found = {
            _int(match.get("task_id"))
            for match in payload.get("matches") or []
            if match.get("entity_type") in ("task", "milestone")
        }
        rows = _rows(args, ctx, found)
    except Exception as e:  # noqa: BLE001 - a hint must never break the read
        log.warning("just_created lookup failed: %s", type(e).__name__)
        return payload
    if not rows:
        return payload
    note = (
        f"{len(rows)} task(s) made in the last {int(WINDOW.total_seconds() // 60)} minutes also "
        f"match: see `{FIELD}` (search may not hold them yet). Read one with `get_task` before "
        "you make a new task."
    )
    summary = payload.get("__summary__")
    return {
        **payload,
        FIELD: rows,
        "__summary__": f"{summary}\n{note}" if summary else note,
    }
