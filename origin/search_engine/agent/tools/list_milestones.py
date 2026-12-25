"""`list_milestones` tool — milestone list with per-row task rollups.

Each milestone row carries `tasks_total`, `tasks_closed`, `overdue_count`,
and `assignee_count` — same aggregation source as the milestone table
view (`_serialize_milestone`). Answers questions like "how many tasks
does each milestone have?" without forcing the agent to call
`get_milestone_summary` once per milestone.

ACL contract:
  * Tenant guard: ctx.team_id.
  * Membership guard: only milestones in projects where ctx.user_id is a
    ProjectMember. Explicit `project_id` validated against the set.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Count, Prefetch, Q

from origin.models.task.milestone_models import MilestoneAssignees, MilestoneFolder, MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ancestor_rule, custom_status
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.project_scope import member_or_owned_project_ids
from origin.search_engine.agent.tools.task_enums import blank_to_none
from origin.search_engine.agent.tools.template_prompts import has_written_body
from origin.services.task_status_values import UNCOUNTED_STATUSES
from origin.services.user_time import today_for_user_id

_MAX_LIMIT = 100
_MAX_OFFSET = 1_000_000  # far past any list; keeps the number one the database can take
_VALID_STATUSES = {"Open", "WIP", "Blocked", "Pending", "Closed", "Rejected", "Deleted"}
_CLOSED_STATUSES = ["Closed", "Rejected", "Deleted"]


def _backing_display_id(m: MilestoneMaster) -> str | None:
    """`PRJ-123` for the milestone's backing task; None for a legacy milestone
    with no backing task or a task with no project code (`display_id` would
    fall back to `#<task_id>`, which is not a reference to a milestone)."""
    if not m.task_id:
        return None
    shown = m.task.display_id
    return None if shown.startswith("#") else shown


def _as_status_list(value: Any) -> list[Any]:
    """A status filter arrives as a list, or as one bare string."""
    if isinstance(value, str):
        return [value]
    return list(value) if isinstance(value, (list, tuple, set)) else [value]


def _folders_named(folders: list[MilestoneFolder], wanted: str) -> list[int]:
    """The ids of the folders `wanted` means: a folder id, else a name in any letter case
    (the same name may be used in several projects)."""
    if wanted.isdecimal():
        by_id = [f.folder_id for f in folders if f.folder_id == int(wanted)]
        if by_id:
            return by_id
    name = wanted.casefold()
    return [f.folder_id for f in folders if f.name.strip().casefold() == name]


def _folder_rows(folders: list[MilestoneFolder]) -> list[dict[str, Any]]:
    """Each folder with how many milestones it holds, whatever the call's filters. One query."""
    counts = {
        row["folder_id"]: row
        for row in MilestoneMaster.objects.filter(
            folder_id__in=[f.folder_id for f in folders], is_deleted=False
        )
        .values("folder_id")
        .annotate(
            total=Count("milestone_id"),
            open=Count("milestone_id", filter=~Q(status__in=_CLOSED_STATUSES)),
        )
    }
    return [
        {
            "folder_id": f.folder_id,
            "project_id": f.project_id,
            "name": f.name,
            "milestones_open": counts.get(f.folder_id, {}).get("open", 0),
            "milestones_total": counts.get(f.folder_id, {}).get("total", 0),
        }
        for f in folders
    ]


