"""`create_task_plan` composite write tool — a whole plan in ONE approval.

Creates a milestone plus its task tree (nesting + blocker dependencies)
— or a batch of tasks under an existing milestone, sub-tasks of an
existing task (`parent_task_id`, the "break this task down from its
comments" flow), or standalone — in a single approval-gated call. This is the tool behind "create a milestone
and tasks based on this chat": without it the model would need one
`create_task` proposal per task, which means one Approve click per task
and no way to express nesting or dependencies at all (`create_task`
cannot set `milestone` / `parent_task_id`).

Semantics mirror the UI paths exactly:
  * Milestone creation goes through `milestone_service.create_milestone`
    (same backing-task invariants as `MilestoneView.post`).
  * Top-level tasks in milestone mode get `parent_task_id` = the
    milestone's backing task AND the `milestone` FK — the same
    double-link `TaskMasterView.post`'s milestone↔parent bridge and the
    demo seeder produce.
  * Sub-tasks (`parent_index`) nest under an earlier task in the batch
    and inherit its milestone FK.
  * Tasks are created in array order, parents first, so the
    `root_task_id` post_save signal resolves each child in O(1).

MIP-1561 (flag `AGENT_PARITY_TOOLS`, default ON since the 2026-11-15 flip): a task may take `status` (default Open; not
Deleted) and `template` (its body, when it has none: `plan_task_bodies`). A blocker still wins over
an active status, as it does in the app: an Open, WIP or Pending task with an open blocker is
Blocked once the plan's edges exist, a Closed one stays Closed (`task_blocking`).

Everything runs inside one transaction: any failure rolls the whole
plan back — the user approved a specific plan, so a partially-created
one is worse than a clean error the model can retry.

Intra-batch references are by 0-based array index (`parent_index`,
`blocked_by_indexes`) because the real task_ids don't exist until
execution. Validation is all-up-front and names the offending index so
the model can self-correct after a rejection or error.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from django.db import transaction

from apis.request_id import log_failure
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.search_engine.agent.acl import task_acl_user_ids
from origin.search_engine.agent.chip_syntax import CHIP_SYNTAX_HINT
from origin.search_engine.agent.parity import followups_on, ignore_unless_parity, parity_on
from origin.search_engine.agent.tools import custom_status, shared_write
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.blocknote_md import task_body_blocks
from origin.search_engine.agent.tools.body_limits import check_body_sizes
from origin.search_engine.agent.tools.body_mentions import notify_task_body_mentions
from origin.search_engine.agent.tools.entity_chips import chip_resolver
from origin.search_engine.agent.tools.field_limits import (
    MILESTONE_TITLE_MAX,
    TASK_TITLE_MAX,
    too_long_message,
)
from origin.search_engine.agent.tools.plan_task_bodies import fill_plan_task_bodies
from origin.search_engine.agent.tools.project_field_rules import PLAN_ADVICE, plan_refusals
from origin.search_engine.agent.tools.project_gone import task_is_gone
from origin.search_engine.agent.tools.task_enums import (
    EFFORT_ENUM,
    PRIORITY_ENUM,
    VALID_EFFORTS,
    VALID_PRIORITIES,
    VALID_STATUSES,
)
from origin.search_engine.agent.tools.task_parent import require_readable_parent
from origin.search_engine.agent.tools.task_people import (
    not_in_project_hint,
    several_assignees_result,
)
from origin.search_engine.agent.tools.task_tags import resolve_tags
from origin.search_engine.quota import (
    TASK_CREATE_KEY,
    check_remaining_monthly,
    increment_usage,
)
from origin.services import related_decisions
from origin.services.archive import archived_refusal
from origin.services.hidden_scope import project_hidden_from
from origin.services.milestone_service import (
    create_milestone,
    ensure_backing_task,
    ordered_people,
)
from origin.services.task_cache import invalidate_project_tasks_cache
from origin.services.task_card_post import post_milestone_created_card, post_task_created_card
from origin.services.task_organize_suggestions import (
    no_dependencies_suggestion,
    suggestions_for_new_plan,
    tidy_hints,
)
from origin.views.utils.scope_guards import is_project_member, is_team_member

# Hard cap on tasks per plan. Keeps the single function-call emission
# well under model output limits and the approval card reviewable; the
# system prompt tells the model to split larger plans.
_MAX_PLAN_TASKS = 20


def _parse_date(raw: Any, where: str, errors: list[str]) -> date | None:
    if raw in (None, ""):
        return None
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        errors.append(f"{where}: invalid ISO date {raw!r} (expected YYYY-MM-DD).")
        return None


def _check_enum(raw: Any, valid: set[str], where: str, field: str, errors: list[str]):
    if raw is None or raw == "":
        return None
    if raw not in valid:
        errors.append(f"{where}: `{field}` must be one of {sorted(valid)} (got {raw!r}).")
        return None
    return raw


def _check_title_length(raw: Any, where: str, limit: int, errors: list[str]) -> None:
    """A title the column cannot hold fails the whole plan as an item of its validation list,
    with the same words as everywhere else, instead of "Failed to create the plan (ref ...)"."""
    title = str(raw).strip()
    if len(title) > limit:
        errors.append(
            f"{where}: "
            + too_long_message(
                len(title), "title", limit, nothing="Nothing was created.", body="content_text"
            )
        )


def _check_status(raw: Any, where: str, errors: list[str]) -> None:
    """A plan task's starting status (MIP-1561): one the app has, Deleted refused."""
    if raw in (None, ""):
        return
    if raw == "Deleted":
        errors.append(
            f"{where}: a task is not created as Deleted (use `update_task` with status Deleted)."
        )
    elif raw not in VALID_STATUSES:
        errors.append(f"{where}: `status` must be one of {sorted(VALID_STATUSES)} (got {raw!r}).")


