"""`update_task(check_again=...)` on MCP (MIP-4216): the date a waiting task is looked at again.

`prepare` checks the date and writes it into the status reason, so the task itself shows it;
`augment` runs once the task is written and puts the to-do and reminder in the person's list
(`services/check_again`). MCP only: the in-app tool is what it was. No date is required, and a date
that cannot be used never stops the change: the reply says why nothing was set.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from django.db import transaction

from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.services import check_again
from origin.services.task_status_reason import (
    STATUS_REASON_MAX,
    ReasonReferences,
    clean_status_reason,
    post_comment_line,
)
from origin.services.user_time import today_for_user_id

log = logging.getLogger(__name__)

ARG = {
    "check_again": {
        "type": "string",
        "description": (
            "YYYY-MM-DD, with a Pending or Blocked task: when to look again. It is written on "
            "the task, and the member gets a to-do and a reminder that day. Optional."
        ),
    }
}


def _line(day: date) -> str:
    return f"Check again: {day.isoformat()}."


def prepare(args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    raw = mcp_args.pop("check_again", None)
    if raw in (None, ""):
        return args
    try:
        day = date.fromisoformat(str(raw))
    except ValueError:
        raise ToolError(
            f"`check_again` must be an ISO 8601 date such as 2027-01-15 (got {raw!r}). "
            "Nothing was changed."
        )
    today = today_for_user_id(ctx.user_id)
    # 364, not 365: the reminder is at 09:00, and may not be a year or more from this moment.
    if not today <= day <= today + timedelta(days=364):
        mcp_args["check_again_unused"] = (
            f"`check_again` {day.isoformat()} is not between today and a year from now"
        )
        return args
    mcp_args["check_again"] = day
    reason = clean_status_reason(args.get("reason"))
    said = f"{reason} {_line(day)}"
    if reason and args.get("status") in check_again.WAITING and len(said) <= STATUS_REASON_MAX:
        mcp_args["check_again_said"] = True
        return {**args, "reason": said}
    return args


def _suggest(payload: dict[str, Any], why: str) -> dict[str, Any]:
    entry = {"kind": "check_again", "message": f"{why}, so no reminder was set.", "candidates": []}
    return {**payload, "suggestions": [*payload.get("suggestions", []), entry]}


def with_check_again(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    day = mcp_args.get("check_again")
    unused = mcp_args.get("check_again_unused")
    status_changed = "status" in (payload.get("changed_fields") or [])
    if day is None and not unused and not status_changed:
        return payload
    try:
        task = TaskMaster.objects.select_related("project").get(task_id=payload["task_id"])
        if status_changed and task.status not in check_again.WAITING:
            check_again.retire(user_id=ctx.user_id, task_id=task.task_id)
        if unused:
            return _suggest(payload, unused)
        if day is None:
            return payload
        if task.status not in check_again.WAITING:
            return _suggest(
                payload,
                f"`check_again` is for a Pending or Blocked task; this one is {task.status}",
            )
        done = check_again.schedule(user_id=ctx.user_id, team_id=ctx.team_id, task=task, day=day)
        said = status_changed and mcp_args.get("check_again_said")
        # A repeat of the same date adds nothing to the task.
        if not said and done["todo"] != "unchanged":
            with transaction.atomic():
                post_comment_line(
                    task_id=task.task_id,
                    actor_id=ctx.user_id,
                    line=_line(day),
                    references=ReasonReferences(team_id=task.team_id, user_id=ctx.user_id),
                    notify_participants=False,
                )
        return {**payload, "check_again": done}
    except Exception:  # noqa: BLE001 - the task is written; only the reminder is missing
        log.warning("check_again not set for task=%s", payload.get("task_id"), exc_info=True)
        return _suggest(payload, "`check_again` could not be saved") if day else payload
