"""A status change made through an app leaves a visible comment saying why (MIP-1997).

The rule. When a task's or milestone's STATUS is changed by the connector (the MCP tools and the public
REST API) or by the in-app assistant, the caller should say why, and Genos posts that reason as a normal
task comment in the caller's name: "Status: Open → Pending: waits for the release window". The reason
used to live only in an `update_tasks_bulk` rationale in the task's change history, so a task that
turned `Pending` or `Blocked` showed nobody why.

Not covered, on purpose: the web app's own endpoints (a person clicking a status is not asked to type
a reason), a status given when a task is CREATED (there is no old status), the automatic Open/Blocked
flip, the GitHub PR-merge close, and an undo.

One helper, called from the tool or view layer after its own permission check and never from a signal,
so a status written by anything else (the web app, the flip, `sync_backing_task`) posts nothing.

Why it is not a call to `add_comment`. That tool parses the whole text as markdown and resolves every
chip, so an `@name` in a reason would mention and notify a person. The reason is stored as ONE
paragraph (the same BlockNote shape `add_comment` stores, with the editor's trailing empty paragraph)
in which only two things are read (MIP-3506, `ReasonReferences`): references to tasks, milestones,
projects, notes and chats, with the writer's reading rights, and web links. A person or a group is
never resolved, so no mention node can be built; their link shows its label as plain text. Every
other character stays as typed. The comment is marked "made through the connected app" by the existing
`comment_record` signal (`metadata.via` from the current request's credential, or the in-app agent), so
no marker is added here.
"""

from __future__ import annotations

import re
import uuid
from functools import cache, partial
from typing import Any

from django.db import transaction

from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import content_filter
from origin.services.task_comment_fanout import fan_out_task_comment
from origin.services.task_comment_ids import next_task_comment_id

STATUS_REASON_MAX = 1000

# Same cleaning as `agent/approval_reason.clean` (copied, not imported: this module is used by the
# public API as well): tab / newline / line and paragraph separators become a space; other control
# characters and the bidirectional overrides are dropped.
_WHITESPACE_CONTROLS = re.compile(r"[\t\n\r  ]+")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f‪-‮⁦-⁩]")

_PARA_PROPS = {
    "textColor": "default",
    "textAlignment": "left",
    "backgroundColor": "default",
}


def clean_status_reason(raw: Any) -> str:
    """The reason as it may be stored: text only, one line, controls gone, trimmed. NOT capped: a
    reason that is too long is refused (`status_reason_error`), not cut."""
    if not isinstance(raw, str):
        return ""
    return _CONTROLS.sub("", _WHITESPACE_CONTROLS.sub(" ", raw)).strip()


def status_reason_error(
    old: str, new: str, raw_reason: Any, *, team_id: Any, arg: str = "reason"
) -> str | None:
    """Why this status change cannot go ahead, or None. Refused are a reason too long to be one
    comment, and one the check before sending refuses (`content_filter`): a missing reason is NOT
    refused, it earns a suggestion (`status_reason_suggestions`). Cutting a long reason would store
    words nobody wrote."""
    if old == new:
        return None
    reason = clean_status_reason(raw_reason)
    if len(reason) > STATUS_REASON_MAX:
        return (
            f"`{arg}` is too long ({len(reason)} characters; at most {STATUS_REASON_MAX}): "
            "one or two sentences. Nothing was changed."
        )
    if refusal := content_filter.check_text(reason, team_id=team_id):
        return f"`{arg}`: {refusal.sentence} Nothing was changed."
    return None


STATUS_REASON_MESSAGE = (
    "The status changed ({old} \u2192 {new}) but no `{arg}` was given, so the task shows nobody why. "
    "Add a comment saying why: Closed = what shipped; Rejected = why it will not be done; Pending or "
    "Blocked = what is missing, who does what by when, and what happens next; reopened = why."
)


def status_reason_suggestions(
    old: str, new: str, raw_reason: Any, *, arg: str = "reason"
) -> list[dict[str, Any]]:
    """The `suggestions` list for a status change made without a reason (MIP-1997), else [].

    Decision (Ken, 2026-11-22, "Decision: Genos guides agents with suggestions in tool replies, not
    hard rejections" on MIP-2014): the change goes ahead and the reply says what was forgotten. Same
    shape as the organize suggestions of MIP-2015 (`kind`, `message`, `candidates`), so a caller
    reads one `suggestions` key; `candidates` is empty, there is nothing to pick from."""
    if old == new or clean_status_reason(raw_reason):
        return []
    return [
        {
            "kind": "status_reason",
            "message": STATUS_REASON_MESSAGE.format(old=old, new=new, arg=arg),
            "candidates": [],
        }
    ]


def status_reason_not_posted(status: str) -> dict[str, Any]:
    """The `suggestions` entry for a reason sent with no change of status (MIP-4293)."""
    return {
        "kind": "status_reason",
        "message": (
            f"`reason` was not posted: the status is still {status}, and a reason is posted only "
            "when `status` changes. To say it on the task, call `add_comment`."
        ),
        "candidates": [],
    }


