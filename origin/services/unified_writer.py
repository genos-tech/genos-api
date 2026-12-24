"""The task-comment mirror: a `TaskComments` row shows in its task's chat thread as a unified
`Message`, a reply under the task card in the project's PM channel. This module makes, edits and
tombstones that row, and makes the task card first when the task has none.

- The mirror's id is derived from `(task_id, comment_id)` (`task_comment_message_uuid`), so making
  it again is a no-op.

- The `TaskComments` row is the source of truth: every function here catches and logs its own
  errors, so the caller's save never fails because of the mirror.

- `write_task_comment_as_thread_reply` does nothing while `settings.UNIFIED_MESSAGING_DUAL_WRITE`
  is off, unless the caller passes `bypass_flag=True`. The edit and the delete do not read it.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Optional

from django.conf import settings
from django.db import transaction
from django.db.models import F

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    Message,
)
from origin.services import (
    message_tombstone,
    message_via,
    realtime_push,
    task_card,
    task_card_post,
    thread_summary_cleanup,
)
from origin.services.activity_suppression import activity_suppressed

logger = logging.getLogger(__name__)

# Deterministic UUIDv5 namespace for task-comment → v3 thread-reply rows.
# `uuid5(NS, f"{task_id}-{comment_id}")` is stable for the lifetime of a
# comment, so re-running the backfill (or the dual-write retrying on a
# transient failure) idempotently collides on the existing Message row
# instead of creating duplicates.
_TASK_COMMENT_UUID_NS = uuid.UUID("3e4c8b1d-7f2a-4e9c-9b6d-5a1f8e2d3c4b")


def task_comment_message_uuid(task_id: int, comment_id: int) -> uuid.UUID:
    """Deterministic v3 `Message.id` for a (task_id, comment_id) pair.

    Used for both the dual-write at create time and the backfill. The
    fixed namespace + stable input means every caller for the same pair
    lands at the same UUID, which gives natural idempotency via the
    `Message.id` primary key.
    """
    return uuid.uuid5(_TASK_COMMENT_UUID_NS, f"{int(task_id)}-{int(comment_id)}")


# ---- Helpers ----------------------------------------------------------------


def _is_enabled() -> bool:
    """Whether `UNIFIED_MESSAGING_DUAL_WRITE` is on."""
    return bool(getattr(settings, "UNIFIED_MESSAGING_DUAL_WRITE", False))


def _body_text_from_body(body: Any) -> str:
    """Best-effort `body_text` for the unified `Message`. Mirrors the
    backfill's logic so dual-written rows look the same as backfilled
    rows."""
    if not body:
        return ""
    try:
        # `generate_first_line` lives next to the legacy views and
        # accepts a single BlockNote block dict — same as how the
        # backfill computes it.
        from origin.views.chat.modules.common import generate_first_line

        return generate_first_line.get(body[0]) or ""
    except Exception:  # noqa: BLE001  — best effort, mirror only
        return ""


# ---- Public writers ---------------------------------------------------------


def _header_content(task_id, sender_id, title) -> tuple[list, str, dict]:
    """The body, preview text and metadata of a lazily made task header: the task's full card,
    or, should building it fail, a bare title (a comment must never be lost to its card)."""
    try:
        parts = task_card_post.header_parts(task_id, language_of=sender_id)
        if parts is not None:
            return parts
    except Exception:  # noqa: BLE001
        logger.warning("[unified_writer] card build failed task=%s", task_id, exc_info=True)
    title = title or "Task"
    heading = {
        "type": "heading",
        "props": dict(task_card.CARD_HEADING_PROPS),
        "content": [{"type": "text", "text": f"🧾 {title}", "styles": {}}],
        "children": [],
    }
    return [heading], title, {"taskId": task_id}


def write_task_comment_as_thread_reply(
    *,
    task_id: int,
    comment_id: int,
    sender_id: Optional[str],
    body: list,
    project_id: Optional[int] = None,
    bypass_flag: bool = False,
    announce_header: bool = False,
) -> Optional[Message]:
    """Mirror a legacy `TaskComments` row as a v3 thread-reply `Message`
    under the PM task header.

    Task comments historically lived in their own `TaskComments` table,
    separate from `PMMessages`/`PMThreadMessages`. The v3 unified model
    treats thread replies as `Message` rows with `is_thread_reply=True`
    + `parent_id = <task header UUID>`. Bridging the two lets PM task
    threads render comments alongside any other thread replies, without
    a parallel comments-only endpoint.

    Idempotency: `Message.id` is `uuid5(NS, "{task_id}-{comment_id}")`.
    Re-running the backfill (or the dual-write retrying on a transient
    network failure) collides on the existing PK and is a no-op via
    `get_or_create`.

    `project_id`: when known at the call site, passing it skips a
    `TaskMaster` lookup. `repair_task_comment_mirrors` and the demo
    seeder always know the project; the live dual-write path can pass it
    from the request or omit it.

    `bypass_flag`: the dual-write entry points all gate on the
    `UNIFIED_MESSAGING_DUAL_WRITE` setting, but the comment fan-out, the
    demo seeder and `repair_task_comment_mirrors` run regardless of that
    runtime flag. They pass `True`.

    `announce_header`: tell open chats about a card this call had to make. Only a comment
    someone just wrote asks for it: an import or a seeder would push one per old task.

    Returns the created/found Message on success, None on any failure.
    Never raises — the caller's legacy `TaskComments` save is the
    source of truth and must not be affected by mirror failures.
    """
    if not bypass_flag and not _is_enabled():
        return None
    try:
        # Resolve the PM channel for this task. Each project has one
        # PM channel (kind=3, legacy_chat_id=project_id). When the
        # caller didn't pass project_id, walk through the TaskMaster
        # FK.
        if project_id is None:
            from origin.models.task.task_models import TaskMaster

            try:
                task = TaskMaster.objects.only("project_id").get(task_id=task_id)
            except TaskMaster.DoesNotExist:
                logger.warning(
                    "[unified_writer] task_comment mirror: task_id=%s not found",
                    task_id,
                )
                return None
            project_id = task.project_id
            if project_id is None:
                logger.warning(
                    "[unified_writer] task_comment mirror: task_id=%s has no project",
                    task_id,
                )
                return None

        channel = Channel.objects.filter(
            kind=ChannelKind.PM, legacy_chat_id=int(project_id)
        ).first()
        if channel is None:
            logger.warning(
                "[unified_writer] task_comment mirror: no PM Channel for project_id=%s",
                project_id,
            )
            return None

        # Find the task-card header Message (the v3 thread root). Each
        # PM task has exactly one top-level Message with `task_id` set.
        parent = (
            Message.objects.filter(
                channel=channel,
                task_id=task_id,
                is_thread_reply=False,
            )
            .only("id", "reply_count", "body")
            .order_by("seq")
            .first()
        )
        if parent is None:
            # Lazily create the PM task-card header. Headerless tasks —
            # sub-tasks, tasks predating the PM-card feature, or ones whose
            # create-time card send failed (it's best-effort + swallowed on
            # the client) — otherwise have nothing for the comment to thread
            # under, so this returns None and the ENTIRE comment fan-out
            # (assignee + collaborators + prior commenters) silently notifies
            # no one. That's why task comments failed to notify while
            # milestones (which always post a header) worked.
            #
            # The header is the task's full card (MIP-2483), built where every card is
            # (`task_card_post.header_parts`); posted silently, with no `MessageMention` rows
            # and no activity, so a comment on an old task notifies who it always did and puts
            # nobody's old card in their list of mentions. Sender is the task's reporter (the card's
            # author), never the commenter.
            from origin.models.task.task_models import TaskMaster

            task_row = (
                TaskMaster.objects.only("reporter_id", "assignee_id", "title")
                .filter(task_id=task_id)
                .first()
            )
            if task_row is None:
                logger.warning(
                    "[unified_writer] task_comment mirror: task_id=%s not found "
                    "for lazy header creation",
                    task_id,
                )
                return None
            header_sender = task_row.reporter_id or task_row.assignee_id or sender_id
            # Not `body`: that is the COMMENT's, which the reply below carries.
            card_body, card_text, card_metadata = _header_content(
                task_id, header_sender, task_row.title
            )
            with transaction.atomic():
                # Lock the channel + re-check under it: the task's own card may
                # land between the lookup above and here, so we must not insert
                # a duplicate header.
                Channel.objects.select_for_update().filter(pk=channel.pk).first()
                parent = (
                    Message.objects.filter(channel=channel, task_id=task_id, is_thread_reply=False)
                    .only("id", "reply_count", "body")
                    .order_by("seq")
                    .first()
                )
                if parent is None:
                    header_seq = (
                        Message.objects.filter(channel=channel)
                        .order_by("-seq")
                        .values_list("seq", flat=True)
                        .first()
                        or 0
                    ) + 1
                    parent = Message.objects.create(
                        channel=channel,
                        seq=header_seq,
                        sender_id=header_sender,
                        body=card_body,
                        body_text=card_text,
                        task_id=task_id,
                        is_thread_reply=False,
                        metadata=card_metadata,
                        reply_count=0,
                    )
                    # Chats that are open see the new card now, not at their next sync.
                    if announce_header and not activity_suppressed():
                        realtime_push.push_message(parent, realtime_push.CREATED)
                    logger.info(
                        "[unified_writer] lazily created PM task-card header for "
                        "headerless task_id=%s in channel %s",
                        task_id,
                        channel.id,
                    )
        elif task_card_post.is_title_only(parent.body):
            # A bare header from before MIP-2483: make it the full card.
            task_card_post.schedule_refresh(task_id=task_id)

        deterministic_id = task_comment_message_uuid(task_id, comment_id)

        # `seq` is per-channel; for thread replies we still need a unique
        # seq. Allocate the next `max(seq)+1` under a transaction that
        # locks the CHANNEL row.
        with transaction.atomic():
            existing = Message.objects.filter(id=deterministic_id).first()
            if existing is not None:
                return existing
            # Lock the always-present Channel row to serialize seq
            # allocation. The prior `select_for_update().filter(channel=...)`
            # locked the matching MESSAGE rows — of which there are NONE on
            # a channel whose first message is this comment — so two
            # concurrent first-replies both read seq=0, both inserted seq=1,
            # and collided on the `(channel, seq)` unique constraint; the
            # broad `except` below then silently dropped the mirror. Locking
            # the channel row (as `message_views._allocate_seq_and_create_
            # message` does) serializes the allocation even when empty.
            Channel.objects.select_for_update().filter(pk=channel.pk).first()
            next_seq = (
                Message.objects.filter(channel=channel)
                .order_by("-seq")
                .values_list("seq", flat=True)
                .first()
                or 0
            ) + 1
            msg = Message.objects.create(
                id=deterministic_id,
                channel=channel,
                seq=next_seq,
                sender_id=sender_id,
                body=body or [],
                body_text=_body_text_from_body(body),
                task_id=task_id,
                parent=parent,
                thread_root=parent,
                is_thread_reply=True,
                # Whether AI wrote this comment (MIP-1570, MIP-3517): the kind and family only,
                # the form the whole channel may read.
                metadata=message_via.stamped({"taskCommentId": int(comment_id)}),
                reply_count=0,
            )
            # Atomically increment the parent's reply_count. Using
            # F() avoids the read-modify-write race against concurrent
            # comment creates.
            #
            # Also bump ts_updated_at: `.update()` skips the `auto_now`,
            # and the FE syncs top-level messages incrementally via
            # `?since=ts_updated_at`. Without this the task-header row is
            # never re-served after a comment, so a cached bubble keeps its
            # stale `taskCommentCount` chip until a full resync. The
            # direct-reply path (`message_views`) already bumps it via
            # `.save(update_fields=[..., "ts_updated_at"])`; match that.
            from django.utils import timezone

            Message.objects.filter(id=parent.id).update(
                reply_count=F("reply_count") + 1,
                ts_updated_at=timezone.now(),
            )
        return msg
    except Exception:  # noqa: BLE001
        logger.exception(
            "[unified_writer] write_task_comment_as_thread_reply failed: task=%s comment=%s",
            task_id,
            comment_id,
        )
        return None


def update_task_comment_thread_reply(
    *,
    task_id: int,
    comment_id: int,
    body: list,
) -> Optional[Message]:
    """Carry an edit of a `TaskComments` row over to its v3 mirror.

    The PM task thread renders a task comment only through the mirror, so an
    edit that stops at the comment row leaves the old text in the thread for
    good (MIP-946). Like the thread's own edit (`MessageDetailView.patch`), this
    sets the body, its plain text and `edited_at`; `ts_updated_at` moves with the
    save, which is what a client syncing the thread by `?since=` sees.

    Only a live mirror is touched: a comment with none (older than the thread,
    or never mirrored) has nothing to update, and a tombstoned one stays
    deleted. Returns the mirror when this call updated it, else None. Never
    raises: the caller's `TaskComments` row is the source of truth and must not
    be affected by a mirror failure.
    """
    from django.utils import timezone

    try:
        with transaction.atomic():
            # Locked from the read to the save, so a delete waits for this edit, or this edit
            # for it and then finds no live row (MIP-3637).
            msg = (
                Message.objects.select_for_update(no_key=True)
                .filter(id=task_comment_message_uuid(task_id, comment_id), deleted_at__isnull=True)
                .first()
            )
            if msg is None:
                return None
            old_body, old_body_text = msg.body, msg.body_text
            msg.body = body or []
            msg.body_text = _body_text_from_body(body)
            msg.edited_at = timezone.now()
            update_fields = ["body", "body_text", "edited_at", "ts_updated_at"]
            # The stamp says who wrote the text that is there now (MIP-1570): this edit's writer
            # replaces the old one's, and a person's edit leaves none.
            metadata = message_via.stamped(msg.metadata)
            if metadata != (msg.metadata or {}):
                msg.metadata = metadata
                update_fields.append("metadata")
            msg.save(update_fields=update_fields)
            thread_summary_cleanup.forget_edited_message(
                msg, old_body=old_body, old_body_text=old_body_text
            )
        return msg
    except Exception:  # noqa: BLE001
        logger.exception(
            "[unified_writer] update_task_comment_thread_reply failed: task=%s comment=%s",
            task_id,
            comment_id,
        )
        return None


def soft_delete_task_comment_as_thread_reply(
    *,
    task_id: int,
    comment_id: int,
) -> bool:
    """Tombstone the v3 mirror of a soft-deleted `TaskComments` row.

    The inverse of `write_task_comment_as_thread_reply`. Without it a
    deleted comment stays visible in the PM task thread, which renders
    comments exclusively through the mirror.

    Semantics match the v3 `MessageDetailView.delete`: set `deleted_at` and
    clear the text (`message_tombstone`, MIP-1784), decrement the
    parent's `reply_count` (floored at 0 so a double-delete can't
    underflow), and bump the parent's `ts_updated_at` so the FE's
    `?since=` message delta re-serves the task-header row and its
    `taskCommentCount` chip re-annotates.

    Idempotent: an already-tombstoned (or never-mirrored) comment is a
    no-op returning False, so the parent's `reply_count` is only ever
    decremented once per comment.

    Returns True when this call tombstoned the mirror. Never raises —
    the caller's legacy `TaskComments` row is the source of truth and
    must not be affected by mirror failures.
    """
    from django.utils import timezone

    try:
        deterministic_id = task_comment_message_uuid(task_id, comment_id)
        with transaction.atomic():
            msg = Message.objects.filter(id=deterministic_id).first()
            if msg is None:
                return False
            if msg.deleted_at is not None:
                # Already a tombstone: nothing to count down. One an older delete left with its
                # text is cleaned (MIP-1784); a clean one is not written.
                message_tombstone.tombstone_message(msg)
                return False
            # Flag and text together (MIP-1784), the same as a chat delete.
            if not message_tombstone.tombstone_message(msg):
                return False
            if msg.parent_id is not None:
                Message.objects.filter(pk=msg.parent_id, reply_count__gt=0).update(
                    reply_count=F("reply_count") - 1,
                    ts_updated_at=timezone.now(),
                )
        return True
    except Exception:  # noqa: BLE001
        logger.exception(
            "[unified_writer] soft_delete_task_comment_as_thread_reply failed: task=%s comment=%s",
            task_id,
            comment_id,
        )
        return False