def _rollups(milestones: list[MilestoneMaster], rule: Any, today: Any) -> dict[int, dict[str, int]]:
    """`{milestone_id: {tasks_total, tasks_closed, overdue}}` for all rows in ONE query.

    Same predicate as `milestone_work_q` (FK branch, or the children of the backing row that are
    not milestones themselves; never the backing row, never a Deleted or Rejected status,
    own or effective), applied in Python over the candidate rows so the query count does not grow
    with the number of milestones (it used to be one aggregate per milestone).
    """
    out = {m.milestone_id: {"tasks_total": 0, "tasks_closed": 0, "overdue": 0} for m in milestones}
    if not out:
        return out
    backing_of = {m.milestone_id: m.task_id for m in milestones}
    by_backing: dict[int, list[MilestoneMaster]] = {}
    for m in milestones:
        if m.task_id is not None:
            by_backing.setdefault(m.task_id, []).append(m)
    match = Q(milestone_id__in=list(out))
    if by_backing:
        match |= Q(parent_task_id__in=list(by_backing))
    rows = (
        TaskMaster.objects.filter(match, is_deleted=False, is_init_task=False)
        .exclude(status__in=UNCOUNTED_STATUSES)
        .values_list(
            "task_id", "milestone_id", "parent_task_id", "is_milestone", "status", "due_date"
        )
    )
    for task_id, milestone_id, parent_id, is_milestone, status, due_date in rows:
        eff = status
        if rule is not None:
            if task_id in rule.deleted or task_id in rule.rejected:
                continue
            if task_id in rule.closed:
                eff = "Closed"
        owners = {milestone_id} if milestone_id in out else set()
        if parent_id is not None and not is_milestone:
            owners.update(m.milestone_id for m in by_backing.get(parent_id, ()))
        for owner in owners:
            if task_id == backing_of[owner]:
                continue  # the milestone's own backing row is not its work
            agg = out[owner]
            agg["tasks_total"] += 1
            if eff == "Closed":
                agg["tasks_closed"] += 1
            if due_date is not None and due_date < today and eff not in _CLOSED_STATUSES:
                agg["overdue"] += 1
    return out


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    member_project_ids = member_or_owned_project_ids(ctx)

    raw_project_id = args.get("project_id")
    scoped_project_ids: set[int] = member_project_ids
    if raw_project_id is not None:
        try:
            project_id = int(raw_project_id)
        except (TypeError, ValueError):
            raise ToolError(f"`project_id` must be an integer (got {raw_project_id!r}).")
        if project_id not in member_project_ids:
            raise ToolForbidden(
                f"Not authorized to list milestones in project {project_id}. "
                "You are not a member of that project."
            )
        scoped_project_ids = {project_id}

    # `status` is the name `list_tasks` takes; `statuses` is the older spelling,
    # kept as an alias (MIP-871).
    new_status, old_status = args.get("status"), args.get("statuses")
    if (
        new_status is not None
        and old_status is not None
        and _as_status_list(new_status) != _as_status_list(old_status)
    ):
        raise ToolError(
            "`status` and `statuses` are the same filter and were given different "
            "values. Send one of them (`status`)."
        )
    raw_statuses = new_status if new_status is not None else old_status
    statuses_filter: list[str] | None = None
    if raw_statuses is not None:
        raw_statuses = _as_status_list(raw_statuses)
        invalid = set(raw_statuses) - _VALID_STATUSES
        if invalid:
            raise ToolError(
                f"Invalid status value(s): {sorted(invalid)}. "
                f"Must be one of {sorted(_VALID_STATUSES)}."
            )
        statuses_filter = list(raw_statuses)

    # `assignee_id` is the name every sibling tool uses; `assignee_user_id` is
    # the older spelling, kept as an alias (MIP-827).
    new_name, old_name = args.get("assignee_id"), args.get("assignee_user_id")
    if new_name and old_name and str(new_name).strip().lower() != str(old_name).strip().lower():
        raise ToolError(
            "`assignee_id` and `assignee_user_id` are the same filter and were given "
            "different values. Send one of them (`assignee_id`)."
        )
    raw_assignee_user_id = new_name or old_name
    assignee_user_id: str | None = None
    if raw_assignee_user_id:
        # We don't ACL-check the assignee id itself — it's a filter value,
        # not an auth claim. The caller's own project-membership scope on
        # `scoped_project_ids` still applies, so the filter only narrows
        # within milestones the caller could already see.
        assignee_user_id = str(raw_assignee_user_id)

    wanted_folder = str(blank_to_none(args.get("folder")) or "").strip()
    # A folder is asked for as a whole, so its default page is the largest one.
    default_limit = _MAX_LIMIT if wanted_folder else 50
    try:
        limit = int(args.get("limit", default_limit))
    except (TypeError, ValueError):
        limit = default_limit
    limit = max(1, min(limit, _MAX_LIMIT))
    try:
        offset = min(max(0, int(args.get("offset") or 0)), _MAX_OFFSET)
    except (TypeError, ValueError, OverflowError):
        raise ToolError(f"`offset` must be an integer (got {args.get('offset')!r}).")

    # The projects' milestone folders (MIP-847), so a folder id has a source:
    # `manage_milestone` files a milestone by `milestone_folder_id` and
    # renames / deletes a folder by it.
    folder_objects = list(
        MilestoneFolder.objects.filter(project_id__in=scoped_project_ids).order_by(
            "project_id", "sort_order", "folder_id"
        )
    )

    qs = (
        MilestoneMaster.objects.select_related("project", "task", "task__project", "folder")
        .prefetch_related(
            Prefetch(
                "milestone_assignees",
                queryset=MilestoneAssignees.objects.order_by("ts_created_at", "id"),
            )
        )
        .filter(
            team_id=ctx.team_id,
            project_id__in=scoped_project_ids,
            is_deleted=False,
        )
    )
    folder_ids: list[int] | None = None
    if wanted_folder:
        folder_ids = _folders_named(folder_objects, wanted_folder)
        qs = qs.filter(folder_id__in=folder_ids)
    if statuses_filter:
        qs = qs.filter(status__in=statuses_filter)
    if assignee_user_id:
        # Join through the MilestoneAssignees table. `.distinct()` because
        # the join can match a milestone row twice if the user appears in
        # multiple assignee rows (the unique constraint prevents this, but
        # belt-and-braces matches the rest of the file's defensive style).
        qs = qs.filter(milestone_assignees__user_id=assignee_user_id).distinct()

    # Order: open work first, then by closest due_date, then most recent.
    # `due_date IS NULL` sorts last via Django's `nulls_last` (Postgres).
    # One row more than the page, to know whether there is another.
    qs = qs.order_by("status", "due_date", "-ts_updated_at", "milestone_id")

    rule = None
    qs = list(qs[offset : offset + limit + 1])
    more = len(qs) > limit
    qs = qs[:limit]
    if ancestor_rule.enabled():  # MIP-1413: read the tasks by their effective status
        rule = ancestor_rule.rule_for_projects({m.project_id for m in qs}, ctx.team_id)
    today = today_for_user_id(ctx.user_id)
    rollups = _rollups(qs, rule, today)
    milestones: list[dict[str, Any]] = []
    for m in qs:
        agg = rollups[m.milestone_id]
        if rule is not None and m.status == "Closed":
            agg["tasks_closed"] = agg[
                "tasks_total"
            ]  # a Closed milestone reads N/N (the progress bar)
        # Prefetched above; `.count()` would be one query per row.
        assignee_ids = [str(a.user_id) for a in m.milestone_assignees.all()]
        milestones.append(
            {
                "milestone_id": m.milestone_id,
                "project_id": m.project_id,
                "project_name": m.project.project_name if m.project_id else None,
                # Grouping folder (MIP-847); null when unfiled.
                "folder_id": m.folder_id,
                "folder_name": m.folder.name if m.folder_id else None,
                # The sprint it is planned in; null when unplanned.
                "sprint_id": m.sprint_id,
                # Backing task (every milestone is mirrored by a task row;
                # None for legacy milestones created before the mirror).
                # Needed to attach a plan NOTE to a milestone — task notes
                # hang off a task_id.
                "task_id": m.task_id,
                # The backing task's display id (MIP-617): what people call the
                # milestone, and a reference the MCP milestone tools accept.
                "display_id": _backing_display_id(m),
                "title": m.title,
                "status": m.status,
                "priority": blank_to_none(m.priority),
                "due_date": m.due_date.isoformat() if m.due_date else None,
                "tasks_total": agg.get("tasks_total", 0) or 0,
                "tasks_closed": agg.get("tasks_closed", 0) or 0,
                "overdue_count": agg.get("overdue", 0) or 0,
                "assignee_count": len(assignee_ids),
                "assignee_ids": assignee_ids,
                # False when the description is empty or only the unmodified
                # template: nobody has written what this milestone is for.
                "has_goal": has_written_body(m.description),
            }
        )

    if milestones:
        head = ", ".join(
            f"{m['title']} ({m['tasks_closed']}/{m['tasks_total']} closed)" for m in milestones[:3]
        )
        summary = f"Found {len(milestones)} milestone(s): {head}" + (
            " …" if len(milestones) > 3 else ""
        )
    else:
        summary = "No milestones in scope."

    custom_status.add_to_milestones(milestones)  # MIP-2494 (flag `AGENT_CUSTOM_STATUS`)
    result: dict[str, Any] = {
        "project_id": int(raw_project_id) if raw_project_id is not None else None,
        "milestones": milestones,
        "folders": _folder_rows(folder_objects),
    }
    if folder_ids == []:
        result["folder_not_found"] = True
        summary = "No such folder. `folders` lists the folders that exist."
    if offset:
        result["offset"] = offset
    if more:
        result["next_offset"] = offset + limit
        summary += " More follow: pass `next_offset` as `offset`."
    result["__summary__"] = summary
    return result