def status_comment_text(old: str, new: str, reason: str) -> str:
    return f"Status: {old} → {new}: {reason}"


# What a reference in a reason may point at. `user:` and `group:` are not here: a mention node would
# notify them. Nor `todo:`, a person's own to-do whose title others must not read.
_REFERABLE = ("task:", "display:", "milestone:", "project:", "note:", "chat:")


class ReasonReferences:
    """The chips and links of the reasons of ONE call, each reference read once: a bulk change posts
    up to thirty comments that often name the same things."""

    def __init__(self, *, team_id: Any, user_id: Any):
        # Here, not at module level: the agent's tools package imports the tools that import this.
        from origin.search_engine.agent.tools.blocknote_md import reference_inline
        from origin.search_engine.agent.tools.entity_chips import chip_resolver
        from origin.search_engine.agent.tools.entity_links import resolve_note_entity_link

        self._inline = reference_inline
        self._team = team_id  # a task row can have none: then nothing is looked up
        self._chip = chip_resolver(team_id=str(team_id), user_id=str(user_id))
        self._link = cache(
            partial(resolve_note_entity_link, team_id=str(team_id), user_id=str(user_id))
        )

    def inline(self, line: str) -> list[dict[str, Any]]:
        def referable(token: str) -> bool:
            return bool(self._team) and token.startswith(_REFERABLE)

        return self._inline(
            line,
            chips=lambda token: self._chip(token) if referable(token) else None,
            resolver=lambda token: self._link(token) if referable(token) else None,
        )


def _paragraph(content: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "type": "paragraph",
        "props": dict(_PARA_PROPS),
        "content": content,
        "children": [],
    }


def post_comment_line(
    *,
    task_id: int,
    actor_id: str,
    line: str,
    references: ReasonReferences,
    notify_participants: bool = True,
) -> TaskComments:
    """Post one line as `actor_id`'s comment, its task ids as chips, and tell the task's people as
    any comment of theirs does (the tidy report's "mark as the same", MIP-4100). Call it inside a
    transaction; the fan-out runs after commit."""
    comment = TaskComments.objects.create(
        task_id=task_id,
        sender_id=actor_id,
        comment_id=next_task_comment_id(task_id),
        comment_body=[_paragraph(references.inline(line)), _paragraph([])],
    )
    transaction.on_commit(
        lambda: fan_out_task_comment(comment, notify_participants=notify_participants)
    )
    return comment


def locked_status_change(task_id: int, new: str) -> tuple[str, str] | None:
    """`(status now, new)` read under the task row's lock, or None when the task already has `new`.

    The caller read the status a moment before its transaction. Two callers setting the same status at the
    same moment both read it, and both would post "Status: Open → Closed": the second finds the
    status already set and posts nothing, and one that lost a race to a DIFFERENT status names the
    status it really replaced. Call it first thing inside the caller's `transaction.atomic()`, before
    the status is written (the lock is held to the end of that transaction)."""
    current = (
        TaskMaster.objects.select_for_update()
        .filter(task_id=task_id)
        .values_list("status", flat=True)
        .first()
    )
    if current is None or current == new:
        return None
    return (current, new)


def post_status_change_comment(
    *,
    task_id: int,
    actor_id: str,
    old: str,
    new: str,
    reason: Any,
    references: ReasonReferences | None = None,
) -> TaskComments | None:
    """Post "Status: <old> → <new>: <reason>" on the task as `actor_id`. None when nothing changed
    or no reason was given.

    Call it inside the same `transaction.atomic()` as the status write, so a status never lands
    without its comment (and a rolled-back bulk batch leaves no comments). The thread mirror and the
    live push run after commit. Participants (assignee, collaborators, earlier commenters) are NOT
    notified: the status change is already on the task, and a bulk change of twenty tasks should not
    ping twenty people; the comment still appears in the task's thread and its comment list.

    A caller that posts several reasons passes one `references` for all of them.
    """
    reason = clean_status_reason(reason)
    if old == new or not reason:
        # No reason given: the change stands and the reply suggests one; a comment with nothing
        # after the colon would only repeat the history.
        return None
    with transaction.atomic():
        task = TaskMaster.objects.only("task_id", "team_id").get(task_id=task_id)
        references = references or ReasonReferences(team_id=task.team_id, user_id=actor_id)
        prefix = {"type": "text", "text": status_comment_text(old, new, ""), "styles": {}}
        comment = TaskComments.objects.create(
            task=task,
            sender_id=actor_id,
            comment_id=next_task_comment_id(task_id),
            comment_body=[_paragraph([prefix, *references.inline(reason)]), _paragraph([])],
        )
    transaction.on_commit(lambda: fan_out_task_comment(comment, notify_participants=False))
    return comment
