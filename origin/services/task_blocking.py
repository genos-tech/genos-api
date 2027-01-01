"""Dependency-driven auto-"Blocked" status for tasks.

Rules (product decision, 2026-07-13):

  * A task with at least one OPEN blocker (a `TaskDependency` whose
    blocker task is not Closed/Rejected/Deleted, not soft-deleted, and does not
    read as Closed/Deleted under a Closed/Deleted parent, grandparent or
    milestone: the closed-ancestor rule, MIP-1544) is automatically moved
    to status "Blocked". Closing, deleting or reopening an ancestor re-runs
    the sync for the dependents of everything under it
    (`signals/dependency_signals.py`); the blocker's own status is never
    changed.
  * When the LAST open blocker clears (blocker closed / deleted /
    dependency removed), a task whose status is exactly "Blocked"
    automatically returns to "Open" — or to "Pending", when that is what
    the automatic "Blocked" replaced: it still waits for something outside
    (MIP-4214). The project's own status name comes back with it (also one
    of the "Open" kind, such as "Ready"). Only the task's history is read,
    and only when its last status change is that automatic "Blocked": after
    a change someone made by hand, it is "Open".

"Blocked" stays a manually settable status too — a task can be blocked
by non-task reasons (staffing, external vendor, …). The automation is
therefore strictly EVENT-DRIVEN: it runs only when a dependency edge or
a blocker's status changes, so a manually-Blocked task with no task
blockers is never touched. The known ambiguity: a task blocked both by
a task AND a non-task reason will auto-revert to Open when the task
blocker clears — the system can't see the second reason.

Auto-transitions apply to plain tasks AND milestones in active states:

  * **Milestones ARE auto-transitioned** (changed 2026-07-25, fe request
    — reverses the original "milestones keep their own vocabulary"
    exclusion). A milestone's canonical status lives on
    `MilestoneMaster.status`, NOT the backing `TaskMaster.status` (which
    is a mirror the table reads and `sync_backing_task` overwrites on the
    next PATCH), so we write BOTH: the milestone's own status field and
    its backing row, keeping preview (reads MilestoneMaster) and table
    (reads backing) in agreement. Milestone aggregations already treat
    "Blocked" as a valid milestone status (`get_milestone_*` tools).
  * Soft-deleted and init-draft rows are skipped.
  * Auto-Blocked fires only from Open/WIP/Pending — it never reopens a
    Closed/Deleted task.
  * Auto-unblock fires only from exactly "Blocked" — it never stomps a
    manual WIP/Pending override.

Writes go through `model.save(update_fields=...)` so the existing
task_signals machinery emits TaskActivity STATUS rows and the search
index / caches stay in sync. Recursion terminates structurally: the
only statuses this module writes are "Blocked", "Open" and "Pending",
all of which are blocking-capable (non-closed), so a synced task never changes
its own dependents' blocked-ness.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from origin.services.task_status_values import FINISHED_STATUSES

log = logging.getLogger(__name__)

# A blocker in any of these states no longer blocks. Kept aligned with
# the agent tools' finished set and the FE's isCurrentlyBlocked: Closed,
# Rejected (will not be done, so nothing waits for it) and Deleted (a
# tombstoned task must not hold work hostage).
CLOSED_STATUSES = FINISHED_STATUSES

# States from which a task may be auto-moved to "Blocked". Deliberately
# excludes Closed/Deleted (adding a dependency to a finished task must
# not reopen it) and "Blocked" itself (no-op).
AUTO_BLOCKABLE_STATUSES = ("Open", "WIP", "Pending")


def _has_open_blocker(task_id: int, team_id=None) -> bool:
    """Whether anything the task depends on still blocks it: a blocker that is not Closed/Deleted,
    not soft-deleted and does not read as Closed or Deleted under a Closed or Deleted ancestor
    (`task_ancestry`, MIP-1544: the same rule `get_my_blockers` / `get_task_blockers` apply, so the
    board and the tools agree). The blocker's own status is never written to."""
    from origin.models.task.task_models import TaskDependency  # noqa: PLC0415
    from origin.services import task_ancestry  # noqa: PLC0415

    candidates = list(
        TaskDependency.objects.filter(blocked_task_id=task_id)
        .exclude(blocker_task__status__in=CLOSED_STATUSES)
        .exclude(blocker_task__is_deleted=True)
        .values_list("blocker_task_id", flat=True)
    )
    if not candidates:
        return False
    if team_id is None:
        return True
    # Two more queries only when something still looks open; a task with no entry (another team's,
    # no project) has only its own status, which is open: it blocks.
    found = task_ancestry.effective_statuses(candidates, team_id)
    return any((found[c].status if c in found else None) not in CLOSED_STATUSES for c in candidates)


