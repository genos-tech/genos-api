"""`display_id` on the task hits of MCP `search_workspace` (MIP-4261).

A hit named a task by its title and numeric id only, so a caller holding "MIP-123" had to open each
hit to find it. With `display_id` on the row, `result_links` also names the task by it in `link_md` /
`url_md`, as `get_task` does.

Read from the database for the tasks the caller may read now (a hit can trail a move), one query
for the whole answer. An `augment`, so the in-app agent, which shares the search tool, is untouched.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from origin.search_engine.agent.label_acl import LabelAccess

if TYPE_CHECKING:
    from origin.search_engine.agent.tools import ToolContext


def _task_id(match: Any) -> int | None:
    if not isinstance(match, dict) or match.get("entity_type") != "task":
        return None
    try:
        return int(match.get("task_id"))
    except (TypeError, ValueError):
        return None


def with_display_ids(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    matches = payload.get("matches")
    if not isinstance(matches, list):
        return payload
    ids = [task_id for match in matches if (task_id := _task_id(match)) is not None]
    if not ids:
        return payload
    tasks = LabelAccess(ctx).tasks(ids, listing=True)
    return {
        **payload,
        "matches": [
            {**match, "display_id": task.display_id}
            if (task := tasks.get(_task_id(match))) is not None
            else match
            for match in matches
        ],
    }