def _blank_body(spec: Any) -> bool:
    body = spec.get("content_markdown") if isinstance(spec, dict) else None
    return body is None or (isinstance(body, str) and not body.strip())


def _find_dependency_cycle(edges_by_node: dict[int, list[int]]) -> list[int] | None:
    """DFS over blocked→blocker edges; returns one cycle path or None."""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = dict.fromkeys(edges_by_node, WHITE)
    stack_path: list[int] = []

    def visit(node: int) -> list[int] | None:
        color[node] = GRAY
        stack_path.append(node)
        for nxt in edges_by_node.get(node, []):
            if color.get(nxt, WHITE) == GRAY:
                return stack_path[stack_path.index(nxt) :] + [nxt]
            if color.get(nxt, WHITE) == WHITE:
                found = visit(nxt)
                if found:
                    return found
        stack_path.pop()
        color[node] = BLACK
        return None

    for start in edges_by_node:
        if color[start] == WHITE:
            found = visit(start)
            if found:
                return found
    return None


def _task_assignee(spec: dict[str, Any], default: str | None, inherited: str | None) -> str | None:
    """The task's own assignee, else the plan default, else the new
    milestone's sole assignee (MIP-823)."""
    own = spec.get("assignee_id")
    if own and own != "null":
        return str(own)
    return default or inherited


def _assignee_errors(assignee_ids: set[str], project_acl: set[str], ctx: ToolContext) -> list[str]:
    """Problems with the plan's referenced users, on the SAME terms as
    `create_task` / `assign_task`: an active teammate OR someone already on
    the project (a guest collaborator holds a project row and no team row).
    Both sets are scoped to this team, so another tenant's UUID is refused."""
    errors: list[str] = []
    valid: set[str] = set()
    for raw in sorted(assignee_ids):
        try:
            valid.add(str(uuid.UUID(raw)))
        except ValueError:
            errors.append(f"assignee {raw!r} is not a user id. Use get_team_members for valid ids.")
    assignable = {uid for uid in valid if uid in project_acl or is_team_member(ctx.team_id, uid)}
    for missing in sorted(valid - assignable):
        errors.append(
            f"assignee {missing!r} is not an active member of this team, and is not "
            "on this project. Use get_team_members or list_project_members to find "
            "valid user ids."
        )
    live = {str(u.id): u for u in CustomUser.objects.filter(id__in=list(assignable))}
    for uid in sorted(assignable):
        user = live.get(uid)
        if user is None:
            errors.append(f"assignee {uid!r} not found.")
        elif user.is_deleted:
            errors.append(f"assignee {uid!r} account has been deleted.")
    return errors


