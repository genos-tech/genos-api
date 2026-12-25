"""Sending, editing and deleting a chat message: one function for each (MIP-3515).

The app's endpoints (`views/chat/message_views`) call these, and so must any other writer
that acts for a person: pass that person as `actor`, and membership, sender, owner, archive
and view-only rules are asked about them, with or without a web request.

A chat the actor is not in, and a message in one, raise `Http404`. Every other refusal
raises `ChatWriteRefused` with the body and status the endpoints answer.

What stays with the caller:

* live delivery to open screens. The app's sends, edits and deletes are relayed by
  genos-sockets, so nothing here pushes them;
* shaping an answer for whoever reads it (`message_mention_view`, the mentions of people
  outside the chat).

The message writer itself and the helpers it needs live in `message_views`, which other
server writers import; they are imported inside the functions, because that module imports
this one.
"""

from __future__ import annotations

from typing import NamedTuple

from django.db import transaction
from django.http import Http404
from django.utils import timezone

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    Message,
    MessageMention,
    seen_q,
)
from origin.services import (
    chat_drafts,
    deleted_message_files,
    message_tombstone,
    message_via,
    thread_summary_cleanup,
    undelivered,
    v3_activity,
)
from origin.services.archive import archived_channel_response
from origin.services.channel_scope import is_chat_member
from origin.services.content_filter import REFUSED_STATUS, check_text
from origin.services.deleted_account_channel_owners import acts_as_owner
from origin.views.utils.scope_guards import can_name_task

BODY_REFUSAL = "body must be a non-empty list of blocks."
COMMENT_COPY_REFUSAL = "This is a task comment. Edit or delete it on the task."

# The keys of `metadata` that describe a task. A member's message keeps them only with a task it
# may name (`_checked_task_metadata`).
TASK_METADATA_KEYS = ("taskId", "displayId", "taskStatus")


class ChatWriteRefused(Exception):
    """A write the actor may not make, or one that does not make sense."""

    def __init__(self, payload: dict, status: int):
        super().__init__(payload.get("error"))
        self.payload = payload
        self.status = status


def _refuse(error: str, status: int = 400):
    raise ChatWriteRefused({"error": error}, status)


def _refuse_comment_copy(message: Message) -> None:
    """A task comment's copy in the project chat is changed on the task, which keeps both."""
    if v3_activity.is_task_comment(message):
        _refuse(COMMENT_COPY_REFUSAL, 409)


def _ensure_writable(channel: Channel, actor) -> None:
    """An archived chat takes no writes until restored (MIP-1693), and a view-only share none."""
    if response := archived_channel_response(channel, actor.id):
        raise ChatWriteRefused(response.data, response.status_code)


def _checked_task_metadata(actor, channel: Channel, metadata: dict) -> dict:
    """`metadata` as `actor` may send it to `channel`.

    `metadata.taskId` links the message to a task, and the whole chat then reads that task's
    display id and status. So it has to be a task of the chat's own team that `actor` can open,
    and in a project chat a task of that project: there a task message is the task's card or sits
    under it. Otherwise the message is taken without `TASK_METADATA_KEYS`, hence with no task.

    For what a member sends. The server's own writers (`task_card_post`, the task comment
    mirror) build these keys from the task's row and do not come through here.
    """
    if not any(key in metadata for key in TASK_METADATA_KEYS):
        return metadata
    try:
        task_id = int(metadata.get("taskId"))
    except (TypeError, ValueError, OverflowError):
        task_id = None
    if task_id is not None:
        in_project = {"project_id": channel.project_id} if channel.kind == ChannelKind.PM else {}
        if can_name_task(task_id, actor.id, channel.team_id, **in_project):
            # Stored as the number that was checked, however it was written.
            return {**metadata, "taskId": task_id}
    return {key: value for key, value in metadata.items() if key not in TASK_METADATA_KEYS}


