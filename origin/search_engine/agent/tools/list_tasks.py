"""`list_tasks` tool — structured task query.

Complements `search_knowledge_base` (semantic) with a precise ORM-backed
filter for structural questions: "what are my overdue tasks?", "list all
WIP tasks in project X", "which tasks are assigned to me?".

ACL contract (defence-in-depth):
  * Base scope and visibility are one filter, `item_lines.readable_task_q`:
    this team, not deleted, and the requester is on the project, or is its
    owner, the assignee or the reporter while on the team. It is
    `LabelAccess.task_readable` as a Django Q-filter, so the whole result set
    is scoped in one query rather than per-row.
  * `project_id`, `milestone_id` and `sprint_id` are open to the project's
    members and to its owner while on the team (as `can_access_task` reads
    them). Holding a task of the project does not open them: its assignee or
    reporter may not enumerate a project by appearing on one of its tasks.
  * The tag names and the closed-ancestor rule come from the projects of the
    rows the base filter returns, so a filter reads every task the unfiltered
    list does. In a project the caller only holds tasks in, the tag names are
    those on the tasks they can read.

All user ids used for ACL come from `ctx` (server-trusted), never from the
LLM's function-call arguments.
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import date, datetime
from typing import Any

from django.db.models import Q, QuerySet

from origin.models.project.prj_models import ProjectTags
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ancestor_rule, custom_status
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.project_gone import held_or_live_q
from origin.search_engine.agent.tools.project_scope import read_reach
from origin.search_engine.agent.tools.task_enums import blank_to_none
from origin.search_engine.agent.tools.task_tags import tag_names
from origin.services.milestone_rollup import milestone_tasks_q
from origin.services.task_status_values import FINISHED_STATUSES
from origin.services.user_time import today_for_user_id

_MAX_LIMIT = 50
_VALID_STATUSES = {"Open", "WIP", "Blocked", "Pending", "Closed", "Rejected", "Deleted"}
# Mirror of the canonical frontend enum in `taskMeta.ts` (Minimal/Low/
# Normal/High/Critical). Invalid values are rejected with a clear error
# so the model corrects course rather than silently returning [].
_VALID_PRIORITIES = {"Minimal", "Low", "Normal", "High", "Critical"}


def _encode_cursor(updated_at: datetime, task_id: int) -> str:
    """Opaque position of the last row of a page: where the next one starts."""
    raw = json.dumps({"t": updated_at.isoformat(), "id": task_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        return datetime.fromisoformat(data["t"]), int(data["id"])
    except (binascii.Error, ValueError, KeyError, TypeError):
        raise ToolError(
            "`cursor` is not valid. Pass back the `next_cursor` of the previous page "
            "unchanged, together with the same filters."
        )


def _milestone_task_q(milestone: MilestoneMaster) -> Q:
    """Every task belonging to this milestone, its own backing row and
    "Deleted" ones included: the full set, for callers that need all of it
    (dependency edges, order of work). Rollups and `list_tasks` use
    `milestone_work_q` instead. The definition is shared with the UI's
    `_serialize_milestone` in `origin/services/milestone_rollup.py`."""
    return milestone_tasks_q(milestone)


def _int_arg(args: dict[str, Any], key: str) -> int | None:
    raw = args.get(key)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ToolError(f"`{key}` must be an integer (got {raw!r}).")


def _date_arg(args: dict[str, Any], key: str) -> date | None:
    raw = args.get(key)
    if raw in (None, ""):
        return None
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        raise ToolError(f"`{key}` must be an ISO 8601 date such as 2026-06-30 (got {raw!r}).")


def _known_tags(
    readable: QuerySet, project_ids: set[int], scoped_project_id: int | None
) -> set[str]:
    """The tag names a `tag` filter may name: those of the project asked about, else those of
    every project in `project_ids` and those on the `readable` tasks outside them."""
    asked = project_ids if scoped_project_id is None else {scoped_project_id}
    known = set(ProjectTags.objects.filter(project_id__in=asked).values_list("tag_name", flat=True))
    if scoped_project_id is None:
        elsewhere = readable.exclude(project_id__in=project_ids)
        for tags in elsewhere.values_list("tags", flat=True):
            known.update(tag_names(tags))
    return known


def _tag_q(raw: Any, readable: QuerySet, project_ids: set[int], scoped: int | None) -> Q | None:
    """Tasks carrying ANY of the named tags, as the app's tag filter does.

    A name is matched against `_known_tags`: exactly, else case-insensitively.
    A name not among them is refused with the names that are, because an empty
    page would read as "no task has it".
    """
    names = [raw] if isinstance(raw, str) else raw
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ToolError(f"`tag` must be a tag name or a list of tag names (got {raw!r}).")
    wanted = {n.strip() for n in names if n.strip()}
    if not wanted:
        return None
    known = _known_tags(readable, project_ids, scoped)
    matched: set[str] = set()
    unknown: list[str] = []
    for name in sorted(wanted):
        found = {k for k in known if k == name} or {
            k for k in known if k.casefold() == name.casefold()
        }
        if found:
            matched |= found
        else:
            unknown.append(name)
    if unknown:
        listed = ", ".join(repr(k) for k in sorted(known)[:30]) or "none"
        raise ToolError(
            f"`tag`: unknown tag(s) {', '.join(repr(n) for n in unknown)}. "
            f"Tags in scope: {listed}. `list_project_tags` shows a project's tags."
        )
    # A task's tags are stored as `[{tagName, tagColor, ...}]`; containment
    # matches the element by name whatever else it carries.
    query = Q()
    for name in sorted(matched):
        query |= Q(tags__contains=[{"tagName": name}])
    return query


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    # Imported here: both modules import `tools.base`, which runs this package's
    # `__init__` (the same cycle `fetch_task` documents).
    from origin.search_engine.agent.label_acl import LabelAccess  # noqa: PLC0415
    from origin.services.item_lines import readable_task_q  # noqa: PLC0415

    # Used for validating explicit project, milestone and sprint requests, and
    # for the tag names.
    reach = read_reach(ctx)
    project_ids = reach.project_ids

    # --- Base queryset: what the caller may read. ---
    # The page and `has_more` below are all computed on this set: the team's own tasks, and
    # those of the projects shared with it that the caller can open.
    may_read = readable_task_q(ctx)
    for owner_team_id, shared_ids in reach.shared.items():
        may_read |= Q(team_id=owner_team_id, project_id__in=shared_ids, is_deleted=False)
    readable = TaskMaster.objects.filter(may_read, held_or_live_q(ctx.user_id), is_init_task=False)
    qs = readable

    # --- Optional caller filters ---

    raw_project_id = args.get("project_id")
    scoped_project_id: int | None = None
    if raw_project_id is not None:
        try:
            project_id = int(raw_project_id)
        except (TypeError, ValueError):
            raise ToolError(f"`project_id` must be an integer (got {raw_project_id!r}).")
        # Extra check: enumerating all tasks in a project the caller neither
        # is on nor owns is not allowed even if they're the assignee on some
        # tasks within it.
        if project_id not in project_ids:
            raise ToolForbidden(
                f"Not authorized to list all tasks in project {project_id}. "
                "You are not a member of that project."
            )
        qs = qs.filter(project_id=project_id)
        scoped_project_id = project_id

    # MIP-4223: published over MCP only (`McpTool.surface_args`, which also resolves the references
    # to ids), so the in-app declaration and answers stay. An empty list matches nothing.
    named = args.get("task_ids") if ctx.surface == "mcp" else None
    if named is not None:
        qs = qs.filter(task_id__in=named)

    raw_statuses = args.get("status")
    if raw_statuses is not None:
        if isinstance(raw_statuses, str):
            raw_statuses = [raw_statuses]
        invalid = set(raw_statuses) - _VALID_STATUSES
        if invalid:
            raise ToolError(
                f"Invalid status value(s): {sorted(invalid)}. "
                f"Must be one of {sorted(_VALID_STATUSES)}."
            )
        qs = qs.filter(status__in=raw_statuses)

    # A task deleted in the UI is marked by this status (the task tree filters
    # on it too; `is_deleted` is not always set). It is gone, so it stays out
    # of every page unless the caller asks for it by name (MIP-776).
    asked_for_deleted = "Deleted" in (raw_statuses or [])
    if not asked_for_deleted:
        qs = qs.exclude(status="Deleted")
        readable = readable.exclude(status="Deleted")

    raw_assignee_id = args.get("assignee_id")
    if raw_assignee_id:
        # The caller supplies a user_id (UUID string) they got from
        # get_team_members or get_current_user.  We don't ACL-check the
        # assignee_id itself — it's a filter value, not an auth claim.
        qs = qs.filter(assignee_id=raw_assignee_id)

    raw_priorities = args.get("priority")
    if raw_priorities is not None:
        if isinstance(raw_priorities, str):
            raw_priorities = [raw_priorities]
        invalid_pri = set(raw_priorities) - _VALID_PRIORITIES
        if invalid_pri:
            raise ToolError(
                f"Invalid priority value(s): {sorted(invalid_pri)}. "
                f"Must be one of {sorted(_VALID_PRIORITIES)}."
            )
        qs = qs.filter(priority__in=raw_priorities)

    raw_milestone_id = args.get("milestone_id")
    if raw_milestone_id is not None:
        try:
            milestone_id = int(raw_milestone_id)
        except (TypeError, ValueError):
            raise ToolError(f"`milestone_id` must be an integer (got {raw_milestone_id!r}).")
        try:
            milestone = MilestoneMaster.objects.get(milestone_id=milestone_id, is_deleted=False)
        except MilestoneMaster.DoesNotExist:
            raise ToolError(f"Milestone {milestone_id} not found.")
        if not reach.holds(milestone.team_id, milestone.project_id):
            # The words of a missing one (MIP-1531).
            raise ToolForbidden(f"Milestone {milestone_id} not found.")
        if milestone.project_id not in project_ids:
            raise ToolForbidden(
                f"Not authorized to list tasks in milestone {milestone_id}. "
                "You are not a member of that project."
            )
        # Use the same Q-union as the milestone UI rollup so subtasks are
        # included. `.distinct()` because the union can match a row twice.
        # The milestone's work: not its own backing row, and (unless asked for)
        # not Deleted tasks, so the rows add up to the milestone's totals.
        qs = qs.filter(
            milestone_tasks_q(milestone, own_row=False, deleted=asked_for_deleted)
        ).distinct()

    # --- Tag, sprint, parent, due-date range, unassigned (MIP-877) ---
    # All validated before the query runs, like the filters above.
    if args.get("tag") is not None:
        if (tag_q := _tag_q(args["tag"], readable, project_ids, scoped_project_id)) is not None:
            qs = qs.filter(tag_q)

    if (sprint_id := _int_arg(args, "sprint_id")) is not None:
        not_found = f"Sprint {sprint_id} not found."
        sprint = Sprint.objects.filter(sprint_id=sprint_id, is_deleted=False).first()
        if sprint is None:
            raise ToolError(not_found)
        # A sprint in another team, or in a project the caller isn't in, answers
        # with the same words as one that doesn't exist, so the filter can't be
        # used to find out which sprint ids are in use. It is still a
        # ToolForbidden, so the MCP refusal counter sees the probe.
        if (
            not reach.holds(sprint.team_id, sprint.project_id)
            or sprint.project_id not in project_ids
        ):
            raise ToolForbidden(not_found)
        qs = qs.filter(sprint_id=sprint_id)

    if (parent_id := _int_arg(args, "parent_task_id")) is not None:
        parent = (
            TaskMaster.objects.select_related("project")
            .filter(task_id=parent_id, is_deleted=False)
            .first()
        )
        # A parent the caller cannot read answers as one that does not exist, so
        # the filter cannot be used to find out which task ids are in use.
        if parent is None or not (
            LabelAccess(ctx).task_readable(parent)
            or parent.project_id in reach.shared.get(str(parent.team_id), ())
        ):
            raise ToolError(f"Task {parent_id} not found.")
        qs = qs.filter(parent_task_id=parent_id)

    due_from, due_to = _date_arg(args, "due_from"), _date_arg(args, "due_to")
    if due_from and due_to and due_from > due_to:
        raise ToolError(f"`due_from` ({due_from}) is after `due_to` ({due_to}).")
    if due_from:
        qs = qs.filter(due_date__gte=due_from)
    if due_to:
        qs = qs.filter(due_date__lte=due_to)

    if args.get("unassigned"):
        if raw_assignee_id:
            raise ToolError(
                "`unassigned` and `assignee_id` can't be combined: one asks for "
                "tasks nobody has, the other for one person's."
            )
        qs = qs.filter(assignee_id__isnull=True)

    # MIP-4247: published over MCP only (`McpTool.surface_args`). In the query, so a page is
    # full and `has_more` is true of what is left.
    if ctx.surface == "mcp" and args.get("hide_closed_by_ancestor") in (True, "true"):
        candidates = qs.order_by().values_list("project_id", flat=True).distinct()
        qs = qs.exclude(task_id__in=sorted(reach.ancestor_rule(candidates).not_open))

    if args.get("overdue_only"):
        today = today_for_user_id(ctx.user_id)
        qs = qs.exclude(status__in=FINISHED_STATUSES).filter(
            due_date__isnull=False, due_date__lt=today
        )
        if ancestor_rule.enabled():  # MIP-1413: under a Closed ancestor it is not overdue
            candidates = qs.order_by().values_list("project_id", flat=True).distinct()
            rule = reach.ancestor_rule(candidates)
            qs = qs.exclude(task_id__in=sorted(rule.not_open))

    # Tasks asked for by name come in one page unless the caller says otherwise.
    default_limit = max(len(named), 1) if named is not None else 20
    try:
        limit = int(args.get("limit", default_limit))
    except (TypeError, ValueError):
        limit = default_limit
    limit = max(1, min(limit, _MAX_LIMIT))

    # Newest update first, task id to break ties: a total order, so a page
    # boundary falls between two rows the same way every time. A task updated
    # between two page requests moves to the front and is not seen again.
    qs = qs.select_related("project").order_by("-ts_updated_at", "-task_id")
    raw_cursor = args.get("cursor")
    if raw_cursor:
        after_at, after_id = _decode_cursor(str(raw_cursor))
        qs = qs.filter(
            Q(ts_updated_at__lt=after_at) | Q(ts_updated_at=after_at, task_id__lt=after_id)
        )
    # One extra row says whether anything is left.
    rows = list(qs[: limit + 1])
    has_more = len(rows) > limit
    rows = rows[:limit]

    tasks = []
    for t in rows:
        tasks.append(
            {
                "task_id": t.task_id,
                # Human-readable PRJ-123 form. Used in chip labels and
                # whenever the prose references a task — never expose the
                # raw integer task_id to end users.
                "display_id": t.display_id,
                "title": t.title,
                "status": t.status,
                "priority": blank_to_none(t.priority),
                "effort_level": blank_to_none(t.effort_level),
                "due_date": t.due_date.isoformat() if t.due_date else None,
                "assignee_id": str(t.assignee_id) if t.assignee_id else None,
                "tags": tag_names(t.tags),
                "project_id": t.project_id,
                "project_name": t.project.project_name if t.project else None,
                # Where it sits (MIP-779), so a milestone's hierarchy can be
                # rebuilt from one listing. Ids only: a title or code from
                # another row would need its own read check.
                "parent_task_id": t.parent_task_id,
                "milestone_id": t.milestone_id,
                "is_milestone": bool(t.is_milestone),
                # MIP-1852: only when true, so a live project's row is what it was.
                **({"archived": True} if t.project and t.project.archived_at else {}),
            }
        )

    if ancestor_rule.enabled() and ctx.surface != "mcp":
        # MIP-1413: the rows keep their own `status`; each says what it READS as (the MCP's fields).
        # Not on MCP, whose augment adds the same fields after this tool (MIP-1478).
        fields = ancestor_rule.row_fields([t["task_id"] for t in tasks], ctx)
        tasks = [{**t, **fields.get(t["task_id"], {})} for t in tasks]

    custom_status.add_to_tasks(tasks)  # MIP-2494 (flag `AGENT_CUSTOM_STATUS`)
    result: dict[str, Any] = {"tasks": tasks, "has_more": has_more}
    summary = f"Found {len(tasks)} task(s)"
    if has_more:
        result["next_cursor"] = _encode_cursor(rows[-1].ts_updated_at, rows[-1].task_id)
        summary += " (more available)"
    result["__summary__"] = summary
    return result


LIST_TASKS = Tool(
    name="list_tasks",
    description=(
        "Structured query for tasks: filter by project, milestone, sprint, "
        "parent task, status, priority, tag, assignee (or `unassigned`), "
        "a due-date range, or overdue. Use this instead of "
        "search_knowledge_base when the user asks a structural question like "
        "'my open tasks', 'Critical tasks in milestone X' or 'overdue tasks in project Y'. "
        "Rows carry the task's fields, project_name and where it sits: parent_task_id, "
        "milestone_id and is_milestone (a task filed under a milestone by "
        "its parent alone has a null milestone_id; the milestone's own "
        "row has is_milestone true). Newest-updated first. When more "
        "tasks match than were returned, `has_more` is true and `next_cursor` "
        "starts the next page: pass it back as `cursor` with the same filters "
        "(the list is partial until `has_more` is false). Results are scoped to tasks the current user is "
        "authorised to see (project member, assignee, or reporter)."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "project_id": {
                "type": "INTEGER",
                "description": (
                    "Restrict to one project. Resolve the name to an id with "
                    "`list_projects` first if needed. Omit to search across "
                    "all accessible projects."
                ),
            },
            "milestone_id": {
                "type": "INTEGER",
                "description": (
                    "Restrict to one milestone. Includes both direct-FK tasks "
                    "AND subtasks (tasks whose `parent_task_id` is the "
                    "milestone's backing task), but not the milestone's own "
                    "row, so the rows add up to its task counts. Resolve a "
                    "milestone name to an id with `list_milestones` first. The milestone's "
                    "project membership is checked just like `project_id`."
                ),
            },
            "status": {
                "type": "ARRAY",
                "items": {
                    "type": "STRING",
                    "enum": ["Open", "WIP", "Blocked", "Pending", "Closed", "Rejected", "Deleted"],
                },
                "description": (
                    "Filter by one or more statuses. Omit to get live work: "
                    "tasks with status Deleted are gone and are left out unless "
                    "you ask for `Deleted` by name."
                ),
            },
            "priority": {
                "type": "ARRAY",
                "items": {
                    "type": "STRING",
                    "enum": ["Minimal", "Low", "Normal", "High", "Critical"],
                },
                "description": (
                    "Filter by one or more priorities. Useful for 'show me "
                    "Critical tasks under milestone X' or 'High-priority "
                    "open tasks across my projects'."
                ),
            },
            "assignee_id": {
                "type": "STRING",
                "description": (
                    "Filter by assignee UUID. Use get_current_user to get "
                    "the caller's own id, or get_team_members to resolve "
                    "a name to a UUID."
                ),
            },
            "overdue_only": {
                "type": "BOOLEAN",
                "description": (
                    "If true, only return tasks whose due_date is in the past "
                    "and status is not Closed, Rejected or Deleted."
                ),
            },
            "tag": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": (
                    "Only tasks carrying at least one of these tags, by name "
                    "(from `list_project_tags`). An unknown name is refused."
                ),
            },
            "sprint_id": {
                "type": "INTEGER",
                "description": (
                    "Only tasks in this sprint (from `list_sprints`). A task takes "
                    "its milestone's sprint. You must be a member of its project."
                ),
            },
            "parent_task_id": {
                "type": "INTEGER",
                "description": (
                    "Only the direct sub-tasks of this task. A milestone's own "
                    "backing task lists the tasks filed under that milestone."
                ),
            },
            "due_from": {
                "type": "STRING",
                "description": "Only tasks due on or after this ISO 8601 date (2026-06-01).",
            },
            "due_to": {
                "type": "STRING",
                "description": (
                    "Only tasks due on or before this ISO 8601 date. With `due_from`, "
                    "a range; tasks with no due date are left out of either."
                ),
            },
            "unassigned": {
                "type": "BOOLEAN",
                "description": (
                    "If true, only tasks nobody is assigned to. Not together with `assignee_id`."
                ),
            },
            "limit": {
                "type": "INTEGER",
                "description": f"Page size (1–{_MAX_LIMIT}). Default 20.",
            },
            "cursor": {
                "type": "STRING",
                "description": (
                    "The `next_cursor` of the previous page, to get the next one. "
                    "Use the same filters as that call."
                ),
            },
        },
        "required": [],
    },
    run=_run,
)
