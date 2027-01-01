"""`assign_task` write tool — set or clear a task's assignee.

A dedicated tool (rather than reusing `update_task`) so:
  (a) the approval card shows "assign_task" with a clear
      assignee_username, not a raw UUID buried in update_task args;
  (b) the model has an unambiguous primitive for "assign this to me /
      to John / unassign" without having to compose a partial update.

ACL contract (three layers):
  1. Tenant guard: task.team_id must equal ctx.team_id.
  2. Editor guard: ctx.user_id must be in task_acl_user_ids(…) — the
     same set that `fetch_task` and `update_task` enforce.  A user who
     cannot read a task cannot assign it.
  3. Assignee guard: when assigning to another user, that user must be
     an active member of ctx.team_id OR already able to see the task
     (in the same `task_acl_user_ids` set as layer 2). Either way the
     candidate set is bounded by this tenant, so the LLM cannot assign
     to an arbitrary UUID that happens to be valid in another one.

     The second half of that "or" is what a shared project needs: an
     external collaborator holds a `ProjectMembers` row and no
     `TeamMembers` row — that absence IS the guest model — so a
     membership-only rule refused the very people the project was shared
     with, while still listing them in `list_project_members`. The first
     half stays because a task need not belong to a project at all, and
     its ACL is then just {assignee, reporter}.

A milestone's own task row (MIP-2557): its people are `MilestoneAssignees`, and the row's
`assignee_id` is only a mirror `sync_backing_task` rewrites, so writing the row alone was undone
by the next milestone edit. The assignment goes through the milestone instead, as
`manage_milestone` writes it: the one person REPLACES the milestone's assignees (none clears
them), and the result says whom that took off. Like every other milestone write it needs the
caller to be on the milestone's project.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction

from apis.request_id import log_failure
from origin.models.common.user_models import CustomUser
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.acl import task_acl_user_ids
from origin.search_engine.agent.tools import task_access
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.project_gone import task_is_gone
from origin.search_engine.agent.tools.task_people import not_in_project_hint
from origin.services.milestone_manage import lock_live_milestone, update_milestone
from origin.services.task_assignment_notice import notify_milestone_assigned, notify_task_assigned
from origin.services.task_cache import invalidate_project_tasks_cache
from origin.services.task_collaborators import may_name_person
from origin.views.utils.scope_guards import is_project_member, is_team_member


def _assign_milestone(
    milestone: MilestoneMaster, new_assignee_id: str | None, ctx: ToolContext
) -> list[str]:
    """Make `new_assignee_id` (or nobody) the milestone's assignees, as the app's milestone
    edit does. Returns the ids of the OTHER people this took off it."""
    wanted = [new_assignee_id] if new_assignee_id else []
    added: list[str] = []
    try:
        with transaction.atomic():
            # Locked and re-read: a milestone converted or deleted a moment ago must not be
            # mirrored back onto its row (MIP-1583).
            if lock_live_milestone(milestone, project_id=milestone.project_id) is None:
                raise ToolError(f"Task {milestone.task_id} was changed while this was applied.")
            current = {
                str(uid)
                for uid in MilestoneAssignees.objects.filter(milestone=milestone).values_list(
                    "user_id", flat=True
                )
            }
            if current != set(wanted):
                added = update_milestone(milestone, fields={}, assignee_ids=wanted)
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        ref = log_failure("assign_task tool failed", e)
        raise ToolError(f"Failed to assign task (ref {ref}).")
    invalidate_project_tasks_cache(milestone.team_id, milestone.project_id)
    # Whoever was just added to the milestone is told, as in the app (MIP-1464).
    notify_milestone_assigned(milestone, actor_id=ctx.user_id, added_user_ids=added)
    return sorted(current - set(wanted))


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    # --- Resolve and validate task_id ---
    raw_task_id = args.get("task_id")
    try:
        task_id = int(raw_task_id)
    except (TypeError, ValueError):
        raise ToolError(f"`task_id` must be an integer (got {raw_task_id!r}).")

    try:
        task = TaskMaster.objects.select_related("project").get(task_id=task_id)
    except TaskMaster.DoesNotExist:
        raise ToolError(f"Task {task_id} not found.")

    if str(getattr(task, "team_id", "") or "") != ctx.team_id:
        # The words of a missing one, so a guessed id does not say which tasks exist in other
        # teams (MIP-1531); the class still counts toward the MCP refusal alarm.
        raise ToolForbidden(f"Task {task_id} not found.")
    if task_is_gone(task):
        # MIP-1621 (`AGENT_PARITY_FOLLOWUPS`): a deleted task and a task of a soft-deleted project read as a
        # missing task, before the ACL check, so no refusal says the task exists.
        raise ToolError(f"Task {task_id} not found.")
    if task.is_deleted:
        raise ToolError(f"Task {task_id} has been deleted.")

    # Layer 1 — tenant guard.

    # Layer 2 — editor guard (same set as fetch_task / update_task).
    allowed = task_acl_user_ids(
        getattr(task, "project_id", None),
        getattr(task, "assignee_id", None),
        getattr(task, "reporter_id", None),
    )
    if ctx.user_id not in allowed:
        raise task_access.unreadable(task, ctx, f"Not authorized to update task {task_id}.")
    milestone = (
        MilestoneMaster.objects.select_related("project")
        .filter(task_id=task.task_id, is_deleted=False)
        .first()
        if task.is_milestone
        else None
    )
    # Holding the row is not enough to change who is on a milestone.
    if milestone is not None and not is_project_member(milestone.project_id, ctx.user_id):
        raise task_access.unreadable(task, ctx, f"Not authorized to update task {task_id}.")

    # --- Resolve the new assignee (or None for unassign). ---
    raw_assignee_id = args.get("assignee_id")
    new_assignee_id: str | None = None
    new_assignee_username: str | None = None

    if raw_assignee_id and raw_assignee_id != "null":
        # Layer 3 — a teammate, or someone the task's own ACL already
        # covers. Both sets are scoped to this team, so neither can reach
        # a UUID from a different tenant.
        assignable = str(raw_assignee_id) in allowed or is_team_member(ctx.team_id, raw_assignee_id)
        # A milestone takes its project's people or its team's, as `manage_milestone` does: the
        # row's holders are not enough.
        if milestone is not None:
            assignable = may_name_person(milestone.project, raw_assignee_id)
        if not assignable:
            raise ToolError(
                f"User {raw_assignee_id!r} is not an active member of this team, "
                "and is not on this task's project. Use get_team_members or "
                "list_project_members to find valid user ids."
            )

        try:
            assignee = CustomUser.objects.get(id=raw_assignee_id)
        except (CustomUser.DoesNotExist, Exception):
            raise ToolError(f"User {raw_assignee_id!r} not found.")

        if assignee.is_deleted:
            raise ToolError(f"User {raw_assignee_id!r} account has been deleted.")

        new_assignee_id = str(assignee.id)
        new_assignee_username = assignee.username or str(assignee.id)

    # --- Apply the change. ---
    if milestone is not None:
        replaced = _assign_milestone(milestone, new_assignee_id, ctx)
        summary = (
            f"Assigned milestone task #{task_id} to {new_assignee_username}"
            if new_assignee_username
            else f"Unassigned milestone task #{task_id}"
        )
        if replaced:
            summary += f"; took {len(replaced)} other assignee(s) off the milestone"
        hint = not_in_project_hint(milestone.project, [new_assignee_id], ctx)
        return {
            **({"suggestions": [hint]} if hint else {}),
            "task_id": task_id,
            "milestone_id": milestone.milestone_id,
            "assignee_id": new_assignee_id,
            "assignee_username": new_assignee_username,
            **({"removed_assignee_ids": replaced} if replaced else {}),
            "__summary__": summary,
        }
    previous_assignee_id = task.assignee_id
    task.assignee_id = new_assignee_id
    try:
        # "ts_updated_at" is required alongside the changed column —
        # auto_now only fires for fields named in update_fields, and the
        # incremental reindexer keys off it. See update_task.
        task.save(update_fields=["assignee_id", "ts_updated_at"])
    except Exception as e:  # noqa: BLE001
        # The model and the MCP caller read this; the database error
        # goes to the log with a reference (MIP-622).
        ref = log_failure("assign_task tool failed", e)
        raise ToolError(f"Failed to assign task (ref {ref}).")

    # The person handed the task is told, as in the app (MIP-1461).
    notify_task_assigned(task, actor_id=ctx.user_id, previous_assignee_id=previous_assignee_id)

    if new_assignee_username:
        summary = f"Assigned task #{task_id} to {new_assignee_username}"
    else:
        summary = f"Unassigned task #{task_id}"

    hint = not_in_project_hint(task.project, [new_assignee_id], ctx)
    return {
        **({"suggestions": [hint]} if hint else {}),
        "task_id": task_id,
        "assignee_id": new_assignee_id,
        "assignee_username": new_assignee_username,
        "__summary__": summary,
    }


ASSIGN_TASK = Tool(
    name="assign_task",
    description=(
        "Assign or unassign a task. REQUIRES USER APPROVAL — the user "
        "sees the proposed assignment before it is saved. "
        "To assign: pass task_id + assignee_id (a UUID from "
        "get_current_user or get_team_members). "
        "To unassign: omit assignee_id or pass null. "
        "The new assignee must be a member of the current team, or "
        "someone already on the task's project. "
        "Use get_current_user first when the user says 'assign to me'."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "task_id": {
                "type": "INTEGER",
                "description": "Numeric task id to assign.",
            },
            "assignee_id": {
                "type": "STRING",
                "description": (
                    "UUID of the user to assign. Omit or pass null to "
                    "unassign. Resolve names to UUIDs with "
                    "get_team_members."
                ),
            },
        },
        "required": ["task_id"],
    },
    run=_run,
    requires_approval=True,
)