def member_message(message_id, user_id, queryset=None) -> Message:
    """The message, when `user_id` is in its chat; else `Http404` (no existence leak)."""
    if queryset is None:
        # The stored row, for a write: `Message.seen_by` is what a reader is shown.
        queryset = Message.all_rows.filter(seen_q(user_id)).select_related("channel", "sender")
    try:
        message = queryset.get(id=message_id)
    except Message.DoesNotExist:
        raise Http404("Message not found.")
    if not is_chat_member(message.channel_id, user_id):
        raise Http404("Message not found.")
    return message


def writable_chat(actor, channel_id) -> Channel:
    """The chat, when `actor` may post in it now; else `Http404` or `ChatWriteRefused`. What a
    send asks first, and what any writer preparing a message for them asks (MIP-3520)."""
    from origin.views.chat.message_views import _verify_member_or_404  # noqa: PLC0415

    channel = _verify_member_or_404(channel_id, actor)
    _ensure_writable(channel, actor)
    return channel


class SentMessage(NamedTuple):
    channel: Channel
    message: Message
    # The sidebar rows this send made, for the caller to deliver live. Empty on a re-send.
    activities: list


def _check_content(channel, body, body_text) -> None:
    if refusal := check_text(body, body_text, team_id=channel.team_id):
        raise ChatWriteRefused(refusal.payload, REFUSED_STATUS)


def send_message(
    actor,
    channel_id,
    *,
    body,
    body_text=None,
    parent_id=None,
    metadata=None,
    correlation_id=None,
    also_in_channel=False,
) -> SentMessage:
    """Post a message, or a thread reply when `parent_id` is given, as `actor`.

    The arguments are taken as a request body gives them. `correlation_id` makes a re-send
    return the stored row instead of a second one; `also_in_channel` counts only when True.

    While chat drafts are on, `metadata.draftId` names the sender's draft this message came from:
    it is marked when the text is unchanged and discarded either way (MIP-3520).
    """
    from origin.views.chat.message_views import (  # noqa: PLC0415
        _allocate_seq_and_create_message_with_activities,
    )

    channel = writable_chat(actor, channel_id)
    if body is None or not isinstance(body, list):
        _refuse(BODY_REFUSAL)
    _check_content(channel, body, body_text)
    parent_id = parent_id or None
    metadata = metadata or {}
    if not isinstance(metadata, dict):
        _refuse("metadata must be a JSON object.")
    metadata = _checked_task_metadata(actor, channel, metadata)
    # "Also send to <chat>" (MIP-2486). Refused before anything is written, so the
    # client's composer gets its text back.
    also_in_channel = also_in_channel is True
    if also_in_channel and not parent_id:
        _refuse("also_in_channel requires parent_id.")
    if also_in_channel and channel.kind == ChannelKind.PM:
        _refuse("A project chat has no 'also send to chat'.")

    # None for a person in the app; a writer acting for them with AI is marked (MIP-3517).
    via = message_via.writer_via()
    draft = None
    if chat_drafts.enabled() and chat_drafts.SENT_KEY in metadata:
        metadata = dict(metadata)
        draft_id = metadata.pop(chat_drafts.SENT_KEY)
        # Only the person's own send. The server picks the mark: the client only names a draft.
        if via is None:
            draft = chat_drafts.draft_being_sent(actor.id, channel.id, parent_id, draft_id)
        if draft is not None:
            via = chat_drafts.mark_for_sent(draft, body)

    message, activities = _allocate_seq_and_create_message_with_activities(
        channel=channel,
        sender=actor,
        body=body,
        body_text=body_text or "",
        parent_id=parent_id,
        metadata=metadata,
        correlation_id=correlation_id or None,
        also_in_channel=also_in_channel,
        via=via,
    )
    if draft is not None:
        chat_drafts.discard_sent(actor.id, draft)
    return SentMessage(channel, message, activities)


