"""How to count finished and created tasks from `TaskActivity`: the one rule every tool, report
and dashboard uses (MIP-4094).

* **A close is a STATUS row.** `TaskActivityActionType.CLOSED` exists in the enum but nothing emits
  it: closing a task goes through the generic field-diff loop in `origin/signals/task_signals.py`,
  which writes `action_type='status_changed', new_value='Closed'`. Filtering on
  `action_type=CLOSED` counts zero forever.
* **Each finished task counts once**, on its LAST close: a task closed, reopened and closed again
  is one finished task, and a task that is open again is not finished. So the buckets of a period
  add up to its total, and no task is in two periods.
* **Credit goes to the assignee**, not to whoever pressed Close: a task closed by a merged pull
  request has no actor at all.
* **A deleted task never counts**, closed or created. "Delete task" in the app writes the status
  `Deleted` and leaves `is_deleted` off, so both have to be looked at (the callers filter the flag).
* **A milestone's own row is not a task.**

The time of a close comes from this log, not from `TaskMaster.ts_updated_at`, which any later edit
moves. `new_value` is a `JSONField` holding a bare JSON string, so it compares against plain
Python strings.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Count, Exists, OuterRef, Q

from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType

_CREATED_ROW = Q(action_type=TaskActivityActionType.CREATED.value)
# Not `FINISHED_STATUSES`: a rejected task (MIP-2494) was not completed, so it is no close.
_CLOSE_ROW = Q(action_type=TaskActivityActionType.STATUS.value, new_value="Closed")

_CLOSED_AGAIN_LATER = Exists(
    TaskActivity.objects.filter(_CLOSE_ROW, task_id=OuterRef("task_id")).filter(
        Q(ts_created_at__gt=OuterRef("ts_created_at"))
        | Q(ts_created_at=OuterRef("ts_created_at"), activity_id__gt=OuterRef("activity_id"))
    )
)

# One row per finished thing, a task or a milestone's own row: for a chart that counts both.
LAST_CLOSE_Q = _CLOSE_ROW & Q(task__status="Closed") & ~Q(_CLOSED_AGAIN_LATER)
# One row per finished task.
CLOSE_Q = LAST_CLOSE_Q & Q(task__is_milestone=False)
# One row per finished milestone: the last close of its own row (`milestone.task`).
MILESTONE_CLOSE_Q = LAST_CLOSE_Q & Q(task__is_milestone=True)
CREATED_Q = _CREATED_ROW & Q(task__is_milestone=False) & ~Q(task__status="Deleted")

# What a throughput query scopes its base queryset to. Deliberately
# `CREATED_Q | CLOSE_Q` rather than `action_type__in=[CREATED, STATUS]`:
# the looser form would admit every non-close status change (WIP, Blocked,
# …) and those rows then surface in a bucketed response as spurious
# `created: 0, closed: 0` buckets on days when nothing was created or
# closed at all.
THROUGHPUT_Q = CREATED_Q | CLOSE_Q


def throughput_of(user_id: Any) -> Q:
    """`THROUGHPUT_Q` of one person: the tasks they created, and the finished tasks assigned to
    them."""
    return (CREATED_Q & Q(actor_id=user_id)) | (CLOSE_Q & Q(task__assignee_id=user_id))


# Only for a queryset already limited by one of the filters above: they tell its two kinds of row
# apart and do not repeat the rule.
CREATED_COUNT = Count("activity_id", filter=_CREATED_ROW)
CLOSED_COUNT = Count("activity_id", filter=_CLOSE_ROW)