LIST_MILESTONES = Tool(
    name="list_milestones",
    description=(
        "List milestones with per-row task rollups: tasks_total, "
        "tasks_closed, overdue_count, assignee_count, and has_goal (false "
        "when nobody has written the milestone's description: it is empty "
        "or still the unmodified template). Use for 'how many "
        "tasks does each milestone have?', 'show me all milestones', "
        "'what milestones are in project X?'. Pair with "
        "`get_milestone_summary(milestone_id)` for a deeper per-milestone "
        "breakdown (status/priority/effort splits, assignee list). "
        "Counts include subtasks via the same Q-union as the milestone "
        "table view. Each row's task_id is the milestone's BACKING task "
        "(use it e.g. to attach a plan note to the milestone; null on "
        "legacy milestones); display_id is that task's display id (PRJ-123), "
        "the name people use for the milestone. Each row also carries its "
        "folder_id, sprint_id and assignee_ids; `folders` lists the milestone "
        "folders ({folder_id, project_id, name, milestones_open, milestones_total}) "
        "of the projects in scope, for manage_milestone. Scoped to milestones in projects the "
        "current user is a member of."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "project_id": {
                "type": "INTEGER",
                "description": (
                    "Restrict to one project: the id the user gives ('project 3' is 3), "
                    "or one from list_projects for a name. Omit to span all accessible projects."
                ),
            },
            "status": {
                "type": "ARRAY",
                "items": {
                    "type": "STRING",
                    "enum": ["Open", "WIP", "Blocked", "Pending", "Closed", "Rejected", "Deleted"],
                },
                "description": (
                    "Filter milestones by one or more status values (the same "
                    "argument `list_tasks` takes). Omit to include all "
                    "non-tombstone milestones."
                ),
            },
            "statuses": {
                "type": "ARRAY",
                "items": {
                    "type": "STRING",
                    "enum": ["Open", "WIP", "Blocked", "Pending", "Closed", "Rejected", "Deleted"],
                },
                "description": ("Older spelling of `status`; accepted for now. Send `status`."),
            },
            "assignee_id": {
                "type": "STRING",
                "description": (
                    "Filter to milestones where this user is an assignee "
                    "(via the MilestoneAssignees join). Use "
                    "`get_current_user` for the caller's own id, or "
                    "`get_team_members` to resolve a name to a UUID. "
                    "Prefer the dedicated `list_my_milestones` tool when "
                    "the question is about the caller themselves."
                ),
            },
            "assignee_user_id": {
                "type": "STRING",
                "description": (
                    "Older spelling of `assignee_id` (the name `list_tasks` "
                    "uses too); accepted for now. Send `assignee_id`."
                ),
            },
            "folder": {
                "type": "STRING",
                "description": "Only this folder: name (any case) or folder_id.",
            },
            "limit": {
                "type": "INTEGER",
                "description": f"Max (1–{_MAX_LIMIT}). Default 50, {_MAX_LIMIT} with `folder`.",
            },
            "offset": {
                "type": "INTEGER",
                "description": "The previous `next_offset`.",
            },
        },
        "required": [],
    },
    run=_run,
)
