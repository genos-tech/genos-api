"""`list_tasks` with `task_ids` and `latest_comment` (MIP-4223): where several named tasks stand.

A session that resumes work over a dozen tasks wants each one's status and what was said last, and
`get_task` for each is a dozen whole tasks. Both arguments are on MCP only; the in-app agent's
`list_tasks` is what it was.

The rows are the ones `list_tasks` already allowed the caller to see, so the comments read here are
of readable tasks, and their words are the ones `get_task` shows. One query for the comments and one
for the authors' names, whatever the number of rows.
"""

from __future__ import annotations

from typing import Any

from origin.models.task.task_models import TaskComments
from origin.search_engine.agent.label_acl import LabelAccess
from origin.search_engine.agent.tools.base import ToolContext, ToolError, wrap_workspace_content
from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown
from origin.search_engine.text_extraction import extract_text
from origin.views.public.mcp.resolve import resolve_task_ref

MAX_TASK_IDS = 50
#: The comment text of one answer, shared by its rows; one comment's most and least.
BUDGET = 16_000
MOST = 1_500
LEAST = 200
_MAX_ID = 2**31 - 1
_UNSEEN = "unseen"

TASK_IDS_SCHEMA = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        f"Only these tasks (at most {MAX_TASK_IDS}): display ids (PRJ-123), Genos URLs or "
        "numeric ids."
    ),
}
ARG = {
    "latest_comment": {
        "type": "boolean",
        "description": (
            "Add each row's newest comment (`latest_comment`: text, author, date). A long one "
            "is cut: `get_task` has it whole. Default false."
        ),
    }
}


def prepare(args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """The references in `task_ids` as numeric ids. One that names nothing the caller can open is
    set aside for `not_listed`, so one stale reference does not lose the rest."""
    refs = args.get("task_ids")
    if refs is None:
        return args
    if isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs, list) or not refs:
        raise ToolError("`task_ids` must be a list of task references such as PRJ-123.")
    if len(refs) > MAX_TASK_IDS:
        raise ToolError(f"`task_ids` takes at most {MAX_TASK_IDS} tasks a call.")
    asked: list[tuple[str, int | None]] = []
    for ref in refs:
        try:
            task_id = resolve_task_ref(ref, ctx.team_id, ctx.user_id, shared=True)
        except ToolError:
            task_id = None
        if task_id is not None and not 0 < task_id <= _MAX_ID:
            task_id = None
        asked.append((str(ref)[:200], task_id))
    mcp_args[_UNSEEN] = asked
    return {**args, "task_ids": [i for _ref, i in asked if i is not None]}


def _common_length(lengths: list[int]) -> int:
    """The longest cut, between `LEAST` and `MOST`, that keeps all the texts inside `BUDGET`."""
    low, high = LEAST, MOST
    while low < high:
        middle = (low + high + 1) // 2
        if sum(min(n, middle) for n in lengths) <= BUDGET:
            low = middle
        else:
            high = middle - 1
    return low


def with_latest_comments(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    rows = payload.get("tasks")
    if not isinstance(rows, list):
        return payload
    out = dict(payload)
    asked = mcp_args.get(_UNSEEN)
    # Only a whole list can say what is missing: on a page of several, a task may be on another.
    if asked and not payload.get("has_more") and not args.get("cursor"):
        listed = {row.get("task_id") for row in rows}
        missing = [ref for ref, task_id in asked if task_id not in listed]
        if missing:
            out["not_listed"] = missing
            out["not_listed_because"] = (
                "Not found, not yours to see, deleted, or left out by another filter."
            )
    wanted = mcp_args.get("latest_comment")
    if not (wanted is True or str(wanted).lower() == "true") or not rows:
        return out
    newest = {
        task_id: (comment_id, sender_id, sent, body)
        for task_id, comment_id, sender_id, sent, body in TaskComments.objects.filter(
            task_id__in=[row["task_id"] for row in rows], is_deleted=False
        )
        .order_by("task_id", "-ts_sent_at", "-comment_id")
        .distinct("task_id")
        .values_list("task_id", "comment_id", "sender_id", "ts_sent_at", "comment_body")
    }
    texts = {
        task_id: (blocks_to_markdown(body) or extract_text(body)).strip()
        for task_id, (_id, _sender, _sent, body) in newest.items()
    }
    names = LabelAccess(ctx).usernames([str(c[1]) for c in newest.values() if c[1]])
    limit = _common_length([len(t) for t in texts.values()])
    out["tasks"] = []
    for row in rows:
        found = newest.get(row["task_id"])
        if found is None:
            out["tasks"].append({**row, "latest_comment": None})
            continue
        comment_id, sender_id, sent, _body = found
        text = texts[row["task_id"]]
        comment: dict[str, Any] = {
            "comment_id": comment_id,
            # A comment with no sender is Genos's own note (a merged pull request).
            "by": wrap_workspace_content(names.get(str(sender_id), "someone"))
            if sender_id
            else "Genos",
            "at": sent.isoformat() if sent else None,
            "text": wrap_workspace_content(
                text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
            ),
        }
        if len(text) > limit:
            comment["cut"] = True
        out["tasks"].append({**row, "latest_comment": comment})
    return out
