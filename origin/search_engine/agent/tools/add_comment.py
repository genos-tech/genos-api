"""`add_comment` write tool — Phase 11.

Add a comment to an existing task. `TaskComments.comment_id` is a
per-task sequence (not a global auto-increment), so we compute the
next id ourselves via `count + 1` — same approach as the existing
`TaskCommentsView` in `views/task/task_views.py`.

ACL: same as `fetch_task` (project members + assignee + reporter).
A user who can read the task's discussion can also contribute to it.

Approval flow (Phase 7): `requires_approval=True`. The user sees the
proposed comment body in the Approve / Reject card before it lands.
"""

from __future__ import annotations

import uuid
from typing import Any

from django.db import transaction

from apis.request_id import log_failure
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.agent.acl import task_acl_user_ids
from origin.search_engine.agent.chip_syntax import CHIP_SYNTAX_HINT
from origin.search_engine.agent.tools import task_access
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks
from origin.search_engine.agent.tools.body_limits import check_body_size
from origin.search_engine.agent.tools.entity_chips import chip_resolver
from origin.search_engine.agent.tools.entity_links import resolve_note_entity_link
from origin.search_engine.agent.tools.project_gone import task_is_gone
from origin.search_engine.agent.undo import UNDO_KEY, comment_capture
from origin.services import content_filter, realtime_push
from origin.services.task_comment_fanout import fan_out_task_comment
from origin.services.task_comment_ids import next_task_comment_id

_PARA_PROPS = {
    "textColor": "default",
    "textAlignment": "left",
    "backgroundColor": "default",
}


def _paragraph(text: str) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "type": "paragraph",
        "props": dict(_PARA_PROPS),
        "content": ([{"text": text, "type": "text", "styles": {}}] if text else []),
        "children": [],
    }


def _wrap_blocknote(text: str, ctx: ToolContext, stored: Any = None) -> list[dict[str, Any]]:
    """Parse the comment's markdown into BlockNote blocks, the same way
    `update_task` and `update_note` do. Splitting it into one plain
    paragraph per line stored `#`, `**`, `` ` `` and `|` as literal text,
    so an agent-written comment showed raw markdown in the thread.

    A trailing blank paragraph (BlockNote's editor sentinel) is still
    appended. `BnChatPreview` renders comments via
    `initialContent: content.slice(0, -1)`, so a single-block body
    would become an empty array and BlockNote would throw
    "initialContent must be a non-empty array of blocks".
    """
    if not text:
        return []
    blocks = markdown_to_blocks(
        text,
        entity_link_resolver=lambda token: resolve_note_entity_link(
            token, team_id=ctx.team_id, user_id=ctx.user_id
        ),
        # A `mention` chip here also notifies: the comment fan-out reads
        # mention nodes off the saved body (MIP-708).
        entity_chip_resolver=chip_resolver(team_id=ctx.team_id, user_id=ctx.user_id, stored=stored),
    )
    return blocks + [_paragraph("")]


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    check_body_size(args.get("body_text"), "body_text")
    raw_task_id = args.get("task_id")
    try:
        task_id = int(raw_task_id)
    except (TypeError, ValueError):
        raise ToolError(f"`task_id` must be an integer (got {raw_task_id!r}).")

    body_text = (args.get("body_text") or "").strip()
    if not body_text:
        raise ToolError("`body_text` is required and must be non-empty.")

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

    allowed = task_acl_user_ids(
        getattr(task, "project_id", None),
        getattr(task, "assignee_id", None),
        getattr(task, "reporter_id", None),
    )
    if ctx.user_id not in allowed:
        raise task_access.unreadable(task, ctx, f"Not authorized to comment on task {task_id}.")

    # `comment_id` is per-task (UniqueConstraint(task, comment_id)).
    # Wrap the count + insert in a transaction so concurrent inserts
    # can't collide on the same id. SELECT-then-INSERT is racy without
    # this; with the transaction the unique constraint will surface
    # any remaining race as a ToolError on .save().
    try:
        blocks = _wrap_blocknote(body_text, ctx)
        content_filter.check_for_tool(blocks, ctx.team_id)
        with transaction.atomic():
            next_id = next_task_comment_id(task.task_id)
            comment = TaskComments.objects.create(
                task=task,
                sender_id=ctx.user_id,
                comment_id=next_id,
                comment_body=blocks,
            )
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        # The model and the MCP caller read this; the database error
        # goes to the log with a reference (MIP-622).
        ref = log_failure("add_comment tool failed", e)
        raise ToolError(f"Failed to add comment (ref {ref}).")

    # Same post-write fan-out the REST endpoint runs: mirror into the v3
    # PM thread, raise mention + participant activities, push to anyone
    # away. Without it the row existed but told nobody — the comment was
    # missing from the thread entirely, and the assignee found out only
    # by opening the task. Best-effort inside; the comment is already
    # committed and must not be undone by an observer failing.
    fanout = fan_out_task_comment(comment)
    # No sockets handler relays a comment written here, so announce its activities to the
    # recipients' open apps ourselves (MIP-1660); the in-app write path does it in sockets.
    realtime_push.push_activities(fanout.activities)

    result = {
        "task_id": task_id,
        "comment_id": comment.comment_id,
        "__summary__": (f"Added comment #{comment.comment_id} to task {task.display_id}"),
    }
    # Undo (`agent/undo.py`): the comment as written, so it is deleted only while
    # nobody has edited it.
    if ctx.capture_undo and (image := comment_capture(task, comment)):
        result[UNDO_KEY] = image
    return result


ADD_COMMENT = Tool(
    name="add_comment",
    description=(
        "Add a comment to an existing task. REQUIRES USER "
        "APPROVAL — the user sees your proposed comment text before it's "
        "posted. Required: task_id, body_text. Use this when the user "
        "asks you to leave a note, post a comment, or reply on a task. "
        "Use `fetch_task` first if you need to read existing comments "
        "before composing yours."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "task_id": {
                "type": "INTEGER",
                "description": "Numeric task id to comment on.",
            },
            "body_text": {
                "type": "STRING",
                "description": (
                    "Comment body in markdown (headings, lists, **bold**, "
                    "*italic*, `code`, fenced code blocks, tables, links). "
                    "Keep it concise." + CHIP_SYNTAX_HINT
                ),
            },
        },
        "required": ["task_id", "body_text"],
    },
    run=_run,
    requires_approval=True,
)