def _plan_bodies(args: dict[str, Any]) -> list[tuple[str, Any]]:
    """Every markdown body in the plan, as `(field path, text)`."""
    bodies: list[tuple[str, Any]] = []
    milestone = args.get("milestone")
    if isinstance(milestone, dict):
        bodies.append(("milestone.description_markdown", milestone.get("description_markdown")))
    tasks = args.get("tasks")
    if isinstance(tasks, list):
        for i, spec in enumerate(tasks):
            if isinstance(spec, dict):
                bodies.append((f"tasks[{i}].content_markdown", spec.get("content_markdown")))
    return bodies


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    args = ignore_unless_parity(args, (), rows=("tasks", PARITY_ROW_PROPERTIES))
    parity = parity_on()
    check_body_sizes(_plan_bodies(args))
    # ---- project + ACL (same layering as create_task) ----
    raw_project_id = args.get("project_id")
    try:
        project_id = int(raw_project_id)
    except (TypeError, ValueError):
        raise ToolError(f"`project_id` must be an integer (got {raw_project_id!r}).")

    try:
        project = ProjectMaster.objects.get(project_id=project_id, is_deleted=False)
    except ProjectMaster.DoesNotExist:
        raise ToolError(f"Project {project_id} not found.")

    if str(getattr(project, "team_id", "") or "") != ctx.team_id:
        raise shared_write.other_team_project(project, ctx)

    if project_hidden_from(project, ctx.user_id):
        # A hidden project reads as a missing one to a non-member (MIP-1947).
        raise ToolForbidden(f"Project {project_id} not found.")

    allowed = task_acl_user_ids(project_id=project_id, assignee_id=None, reporter_id=None)
    if ctx.user_id not in allowed:
        raise ToolForbidden(f"Not authorized to create tasks in project {project_id}.")
    if why := archived_refusal(project, ctx.user_id):  # MIP-1852
        raise ToolError(f"{why} Nothing was created.")

    # A task proposed without a body gets the project's template (MIP-1510): the same text the
    # approval card showed. After the size check and the ACL gate, on a copy.
    # (`own_args` keeps what the model sent: after the fill every task has a body, and "a template AND
    # a body" is judged on what it wrote.)
    own_args = args
    args = fill_plan_task_bodies(args, project)

    # ---- attach-mode resolution (new milestone XOR existing milestone
    # XOR sub-tasks of an existing task XOR standalone) ----
    milestone_spec = args.get("milestone")
    raw_existing_id = args.get("existing_milestone_id")
    raw_parent_task_id = args.get("parent_task_id")
    modes_given = sum(x is not None for x in (milestone_spec, raw_existing_id, raw_parent_task_id))
    if modes_given > 1:
        raise ToolError(
            "Pass at most ONE of `milestone` (create new), `existing_milestone_id`, "
            "or `parent_task_id` (sub-tasks of an existing task)."
        )

    parent_task: TaskMaster | None = None
    if raw_parent_task_id is not None:
        try:
            parent_id = int(raw_parent_task_id)
        except (TypeError, ValueError):
            raise ToolError(f"`parent_task_id` must be an integer (got {raw_parent_task_id!r}).")
        # The same read rule as `create_task`, before anything about the task is said.
        require_readable_parent(parent_id, ctx)
        try:
            parent_task = TaskMaster.objects.select_related("project").get(task_id=parent_id)
        except TaskMaster.DoesNotExist:
            raise ToolError(f"Task {parent_id} not found.")
        if str(getattr(parent_task, "team_id", "") or "") != ctx.team_id:
            raise shared_write.other_team_task(parent_task, ctx)
        if task_is_gone(parent_task):
            # MIP-1621: a deleted task or a task of a soft-deleted project is a missing parent.
            raise ToolError(f"Task {parent_id} not found.")
        if parent_task.is_deleted:
            raise ToolError(f"Task {parent_id} has been deleted.")
        if parent_task.project_id != project_id:
            raise ToolError(
                f"Task {parent_id} belongs to project {parent_task.project_id}, not {project_id}."
            )

    existing_milestone: MilestoneMaster | None = None
    if raw_existing_id is not None:
        try:
            existing_id = int(raw_existing_id)
        except (TypeError, ValueError):
            raise ToolError(
                f"`existing_milestone_id` must be an integer (got {raw_existing_id!r})."
            )
        try:
            existing_milestone = MilestoneMaster.objects.select_related("task").get(
                milestone_id=existing_id, is_deleted=False
            )
        except MilestoneMaster.DoesNotExist:
            raise ToolError(f"Milestone {existing_id} not found.")
        if str(getattr(existing_milestone, "team_id", "") or "") != ctx.team_id:
            # The words of a missing one (MIP-1531).
            raise ToolForbidden(f"Milestone {existing_id} not found.")
        if existing_milestone.project_id != project_id:
            if not is_project_member(existing_milestone.project_id, ctx.user_id, live_only=True):
                raise ToolForbidden(f"Milestone {existing_id} not found.")
            raise ToolError(
                f"Milestone {existing_id} belongs to project "
                f"{existing_milestone.project_id}, not {project_id}."
            )

    # ---- validate the whole plan up-front, collecting every problem ----
    errors: list[str] = []
    milestone_tags: list[dict[str, str]] = []

    if milestone_spec is not None:
        if not isinstance(milestone_spec, dict):
            raise ToolError("`milestone` must be an object.")
        if not (milestone_spec.get("title") or "").strip():
            errors.append("milestone: `title` is required.")
        else:
            _check_title_length(milestone_spec["title"], "milestone", MILESTONE_TITLE_MAX, errors)
        _check_enum(
            milestone_spec.get("priority"), VALID_PRIORITIES, "milestone", "priority", errors
        )
        _check_enum(
            milestone_spec.get("effort_level"), VALID_EFFORTS, "milestone", "effort_level", errors
        )
        _parse_date(milestone_spec.get("start_date"), "milestone.start_date", errors)
        _parse_date(milestone_spec.get("due_date"), "milestone.due_date", errors)
        # MIP-780: same catalogue lookup + unknown-name refusal as a task's
        # tags. `create_milestone` mirrors them onto the backing task.
        if milestone_spec.get("tags") is not None:
            try:
                milestone_tags = resolve_tags(
                    milestone_spec["tags"], project_id, where="milestone.tags"
                )
            except ToolError as e:
                errors.append(str(e))

    tasks = args.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ToolError("`tasks` must be a non-empty array.")
    if len(tasks) > _MAX_PLAN_TASKS:
        raise ToolError(
            f"Too many tasks: {len(tasks)} (max {_MAX_PLAN_TASKS} per plan). "
            "Split the plan and tell the user."
        )

    # Collect every referenced user id for one batched membership check.
    assignee_ids: set[str] = set()
    # A milestone has one assignee, the first sent (MIP-4385). Only they are checked here:
    # the others become Collaborators or are left off and named, never refused.
    milestone_people = ordered_people((milestone_spec or {}).get("assignee_ids"))
    assignee_ids.update(milestone_people[:1])
    # MIP-823: a plan-wide default. "null" is what a model sends for "none".
    default_assignee = args.get("default_assignee_id")
    default_assignee = (
        str(default_assignee) if default_assignee and default_assignee != "null" else None
    )
    if default_assignee:
        assignee_ids.add(default_assignee)
    # Tasks inherit the new milestone's assignee. Only a milestone created BY
    # this plan lends them: attaching to an existing one must not silently
    # hand its owner new work.
    milestone_default = milestone_people[0] if milestone_people else None

    own_tasks = own_args.get("tasks") if isinstance(own_args.get("tasks"), list) else []
    edges_by_node: dict[int, list[int]] = {i: [] for i in range(len(tasks))}
    # Each task's stored tags, resolved against the project's catalogue
    # (MIP-707). An unknown name is a validation error like any other.
    tags_by_index: dict[int, list[dict[str, str]]] = {}
    for i, spec in enumerate(tasks):
        where = f"tasks[{i}]"
        if not isinstance(spec, dict):
            errors.append(f"{where}: must be an object.")
            continue
        if not (spec.get("title") or "").strip():
            errors.append(f"{where}: `title` is required.")
        else:
            _check_title_length(spec["title"], where, TASK_TITLE_MAX, errors)
        _check_enum(spec.get("priority"), VALID_PRIORITIES, where, "priority", errors)
        _check_enum(spec.get("effort_level"), VALID_EFFORTS, where, "effort_level", errors)
        if parity:
            _check_status(spec.get("status"), where, errors)
            if spec.get("template") not in (None, "") and not _blank_body(own_tasks[i]):
                errors.append(
                    f"{where}: send `content_markdown` or `template`, not both: the template "
                    "IS the body."
                )
        _parse_date(spec.get("start_date"), f"{where}.start_date", errors)
        _parse_date(spec.get("due_date"), f"{where}.due_date", errors)
        if spec.get("assignee_id"):
            assignee_ids.add(str(spec["assignee_id"]))
        if spec.get("tags") is not None:
            try:
                tags_by_index[i] = resolve_tags(spec["tags"], project_id, where=f"{where}.tags")
            except ToolError as e:
                errors.append(str(e))

        parent_index = spec.get("parent_index")
        if parent_index is not None:
            try:
                parent_index = int(parent_index)
            except (TypeError, ValueError):
                errors.append(f"{where}: `parent_index` must be an integer.")
                parent_index = None
        if parent_index is not None:
            if not (0 <= parent_index < i):
                errors.append(
                    f"{where}: `parent_index` must reference an EARLIER task "
                    f"(0..{i - 1}), got {parent_index}. Order parents before children."
                )
            elif (
                isinstance(tasks[parent_index], dict)
                and tasks[parent_index].get("parent_index") is not None
            ):
                errors.append(
                    f"{where}: parent tasks[{parent_index}] is itself a sub-task — "
                    "only one level of nesting below top-level tasks is supported."
                )

        seen_blockers: set[int] = set()
        for raw_b in spec.get("blocked_by_indexes") or []:
            try:
                b = int(raw_b)
            except (TypeError, ValueError):
                errors.append(f"{where}: `blocked_by_indexes` entries must be integers.")
                continue
            if not (0 <= b < len(tasks)):
                errors.append(
                    f"{where}: `blocked_by_indexes` entry {b} is out of range "
                    f"(0..{len(tasks) - 1})."
                )
                continue
            if b == i:
                errors.append(f"{where}: a task cannot be blocked by itself.")
                continue
            if b in seen_blockers:
                continue
            seen_blockers.add(b)
            edges_by_node[i].append(b)

    cycle = _find_dependency_cycle(edges_by_node)
    if cycle:
        errors.append("dependency cycle: " + " -> ".join(str(n) for n in cycle))

    if assignee_ids:
        errors.extend(_assignee_errors(assignee_ids, allowed, ctx))

    # MIP-1589 (flag `AGENT_PARITY_FOLLOWUPS`): the project's required fields, row by row, the way the app's
    # form holds each task it creates; with the other errors, in the one atomic refusal.
    refused_by_rules = followups_on() and plan_refusals(project, args)
    if refused_by_rules:
        errors.extend(refused_by_rules)

    if errors:
        advice = ["\n" + PLAN_ADVICE] if refused_by_rules else []
        raise ToolError("Plan validation failed:\n- " + "\n- ".join(errors[:25]) + "".join(advice))

    # Tier quota: the plan mints len(tasks) rows — plus one backing
    # task when it creates a NEW milestone — in a single approval, so
    # check the whole batch up front (a plan must not blow past the
    # monthly cap one approval at a time). `ensure_backing_task` on an
    # EXISTING milestone can lazily mint one extra row; that edge is
    # left uncharged.
    n_creates = len(tasks) + (1 if milestone_spec is not None else 0)
    allowed, used, task_limit = check_remaining_monthly(ctx.user_id, TASK_CREATE_KEY, n=n_creates)
    if not allowed:
        remaining = max(0, (task_limit or 0) - used)
        raise ToolError(
            f"This plan would create {n_creates} tasks, but only {remaining} of "
            f"your {task_limit} monthly task creations remain. Upgrade your "
            "plan, or split the plan into a smaller one."
        )

    # One resolver for the whole plan, so a task named in every body is
    # read once (MIP-708).
    chips = chip_resolver(team_id=ctx.team_id, user_id=ctx.user_id)

    # What became of several people sent as the milestone's assignees.
    report: dict[str, Any] = {}

    # ---- execute: all-or-nothing ----
    try:
        with transaction.atomic():
            milestone: MilestoneMaster | None = None
            if milestone_spec is not None:
                milestone = create_milestone(
                    project,
                    reporter_id=ctx.user_id,
                    title=milestone_spec["title"].strip(),
                    description_blocks=task_body_blocks(
                        milestone_spec.get("description_markdown") or "",
                        entity_chip_resolver=chips,
                    ),
                    priority=milestone_spec.get("priority") or None,
                    effort_level=milestone_spec.get("effort_level") or None,
                    start_date=milestone_spec.get("start_date") or None,
                    due_date=milestone_spec.get("due_date") or None,
                    assignee_ids=milestone_people,
                    tags=milestone_tags or None,
                    report=report,
                )
            elif existing_milestone is not None:
                milestone = existing_milestone
                ensure_backing_task(milestone)

            if parent_task is not None:
                # Sub-tasks of an existing task: nest under it and
                # inherit its milestone/sprint (same semantics a
                # UI-created sub-task gets).
                anchor_parent_id = parent_task.task_id
                anchor_milestone = parent_task.milestone
                sprint_id = parent_task.sprint_id
            else:
                anchor_parent_id = milestone.task_id if milestone is not None else None
                anchor_milestone = milestone
                sprint_id = milestone.sprint_id if milestone is not None else None

            left_out: list[dict[str, Any]] = []  # `custom_status` names not applied (MIP-2494)
            created: list[TaskMaster] = []
            for i, spec in enumerate(tasks):
                parent_index = spec.get("parent_index")
                if parent_index is not None:
                    parent = created[int(parent_index)]
                    parent_task_id = parent.task_id
                    task_milestone = parent.milestone
                else:
                    parent_task_id = anchor_parent_id
                    task_milestone = anchor_milestone
                choice = custom_status.choose(
                    project,
                    custom_status.requested(spec),
                    requested_status=spec.get("status") if parity else None,
                )
                if choice.suggestion:
                    left_out.append({**choice.suggestion, "index": i})
                created.append(
                    TaskMaster.objects.create(
                        team_id=ctx.team_id,
                        project=project,
                        milestone=task_milestone,
                        sprint_id=sprint_id,
                        reporter_id=ctx.user_id,
                        assignee_id=_task_assignee(spec, default_assignee, milestone_default),
                        title=spec["title"].strip(),
                        content=task_body_blocks(
                            spec.get("content_markdown") or "", entity_chip_resolver=chips
                        ),
                        status=choice.status
                        or ((spec.get("status") or "Open") if parity else "Open"),
                        custom_status=choice.resolve_row(),
                        priority=spec.get("priority") or None,
                        effort_level=spec.get("effort_level") or None,
                        start_date=spec.get("start_date") or None,
                        due_date=spec.get("due_date") or None,
                        parent_task_id=parent_task_id,
                        tags=tags_by_index.get(i) or None,
                    )
                )

            dependencies = [
                TaskDependency(
                    blocker_task_id=created[b].task_id,
                    blocked_task_id=created[i].task_id,
                    team_id=ctx.team_id,
                    created_by_id=ctx.user_id,
                )
                for i, blockers in edges_by_node.items()
                for b in blockers
            ]
            if dependencies:
                TaskDependency.objects.bulk_create(dependencies, ignore_conflicts=True)
                # bulk_create bypasses post_save, so the dependency
                # signals never fire — apply the auto-"Blocked" rule
                # explicitly for every task that received a blocker.
                from origin.services.task_blocking import sync_blocked_status  # noqa: PLC0415

                sync_blocked_status({d.blocked_task_id for d in dependencies})
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001 — surface as ToolError for the model
        # The model and the MCP caller read this; the database error
        # goes to the log with a reference (MIP-622).
        ref = log_failure("create_task_plan tool failed", e)
        raise ToolError(f"Failed to create the plan (nothing was created) (ref {ref}).")

    # Charge after commit — the whole batch, including a new
    # milestone's backing task.
    increment_usage(
        ctx.user_id,
        TASK_CREATE_KEY,
        amount=len(created) + (1 if milestone_spec is not None else 0),
    )

    # The backing task (and every plan task) is a new row in the project
    # task table — drop the cached listing after commit.
    invalidate_project_tasks_cache(ctx.team_id, project_id)

    # `@` chips in the bodies ping their people (MIP-708). A new
    # milestone's description lives on its backing task.
    if milestone_spec is not None and milestone is not None and milestone.task_id:
        backing = (
            TaskMaster.objects.select_related("project").filter(task_id=milestone.task_id).first()
        )
        if backing is not None:
            notify_task_body_mentions(backing, actor_id=ctx.user_id)
    # The project chat's "created" cards, as the app's create endpoints post them: the milestone's
    # first, then each task in plan order (MIP-1450).
    if milestone_spec is not None and milestone is not None:
        post_milestone_created_card(milestone, actor_id=ctx.user_id)
    for task in created:
        notify_task_body_mentions(task, actor_id=ctx.user_id)
        post_task_created_card(task, actor_id=ctx.user_id)

    milestone_out = None
    if milestone is not None:
        milestone_out = {
            "milestone_id": milestone.milestone_id,
            "task_id": milestone.task_id,
            "display_id": milestone.task.display_id if milestone.task_id else None,
            "title": milestone.title,
            "tags": [tag["tagName"] for tag in milestone_tags],
        }

    # What the rows hold now: a blocker moves an Open, WIP or Pending task to Blocked after it is
    # made (`sync_blocked_status`), and a status the plan asked for is only worth reporting as it
    # ended up.
    statuses = (
        dict(
            TaskMaster.objects.filter(task_id__in=[t.task_id for t in created]).values_list(
                "task_id", "status"
            )
        )
        if parity
        else {}
    )
    tasks_out = [
        {
            "index": i,
            "task_id": t.task_id,
            "display_id": t.display_id,
            "title": t.title,
            "parent_task_id": t.parent_task_id,
            "tags": [tag["tagName"] for tag in tags_by_index.get(i) or []],
            "assignee_id": str(t.assignee_id) if t.assignee_id else None,
            **({"status": statuses.get(t.task_id)} if parity else {}),
        }
        for i, t in enumerate(created)
    ]

    parent_out = None
    if parent_task is not None:
        parent_out = {
            "task_id": parent_task.task_id,
            "display_id": parent_task.display_id,
            "title": parent_task.title,
        }

    n_deps = len(dependencies)
    if milestone_spec is not None:
        summary = f'Created milestone "{milestone.title}" with {len(created)} task(s)' + (
            f", {n_deps} dependency(ies)" if n_deps else ""
        )
    elif parent_task is not None:
        summary = f"Created {len(created)} sub-task(s) under {parent_task.display_id}" + (
            f", {n_deps} dependency(ies)" if n_deps else ""
        )
    else:
        target = f' in milestone "{milestone.title}"' if milestone is not None else ""
        summary = f"Created {len(created)} task(s){target}" + (
            f", {n_deps} dependency(ies)" if n_deps else ""
        )

    result = {
        "milestone": milestone_out,
        "parent_task": parent_out,
        "project_id": project_id,
        "project_name": project.project_name,
        "tasks": tasks_out,
        "dependencies_created": n_deps,
        "__summary__": summary,
    }
    # MIP-2015: on the public MCP surface, a batch that is neither a new milestone's tree nor the
    # sub-tasks of one task leaves its top-level tasks with no parent task. The plan is written; this
    # is one hint for the whole batch (what was probably forgotten), never a refusal. The bodies are
    # what the model wrote (`own_tasks`), not the template text `fill_plan_task_bodies` added.
    suggestions: list[dict[str, Any]] = []
    duplicates: list[int] = []
    # MIP-4096: a likely duplicate of the new milestone or of any new task, wherever it hangs.
    if ctx.surface == "mcp":
        try:
            new_items = [(t.task_id, t.display_id, t.title) for t in created]
            new_milestone_task_id = None
            if milestone_spec is not None:
                new_milestone_task_id = milestone.task_id
                new_items.insert(0, (milestone.task_id, "the new milestone", milestone.title))
            suggestions, duplicates = tidy_hints(
                project_id=project_id,
                team_id=ctx.team_id,
                user_id=ctx.user_id,
                new_items=new_items,
                under_task_ids=[
                    parent_task.task_id if parent_task is not None else None,
                    milestone.task_id if milestone is not None else None,
                ],
                new_milestone_task_id=new_milestone_task_id,
            )
        except Exception as e:  # noqa: BLE001 — the plan exists; the hint is best effort
            log_failure("create_task_plan duplicate check failed", e)
    if ctx.surface == "mcp" and milestone_spec is None and parent_task is None:
        parentless = [
            (
                t.task_id,
                t.title,
                str((own_tasks[i] if i < len(own_tasks) else {}).get("content_markdown") or ""),
            )
            for i, (t, spec) in enumerate(zip(created, tasks))
            if spec.get("parent_index") is None
        ]
        try:
            suggestions.extend(
                suggestions_for_new_plan(
                    project_id=project_id,
                    team_id=ctx.team_id,
                    parentless=parentless,
                    all_task_ids=[t.task_id for t in created],
                    in_milestone=existing_milestone is not None,
                    exclude_task_ids=duplicates,
                )
            )
        except Exception as e:  # noqa: BLE001 — the plan exists; the hint is best effort
            log_failure("create_task_plan suggestions failed", e)
    # MIP-2367: 3+ tasks and not one dependency between them (a milestone's tree too): one more hint.
    if ctx.surface == "mcp" and (hint := no_dependencies_suggestion(len(created), n_deps)):
        suggestions.append(hint)
    custom_status.add_to_tasks(tasks_out)
    suggestions.extend(left_out)
    people = [t.assignee_id for t in created] + milestone_people[:1]
    if outside := not_in_project_hint(project, people, ctx):
        suggestions.append(outside)
    if ctx.surface == "mcp":
        try:
            if found := related_decisions.suggestion(
                team_id=ctx.team_id,
                user_id=ctx.user_id,
                items=[
                    (
                        t.title,
                        str(
                            (own_tasks[i] if i < len(own_tasks) else {}).get("content_markdown")
                            or ""
                        ),
                    )
                    for i, t in enumerate(created)
                ],
            ):
                suggestions.append(found)
        except Exception as e:  # noqa: BLE001
            log_failure("create_task_plan decisions failed", e)
    if suggestions:
        result["suggestions"] = suggestions
    if several := several_assignees_result(project, report.get("assignees"), ctx):
        result.update(several)
        result["__summary__"] += f". {several['assignee_note']}"
    return result