def _next_status(current: str | None, blocked: bool) -> str | None:
    """The auto-transition target for `current`, or None for a no-op.

    Blocked gain → "Blocked" (only from Open/WIP/Pending); last blocker
    cleared → "Open" (only from exactly "Blocked"; see
    `_status_before_block` for when that is "Pending"). Everything else is a
    no-op so a manual override (WIP, hand-set Blocked, Closed) survives.
    """
    if blocked and current in AUTO_BLOCKABLE_STATUSES:
        return "Blocked"
    if not blocked and current == "Blocked":
        return "Open"
    return None


def _status_before_block(task_id: int, project_id) -> tuple[str, int | None]:
    """What an unblocked task returns to, as (status, custom status id).

    The status the automatic "Blocked" replaced, when it was "Open" or "Pending" and nobody has
    changed the status (or its project name) since. Anything else, "WIP" included (nobody works on
    it at this moment), is plain "Open".
    """
    from origin.models.project.prj_models import ProjectStatus  # noqa: PLC0415
    from origin.models.task.task_activity_models import (  # noqa: PLC0415
        TaskActivity,
        TaskActivityActionType,
    )

    last = (
        TaskActivity.objects.filter(
            task_id=task_id,
            action_type__in=(TaskActivityActionType.STATUS, TaskActivityActionType.CUSTOM_STATUS),
        )
        .order_by("-ts_created_at", "-activity_id")
        .values("action_type", "old_value", "new_value", "metadata")
        .first()
    )
    metadata = (last or {}).get("metadata") or {}
    if not (
        metadata.get("derivedFromDependencies")
        and last["action_type"] == TaskActivityActionType.STATUS
        and last["new_value"] == "Blocked"
        and last["old_value"] in ("Open", "Pending")
    ):
        return "Open", None
    status = last["old_value"]
    custom_id = (metadata.get("customStatus") or {}).get("oldId")
    # The name may have been deleted since, or the task moved to another project.
    if (
        custom_id is not None
        and not ProjectStatus.objects.filter(
            status_id=custom_id, project_id=project_id, category=status
        ).exists()
    ):
        custom_id = None
    return status, custom_id


def sync_blocked_status(blocked_task_ids: Iterable[int]) -> int:
    """Recompute the auto-Blocked state for the given tasks / milestones.

    Returns the number of rows whose status was changed. Never raises —
    a failed sync must not break the dependency/status write that
    triggered it (the next dependency event self-heals).
    """
    from origin.models.task.milestone_models import MilestoneMaster  # noqa: PLC0415
    from origin.models.task.task_models import TaskMaster  # noqa: PLC0415

    changed = 0
    for task_id in set(blocked_task_ids):
        try:
            task = (
                TaskMaster.objects.filter(task_id=task_id)
                .only(
                    "task_id",
                    "status",
                    "custom_status",
                    "project",
                    "is_deleted",
                    "is_init_task",
                    "is_milestone",
                    "team_id",
                )
                .first()
            )
            if task is None or task.is_deleted or task.is_init_task:
                continue
            blocked = _has_open_blocker(task_id, task.team_id)

            if task.is_milestone:
                # Canonical milestone status is MilestoneMaster.status; the
                # backing TaskMaster.status is a mirror. Transition off the
                # milestone's own status, then write BOTH so preview and
                # table agree. `Open↔Blocked` doesn't cross the closed
                # boundary, so the backing save's blocker signal is a
                # no-op — recursion still terminates.
                milestone = (
                    MilestoneMaster.objects.filter(task_id=task_id, is_deleted=False)
                    .only("milestone_id", "status", "custom_status", "project")
                    .first()
                )
                if milestone is None:
                    continue
                new_status = _next_status(milestone.status, blocked)
                if new_status is None:
                    continue
                rows = (milestone, task)
            else:
                new_status = _next_status(task.status, blocked)
                if new_status is None:
                    continue
                rows = (task,)

            fields, custom_id = ["status", "ts_updated_at"], None
            if new_status == "Open":
                new_status, custom_id = _status_before_block(task_id, task.project_id)
            if custom_id is not None:
                fields.append("custom_status")
            for row in rows:
                row.status = new_status
                if custom_id is not None:
                    row.custom_status_id = custom_id
                # Nobody's change: tags the activity row, and no automation rule.
                row._derived_blocked_sync = True
                row.save(update_fields=fields)
            changed += 1
        except Exception:  # noqa: BLE001 — see docstring
            log.exception("sync_blocked_status failed for task %s", task_id)
    return changed
