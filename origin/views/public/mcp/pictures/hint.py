"""`get_task` and `get_note` say when there are pictures and how to see them (MIP-4212).

An augment, run after the reader's access check. Only a text that has pictures changes, so the
hint costs nothing anywhere else.
"""

from __future__ import annotations

from typing import Any

from origin.search_engine.agent.tools import ToolContext
from origin.views.public.mcp.pictures.get_pictures import note_pictures, task_pictures


def _hint(found: list, call: str) -> dict[str, Any]:
    # Pictures on other sites are not counted: they are never sent.
    ours = [where for where, picture in found if picture.path]
    if not ours:
        return {}
    # A comment that is only a picture is not in `comments`, so the comments are named.
    ids = dict.fromkeys(str(w["comment_id"]) for w in ours if w["in"] == "comment")
    in_comments = f", some in comment(s) {', '.join(ids)}" if ids else ""
    return {
        "pictures": f"{len(ours)} picture(s){in_comments}. To see them call `get_pictures` with {call}."
    }


def with_task_picture_hint(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    task_id = payload.get("task_id")
    comment = payload.get("comment")
    if not isinstance(task_id, int):
        return payload
    if isinstance(comment, dict):  # `get_task(comment_id=...)`: that comment's alone
        call = f"`task_id` {task_id}, `comment_id` {comment['comment_id']}"
        return {**payload, **_hint(task_pictures(task_id, comment["comment_id"]), call)}
    return {**payload, **_hint(task_pictures(task_id), f"`task_id` {task_id}")}


def with_note_picture_hint(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    note_type, note_id = payload.get("note_type"), payload.get("note_id")
    if note_type not in ("personal", "task", "chat") or not isinstance(note_id, int):
        return payload
    call = f"`note_type` {note_type}, `note_id` {note_id}"
    return {**payload, **_hint(note_pictures(note_type, note_id), call)}