_TASK_ITEM_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "title": {"type": "STRING", "description": "Short task title (1 line)."},
        "content_markdown": {
            "type": "STRING",
            "description": (
                "The task's body in markdown: write a short real one for EVERY "
                "task (what to do, why, acceptance criteria), never a copy of "
                "the title. Follow the house task "
                "template: '### 🧾 Summary', '### 🪜 Motivation', "
                "'### ✅ Acceptance criteria' (bulleted). For bug-type tasks "
                "use '### 🐞 Summary', '### 🔁 Steps to reproduce', "
                "'### 🎯 Expected behavior', '### 💥 Actual behavior'. "
                "Keep it under ~150 words." + CHIP_SYNTAX_HINT
            ),
        },
        "priority": {
            "type": "STRING",
            "enum": PRIORITY_ENUM,
            "description": "Optional priority.",
        },
        "effort_level": {
            "type": "STRING",
            "enum": EFFORT_ENUM,
            "description": "Optional effort estimate.",
        },
        "start_date": {"type": "STRING", "description": "Optional ISO date (YYYY-MM-DD)."},
        "due_date": {"type": "STRING", "description": "Optional ISO date (YYYY-MM-DD)."},
        "assignee_id": {
            "type": "STRING",
            "description": (
                "Optional assignee user UUID from get_team_members / "
                "list_project_members. Omit to use default_assignee_id, "
                "else the new milestone's assignee, else unassigned."
            ),
        },
        "tags": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
            "description": (
                "Optional tag names from list_project_tags (the project's "
                "catalogue) — only tags that genuinely describe this task. "
                "An unknown name fails the plan. Omit when none fits."
            ),
        },
        "parent_index": {
            "type": "INTEGER",
            "description": (
                "Optional 0-based index of an EARLIER task in this array to "
                "nest under as a sub-task. The parent must be a top-level "
                "task (one nesting level). Order parents before children."
            ),
        },
        "blocked_by_indexes": {
            "type": "ARRAY",
            "items": {"type": "INTEGER"},
            "description": (
                "Optional 0-based indexes of tasks in this array that must "
                "finish before this one can start (blocker -> blocked edges)."
            ),
        },
    },
    "required": ["title"],
}

