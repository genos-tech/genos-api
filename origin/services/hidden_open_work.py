"""Name the open tasks that a close or a reject puts out of sight (MIP-4247).

A task under a Closed or Rejected parent or milestone reads as finished (`task_ancestry`), so open
work under what was just closed drops out of every open list without a word. The write that did it
says so, once, as a suggestion (Ken, 2026-11-22: suggestions, never refusals). MCP only: the in-app
agent's replies are as they were.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from origin.services import task_ancestry
from origin.services.task_status_values import FINISHED_STATUSES

if TYPE_CHECKING:
    from origin.search_engine.agent.tools.base import ToolContext

logger = logging.getLogger("origin.hidden_open_work")

#: Tasks named in one suggestion; the message carries the whole count.
MAX_NAMED = 5
#: The statuses whose change hides the work under them.
HIDING = ("Closed", "Rejected")
_TITLE_CHARS = 90

MESSAGE = (
    "{count} open under what is now {status}: {reads} and {drops} out of open lists. Tell the "
    "member; close each one, or move it out with `update_task` (`parent_task_id` or `milestone_id`)."
)


def hides(old: str, new: str) -> bool:
    """Did this status change put the work under the task out of sight?"""
    return new in HIDING and old not in FINISHED_STATUSES


def suggestion(closed: Iterable[Any], status: str, ctx: "ToolContext") -> dict[str, Any] | None:
    """The `hidden_open_work` entry for `closed` (task rows with `task_id` and `project_id`) that
    just became `status`, or None. Only tasks the caller may read are counted and named. Never
    raises: the write has happened."""
    if ctx.surface != "mcp":
        return None
    try:
        # Imported here: `label_acl` imports the tools package, whose tools import this module.
        from origin.search_engine.agent.label_acl import LabelAccess  # noqa: PLC0415

        by_project: dict[int, set[int]] = {}
        for task in closed:
            if task.project_id is not None:
                by_project.setdefault(task.project_id, set()).add(task.task_id)
        under: list[int] = []
        for project_id, ids in by_project.items():
            rows = task_ancestry.project_rows([project_id], ctx.team_id)
            under += task_ancestry.open_ids_under(rows, ids)
        if not under:
            return None
        readable = LabelAccess(ctx).tasks(under, listing=True)
        if not readable:
            return None
        named = [readable[i] for i in sorted(readable)[:MAX_NAMED]]
        one = len(readable) == 1
        return {
            "kind": "hidden_open_work",
            "message": MESSAGE.format(
                count=f"{len(readable)} task is" if one else f"{len(readable)} tasks are",
                status=status,
                reads=f"it reads as {status}" if one else f"they read as {status}",
                drops="drops" if one else "drop",
            ),
            "candidates": [
                {
                    "task_id": t.task_id,
                    "display_id": t.display_id,
                    "title": (t.title or "")[:_TITLE_CHARS],
                }
                for t in named
            ],
        }
    except Exception:  # noqa: BLE001 - a hint never fails the write
        logger.warning("hidden open work not named", exc_info=True)
        return None
