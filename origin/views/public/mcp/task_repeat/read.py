"""A task's repeat as a connected app reads it (MIP-4107)."""

from __future__ import annotations

from typing import Any

from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools.base import ToolContext, wrap_workspace_content

# `get_task`'s own rule for naming the people of a task.
from origin.search_engine.agent.tools.fetch_task import _usernames
from origin.services import task_repeats


def repeat_of(task_id: int, ctx: ToolContext) -> dict[str, Any] | None:
    """The task's repeat, or None when it has none (a stopped one is none). The caller has
    already checked that the person may read the task."""
    task = TaskMaster.objects.select_related("repeat__owner").filter(task_id=task_id).first()
    rule = task_repeats.detail(task, ctx.user_id) if task is not None else None
    if rule is None:
        return None
    owner = rule["owner"]
    if owner is not None:
        name = _usernames(task, ctx, {owner["userId"]}).get(owner["userId"])
        owner = {
            "user_id": owner["userId"],
            "username": wrap_workspace_content(name) if name else None,
        }
    return {
        "frequency": rule["frequency"],
        "weekdays": rule["weekdays"],
        "month_day": rule["monthDay"],
        "days_before": rule["daysBefore"],
        "state": rule["state"],
        "paused_reason": rule["pausedReason"],
        "date": rule["date"],
        "next_date": rule["nextDate"],
        "time_zone": rule["timeZone"],
        "owner": owner,
        "earlier_open": {
            "count": rule["earlierOpen"]["count"],
            "task_id": rule["earlierOpen"]["taskId"],
        },
    }


def with_repeat(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """`get_task`'s augment: `repeat`, on a task that has one, while the switch is on."""
    if not task_repeats.enabled():
        return payload
    rule = repeat_of(payload["task_id"], ctx)
    return payload if rule is None else {**payload, "repeat": rule}
