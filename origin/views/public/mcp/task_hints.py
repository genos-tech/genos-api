"""Two things `get_task` adds that the task itself does not hold (MCP only).

- `ticked_lines` (MIP-4252): a person ticked, or wrote under, a check box line that names this
  task. A new one also turns `changed_since_your_last_read` to `changes`.
- `related_decisions` (MIP-4242): on the first read only, the "Decision:" notes the task may go
  against.

Both run after the registry tool has checked that the caller may read the task, look only at notes
the caller may open, change nothing, and never fail the read. Skipped for a finished task and for
`get_task(comment_id=...)`.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools.base import ToolContext, wrap_workspace_content
from origin.search_engine.text_extraction import extract_text
from origin.services import checklist_ticks, related_decisions, task_since_last_read
from origin.services.task_status_values import FINISHED_STATUSES
from origin.views.public.mcp.changed_since import KEY as CHANGED

log = logging.getLogger(__name__)


def _open_task(payload: dict[str, Any], mcp_args: dict[str, Any]) -> TaskMaster | None:
    if mcp_args.get("comment_id") not in (None, "") or not payload.get("task_id"):
        return None
    task = TaskMaster.objects.filter(task_id=payload["task_id"]).first()
    return None if task is None or task.status in FINISHED_STATUSES else task


def with_ticked_lines(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    try:
        task = _open_task(payload, mcp_args)
        rows = checklist_ticks.ticked_lines(task, ctx.user_id, ctx.team_id) if task else []
        if not rows:
            return payload
        block = dict(payload.get(CHANGED) or {})
        read_at = block.get("last_read_at")
        for row in rows:
            if read_at and row["at"] > datetime.fromisoformat(read_at):
                row["new"] = True
                if block.get("state") == task_since_last_read.STATE_NO_CHANGES:
                    block["state"] = task_since_last_read.STATE_CHANGES
            row["at"] = row["at"].isoformat()
            for key in ("note", "line", "under"):
                if row.get(key):
                    row[key] = wrap_workspace_content(row[key])
        return {**payload, **({CHANGED: block} if block else {}), "ticked_lines": rows}
    except Exception:  # noqa: BLE001 - an extra never fails the read
        log.warning("ticked lines not read for task=%s", payload.get("task_id"), exc_info=True)
        return payload


def with_related_decisions(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    if (payload.get(CHANGED) or {}).get("state") != task_since_last_read.STATE_FIRST_LOOK:
        return payload
    try:
        task = _open_task(payload, mcp_args)
        if task is None:
            return payload
        found = related_decisions.related(
            team_id=ctx.team_id,
            user_id=ctx.user_id,
            items=[(task.title or "", extract_text(task.content))],
        )
        if not found:
            return payload
        return {
            **payload,
            "related_decisions": {"message": related_decisions.MESSAGE, "notes": found},
        }
    except Exception:  # noqa: BLE001
        log.warning("related decisions not read for task=%s", payload.get("task_id"), exc_info=True)
        return payload
