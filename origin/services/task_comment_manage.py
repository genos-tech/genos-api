"""Edit and delete a task comment: what the page and the agent share (MIP-880).

A task comment is a `TaskComments` row, and the PM task thread shows it through
a mirror `Message`. Changing one without the other leaves the two places the
same comment appears disagreeing, so both are kept here, once. The REST view
(`TaskCommentsView.delete`) and the agent's `delete_comment` tool call the same
delete; the agent's `update_comment` calls the edit, which also notifies anyone
the edit newly @-mentions, as a new comment would.
"""

from __future__ import annotations

import logging
from typing import Any

from django.db import transaction
from django.utils import timezone

from origin.models.task.task_ai_ask_models import TaskAiAsk
from origin.models.task.task_models import TaskComments
from origin.search_engine.purge import purge_task_comment
from origin.services import realtime_push, unified_writer, v3_activity
from origin.services.task_comment_fanout import mentioned_ids, task_team_id
from origin.services.webpush_dispatch import schedule_push_for_activities

logger = logging.getLogger(__name__)


def live_comment_count(task_id: int) -> int:
    """The task's comments that have not been deleted. The page sets its chip
    from this number, so it must be counted after a delete, not before."""
    return TaskComments.objects.filter(task=task_id, is_deleted=False).count()


def soft_delete_comment(comment: TaskComments, *, index_after_commit: bool = False) -> int:
    """Soft-delete one comment, and return the task's live comment count.

    Soft, not hard: `comment_id` is a per-task sequence taken from a row COUNT
    when a comment is added, so removing the row would make the next comment
    reuse the id. Flipping `is_deleted` also drives the `comment_record` signal
    (a COMMENT_DELETED activity), and every live-comment reader already filters
    on the flag. The text goes in the same save (`comment_body` to `[]`, MIP-1784), and
    the mirror's with it: nothing brings a deleted comment back, so nothing needs it.
    Idempotent: deleting a deleted comment writes no second history row; one deleted before
    the text was cleared is cleaned (without the signal, the history already says deleted).
    `index_after_commit` is for a caller that has a transaction open around this: the search index
    is then changed once that has committed.
    """
    newly_deleted = not comment.is_deleted
    if newly_deleted:
        # `ts_updated_at` is `auto_now`, so it must be listed for the save to
        # refresh it.
        comment.is_deleted = True
        comment.comment_body = []
        comment.save(update_fields=["is_deleted", "comment_body", "ts_updated_at"])
        # An ask keeps its own copy of the words (MIP-4335): it goes with them.
        TaskAiAsk.objects.filter(task_id=comment.task_id, comment_id=comment.comment_id).delete()
        # Tombstone the v3 mirror too: the PM task thread renders comments only
        # through it, so skipping this leaves the deleted comment on screen.
        unified_writer.soft_delete_task_comment_as_thread_reply(
            task_id=int(comment.task_id), comment_id=int(comment.comment_id)
        )
        # Best-effort: drop the comment's chunk from OpenSearch now. The
        # `ts_updated_at` bump also marks the task dirty for the incremental
        # reindexer, which re-chunks without it.
        if index_after_commit:
            task_id, comment_id = comment.task_id, comment.comment_id
            transaction.on_commit(lambda: purge_task_comment(task_id, comment_id), robust=True)
        else:
            purge_task_comment(comment.task_id, comment.comment_id)
    elif comment.comment_body:
        # Deleted before the text was cleared: blank it, and stamp it (`update` skips `auto_now`)
        # so a client holding the row, and the search reindexer, see the change.
        comment.comment_body = []
        comment.ts_updated_at = timezone.now()
        TaskComments.objects.filter(pk=comment.pk).update(
            comment_body=[], ts_updated_at=comment.ts_updated_at
        )
        unified_writer.soft_delete_task_comment_as_thread_reply(
            task_id=int(comment.task_id), comment_id=int(comment.comment_id)
        )
    count = live_comment_count(comment.task_id)
    if newly_deleted:
        # Counted after the delete: the app SETs its chip from this number.
        realtime_push.push_task_comment(
            comment.task_id,
            comment.comment_id,
            realtime_push.DELETED,
            task_comment_count=count,
        )
    return count


def lock_live_comment(comment: TaskComments) -> TaskComments | None:
    """`comment`'s row, read again and locked until the transaction ends; None when it has been
    deleted. An edit saves what this returns, so that it and a delete take turns (MIP-3637), and
    updates the thread's copy before it commits, so that two edits do too (MIP-3656)."""
    return (
        TaskComments.objects.select_for_update(no_key=True)
        .filter(pk=comment.pk, is_deleted=False)
        .first()
    )


def edit_comment(comment: TaskComments, body: list[dict[str, Any]]) -> list[str] | None:
    """Replace a comment's body, carry the edit to the thread, and notify.

    Returns the ids of the people this edit newly @-mentioned (they are
    notified as a new comment would notify them); people who were already
    mentioned are not told twice. Nothing after the save can undo it: the
    mirror and the notifications are best-effort. None, and nothing written,
    when the comment has been deleted since it was read.
    """
    team_id = task_team_id(comment.task_id)
    with transaction.atomic():
        comment = lock_live_comment(comment)
        if comment is None:
            return None
        before = mentioned_ids(comment.comment_body, team_id)
        comment.comment_body = body
        comment.save(update_fields=["comment_body", "ts_updated_at"])
        mirror = unified_writer.update_task_comment_thread_reply(
            task_id=int(comment.task_id), comment_id=int(comment.comment_id), body=body
        )
    realtime_push.push_task_comment(comment.task_id, comment.comment_id, realtime_push.EDITED)

    added = sorted(mentioned_ids(body, team_id) - before)
    if not added or mirror is None or mirror.sender is None:
        return []
    try:
        activities = v3_activity.create_mention_activities(
            message=mirror,
            mentioned_user_ids=added,
            actor=mirror.sender,
            skip_actor=False,
        )
        schedule_push_for_activities(list(activities))
        # Only the agent's and MCP's `update_comment` edit here, with no sockets handler to
        # relay the new mentions, so announce them to the recipients' open apps (MIP-1660).
        realtime_push.push_activities(list(activities))
    except Exception as exc:  # noqa: BLE001 — the edit is already saved
        logger.warning("task-comment edit mention fan-out failed: %s", exc)
    return added