#: What `AGENT_PARITY_TOOLS` adds to each task of a plan (`tool_flag_params`): the starting status
#: and a body template. The tool reads them only while the flag is on.
PARITY_ROW_PROPERTIES: dict[str, dict[str, Any]] = {
    "status": {
        "type": "STRING",
        "enum": ["Open", "WIP", "Blocked", "Pending", "Closed", "Rejected"],
        "description": "Optional starting status. Default Open.",
    },
    "template": {
        "type": "STRING",
        "description": (
            "Optional body template when no content_markdown: default, bug, spike, milestone, "
            "or a project template's name."
        ),
    },
}

#: The sentence the flag adds to the description (`tool_flag_text`).
DESCRIPTION_ADDITION = " A task may also take `status` and `template` (as create_task)."

CREATE_TASK_PLAN = Tool(
    name="create_task_plan",
    description=(
        "Create a whole work plan in ONE approval: a new milestone plus its "
        "tasks/sub-tasks with dependencies — or a batch of tasks attached to "
        "an existing milestone (existing_milestone_id), nested as SUB-TASKS "
        "of an existing task (parent_task_id — e.g. 'break this task into "
        "sub-tasks based on its comments'), or standalone in a project. "
        "REQUIRES USER APPROVAL. Use this whenever the user asks to create a "
        "milestone with tasks, break a discussion/chat/task into tasks, or "
        "add MULTIPLE related tasks — NEVER a series of create_task calls. "
        "Give EVERY task its own short content_markdown (what to do, why, "
        "acceptance criteria), never just the title. Max "
        f"{_MAX_PLAN_TASKS} tasks; reference other tasks in the batch by "
        "array index (parent_index, blocked_by_indexes)."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "project_id": {
                "type": "INTEGER",
                "description": (
                    "Numeric project id the plan belongs to. Resolve via "
                    "list_projects first; if ambiguous, ASK the user which "
                    "project before proposing."
                ),
            },
            "milestone": {
                "type": "OBJECT",
                "description": (
                    "Optional NEW milestone to create; every top-level task "
                    "in `tasks` is attached to it. Mutually exclusive with "
                    "existing_milestone_id. Omit both for standalone tasks."
                ),
                "properties": {
                    "title": {"type": "STRING", "description": "Milestone title."},
                    "description_markdown": {
                        "type": "STRING",
                        "description": (
                            "Optional milestone body in markdown following "
                            "the house milestone template: '### 🎯 Goal', "
                            "'### ✅ Success criteria' (bulleted), "
                            "'### 📦 In scope', '### 🚫 Out of scope', "
                            "'### ⚠️ Risks & dependencies', and "
                            "'### 🧭 Order of work': the first task, numbered "
                            "steps, which tasks can run in parallel, the gates "
                            "(what must finish before what), when each parent "
                            "task closes, and the critical path. Edges say what "
                            "blocks what, not where to begin: write this "
                            "whenever the plan has dependencies."
                        ),
                    },
                    "priority": {"type": "STRING", "enum": PRIORITY_ENUM},
                    "effort_level": {"type": "STRING", "enum": EFFORT_ENUM},
                    "start_date": {
                        "type": "STRING",
                        "description": "Optional ISO date (YYYY-MM-DD).",
                    },
                    "due_date": {
                        "type": "STRING",
                        "description": "Optional ISO date (YYYY-MM-DD).",
                    },
                    "assignee_ids": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                        "description": (
                            "Optional: the milestone's ONE assignee, as a list of one user "
                            "UUID. Every plan task that has no assignee_id of its own is "
                            "assigned to that person too. Send no second person: one sent "
                            "is made a Collaborator instead."
                        ),
                    },
                    "tags": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                        "description": (
                            "Optional tag names from list_project_tags (the project's "
                            "catalogue) for the milestone. An unknown name fails the "
                            "plan. Omit when none fits."
                        ),
                    },
                },
                "required": ["title"],
            },
            "existing_milestone_id": {
                "type": "INTEGER",
                "description": (
                    "Optional: attach all top-level tasks to this EXISTING "
                    "milestone instead of creating one (resolve via "
                    "list_milestones)."
                ),
            },
            "parent_task_id": {
                "type": "INTEGER",
                "description": (
                    "Optional: create every top-level task in the batch as a "
                    "SUB-TASK of this existing task ('break this task down "
                    "into sub-tasks'). They inherit its milestone and "
                    "sprint. Mutually exclusive with milestone / "
                    "existing_milestone_id. Use fetch_task first to read "
                    "the task and its comments."
                ),
            },
            "default_assignee_id": {
                "type": "STRING",
                "description": (
                    "Optional assignee user UUID for every task in the plan "
                    "that sets no assignee_id of its own (get_team_members / "
                    "list_project_members). Wins over the new milestone's "
                    "assignee. Omit to leave them unassigned."
                ),
            },
            "tasks": {
                "type": "ARRAY",
                "items": _TASK_ITEM_SCHEMA,
                "description": (
                    f"1-{_MAX_PLAN_TASKS} tasks, parents ordered before their sub-tasks."
                ),
            },
        },
        "required": ["project_id", "tasks"],
    },
    run=_run,
    requires_approval=True,
)
