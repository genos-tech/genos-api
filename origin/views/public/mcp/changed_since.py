"""`changed_since_your_last_read` on MCP `get_task` (MIP-3287).

An `augment` of `get_task`, so the registry tool has already refused a caller who may not read the
task and the in-app agent, which shares that tool, sees nothing of this. The work is in
`services/task_since_last_read`; this only puts the block on the answer. It is skipped for
`get_task(comment_id=...)`, whose answer is that one comment, and when the caller is not an AI app
credential. Nothing is stored and no argument is added.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from origin.services import task_since_last_read

if TYPE_CHECKING:
    from origin.search_engine.agent.tools import ToolContext

KEY = "changed_since_your_last_read"

DESCRIPTION = (
    " `changed_since_your_last_read` says what changed on this task since YOUR app last read "
    "it with this connection: `state` is `first_look` (no earlier read on record), `no_changes`, "
    "`changes` or `no_read_log` (reads are not recorded, so it is unknown); `comments`, "
    "`changes`, `body_edited` and `answers` list what changed, each by a `person`, an `agent` or "
    "`automation` (`made_by`). `more` counts what is left out: read it with `get_task_history` "
    "and `since`. It is a hint from a log, not a record: `approximate` means a change may be "
    "listed twice."
)


def with_changed_since_last_read(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    if mcp_args.get("comment_id") not in (None, "") or not payload.get("task_id"):
        return payload
    block = task_since_last_read.since_last_read(
        int(payload["task_id"]), payload.get("project_id"), ctx
    )
    if block is None:
        return payload
    return {**payload, KEY: block}
