"""`get_task(comment_id=...)`: one comment in full (MIP-3066).

The ordinary `get_task` answer cuts each comment at `MCP_ITEM_MAX_CHARS`, and agents leave plans and
hand-offs as comments. With a `comment_id` the answer is that comment alone, so reading it whole
does not make an ordinary read any bigger; `body_paging.page_comment` splits a very long one into
parts. The argument is published only while `MCP_RESULT_LIMITS` is on, as `offset` is: with the
switch off nothing is cut.

An ordinary read, with the switch on, also names the comments older than the ones `fetch_task`
lists (`older_comment_ids`, MIP-3067): without an id they could not be asked for.

Runs as an `augment` of `get_task`, so the registry tool has already refused a caller who may not
read the task. The comment is looked up under that task, so another task's comment reads like one
that does not exist.
"""

from __future__ import annotations

from typing import Any

from origin.models.task.task_models import TaskComments
from origin.search_engine.agent.tools.base import (
    ToolContext,
    ToolError,
    wrap_workspace_content,
)
from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown
from origin.search_engine.agent.tools.fetch_task import _COMMENTS_CAP
from origin.search_engine.text_extraction import extract_text
from origin.views.public.mcp import body_paging, result_limits


def _name_older_comments(payload: dict[str, Any]) -> None:
    older = (
        TaskComments.objects.filter(task_id=payload["task_id"], is_deleted=False)
        .order_by("-comment_id")
        .values_list("comment_id", flat=True)[_COMMENTS_CAP:]
    )
    body_paging.add_older_comments(payload, list(reversed(older)))


def with_one_comment(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    wanted = mcp_args.get("comment_id")
    if wanted is None or wanted == "":
        if result_limits.limits_on():
            _name_older_comments(payload)
        return payload
    # Already checked to be a positive whole number (`body_paging.validate`).
    comment_id = int(wanted)
    comment = TaskComments.objects.filter(
        task_id=payload["task_id"], comment_id=comment_id, is_deleted=False
    ).first()
    if comment is None:
        raise ToolError(
            f"This task has no comment {comment_id}. Take a `comment_id` from `comments` in "
            "`get_task`."
        )
    markdown = blocks_to_markdown(comment.comment_body) or extract_text(comment.comment_body)
    return {
        "task_id": payload["task_id"],
        "display_id": payload["display_id"],
        "comment": {
            "comment_id": comment.comment_id,
            "sender_id": str(comment.sender_id or ""),
            "markdown": wrap_workspace_content(markdown),
            "ts": comment.ts_sent_at.isoformat() if comment.ts_sent_at else None,
        },
        "__summary__": f"Loaded comment {comment_id} of task {payload['display_id']}",
    }