def edit_message(actor, message_id, *, body, body_text=None) -> Message:
    """Replace the text of `actor`'s own message. Nobody is notified again.

    A person's edit removes the AI mark, since the text is theirs now; an edit AI writes for
    them leaves its own (`message_via`).
    """
    from origin.views.chat.message_views import _valid_mention_user_ids  # noqa: PLC0415

    message = member_message(message_id, actor.id)
    _ensure_writable(message.channel, actor)
    if message.sender_id != actor.id:
        _refuse("Only the sender can edit a message.", 403)
    _refuse_comment_copy(message)
    if message.deleted_at is not None:
        _refuse("Cannot edit a deleted message.")
    if body is None or not isinstance(body, list):
        _refuse(BODY_REFUSAL)
    _check_content(message.channel, body, body_text)

    # Body change + mention re-sync must be atomic — otherwise a
    # crash between the body save and the mention delete leaves the
    # `mentions[]` array on the serialized message disagreeing with
    # the rendered chips. The transaction wraps both writes.
    with transaction.atomic():
        # Asked again under the row's lock: a delete may have landed since (MIP-3637).
        if not message_tombstone.lock_row(message) or message.deleted_at is not None:
            _refuse("Cannot edit a deleted message.")
        if not message.withheld and undelivered.stays_with_sender(message.channel, actor.id):
            undelivered.keep_text(
                message,
                body=body,
                body_text=body_text or "",
                metadata=message_via.stamped(undelivered.current_metadata(message)),
                mentioned_ids=_valid_mention_user_ids(message.channel, body),
            )
            deleted_message_files.remember_files(message, kept_body=body)
            return message
        current_metadata = undelivered.current_metadata(message)
        undelivered.drop_text(message)
        old_body, old_body_text = message.body, message.body_text
        message.body = body
        message.body_text = body_text or ""
        message.edited_at = timezone.now()
        update_fields = ["body", "body_text", "edited_at", "ts_updated_at"]
        # The mark says who wrote the text that is there now (MIP-1570, MIP-3517).
        metadata = message_via.stamped(current_metadata)
        if metadata != (message.metadata or {}):
            message.metadata = metadata
            update_fields.append("metadata")
        message.save(update_fields=update_fields)
        if message.withheld:
            deleted_message_files.remember_files(message)
        # The old text must not outlive the edit in the thread's cached digest (MIP-1819).
        thread_summary_cleanup.forget_edited_message(
            message, old_body=old_body, old_body_text=old_body_text
        )

        # Re-sync MessageMention rows from the new body. The simple
        # wipe-and-recreate approach is correct (set semantics) and
        # cheap — typical messages have <10 mentions. We could diff
        # old vs new and only touch the changes, but the row count
        # makes the optimization not worth the complexity.
        #
        # Group mentions (mentionGroup nodes) are NOT expanded —
        # see the same comment block on `_allocate_seq_and_create_message`
        # for the schema-mismatch reason.
        new_mentioned_ids = _valid_mention_user_ids(message.channel, body)
        MessageMention.objects.filter(message=message).delete()
        if new_mentioned_ids:
            MessageMention.objects.bulk_create(
                [
                    MessageMention(message=message, mentioned_user_id=uid)
                    for uid in new_mentioned_ids
                ],
                ignore_conflicts=True,
            )
    return message


def delete_message(actor, message_id) -> Message:
    """Soft-delete a message: its sender always, or whoever acts as the chat's owner.

    `deleted_at` is set and the text cleared in the same save (`message_tombstone`,
    MIP-1784): the row stays as a tombstone so the thread, `seq` and the client's sync
    hold, but it says nothing. There is no server-side undo, so nothing needs the text.
    Deleting a deleted message is not an error. A task comment's copy is deleted on the task.
    """
    message = member_message(message_id, actor.id)
    _ensure_writable(message.channel, actor)
    is_sender = message.sender_id == actor.id
    # A group with no live owner is moderated by any host-side member (MIP-1550).
    if not (is_sender or acts_as_owner(message.channel, actor.id)):
        _refuse("Only the sender or channel owner can delete.", 403)
    if message.deleted_at is not None:
        # Already gone. A row an older delete left with its text is cleaned now.
        if message_tombstone.has_text(message):
            with transaction.atomic():
                message_tombstone.tombstone_message(message)
        return message

    _refuse_comment_copy(message)
    with transaction.atomic():
        # False when another delete got there first: it counts, this one does not.
        newly_deleted = message_tombstone.tombstone_message(message)
        if newly_deleted:
            undelivered.reply_removed(message)
    return message
