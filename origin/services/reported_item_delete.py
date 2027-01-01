"""Delete the item a report is about (MIP-3629), and nothing else.

`content_reports.delete_item` decides who may: somebody who may answer the report, while it is
open. This module finds the ONE item the stored report names, in the team the report names, and
removes it the way its author's own delete does. It takes no id from a request.

A message, a task comment and a note can be deleted. A person cannot (the team removes them, as
ever), nor can an assistant answer, nor a task's card in the project chat: its words are the task's,
and stay there.

A comment inside a note or a task's text lives in the document, which genos-collab holds, so
genos-collab is asked to delete it (MIP-3672). That happens while the report is locked and before it
is closed: a report is never closed with the comment still there. If the comment is gone and closing
fails, deleting again finds it gone and closes the report.
"""

from __future__ import annotations

import json
from collections.abc import Callable

from django.db.models import F, Q
from django.utils import timezone

from origin.models.chat.unified_models import ChannelKind, Message
from origin.models.common.content_report_models import ContentReport, ReportKind
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import (
    collab_push,
    message_tombstone,
    realtime_push,
    task_card_post,
    v3_activity,
)
from origin.services.activity_suppression import suppress_task_activity
from origin.services.note_delete import DeleteRefused, delete_note
from origin.services.report_and_block import Refused
from origin.services.reported_items import NOTE_FAMILIES, comment_key
from origin.services.task_comment_manage import soft_delete_comment
from origin.services.unified_writer import task_comment_message_uuid
from origin.views.utils.note_role import NOTE_TYPE_CHAT, NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK

_NOTE_SURFACES = {
    NOTE_TYPE_PERSONAL: v3_activity.SURFACE_PERSONAL_NOTE,
    NOTE_TYPE_TASK: v3_activity.SURFACE_TASK_NOTE,
    NOTE_TYPE_CHAT: v3_activity.SURFACE_CHAT_NOTE,
}


def _moved() -> Refused:
    return Refused(
        "This item is not in the team of the report any more, so it cannot be deleted from here.",
        status=409,
        code="item_moved",
    )


def _comment_of(message: Message) -> TaskComments | None:
    """The task comment this chat row shows. The row's own id says so: `metadata` alone is written
    by the client and proves nothing."""
    comment_id = (message.metadata or {}).get("taskCommentId")
    if message.task_id is None or isinstance(comment_id, bool) or not isinstance(comment_id, int):
        return None
    if task_comment_message_uuid(message.task_id, comment_id) != message.pk:
        return None
    return TaskComments.objects.filter(task_id=message.task_id, comment_id=comment_id).first()


def _is_card(message: Message) -> bool:
    """Whether this is the card of a task as the server writes it, in the project's own chat. The
    link to a task proves nothing: the client may name one on any message."""
    if message.task_id is None or message.is_thread_reply:
        return False
    project_id = (
        TaskMaster.objects.filter(task_id=message.task_id)
        .values_list("project_id", flat=True)
        .first()
    )
    chat = message.channel
    if project_id is None or (chat.kind, chat.legacy_chat_id) != (ChannelKind.PM, project_id):
        return False
    parts = task_card_post.header_parts(message.task_id, language_of=message.sender_id)
    return parts is not None and message.body == parts[0]


def _cannot_delete(message: str) -> Refused:
    return Refused(message, status=409, code="cannot_delete")


def _delete_message(report: ContentReport, *, named: bool) -> bool:
    message = Message.objects.select_related("channel").filter(pk=report.item_key).first()
    if message is None or message.deleted_at is not None:
        return False
    # A report of a direct chat can be filed under another team than the chat's (MIP-3738).
    if message.channel.kind != ChannelKind.DM and message.channel.team_id != report.team_id:
        raise _moved()
    if _is_card(message):
        raise _cannot_delete(
            "This is a task's card. Change or delete the task, then choose another answer."
        )
    comment = _comment_of(message)
    if comment is not None and _delete_comment(comment.task_id, comment.comment_id, named=named):
        # A task's comment, shown in the project chat: both went, as from the task.
        return True
    if not message_tombstone.tombstone_message(message):
        return False
    if message.parent_id is not None:
        # As `chat_messages.delete_message`.
        Message.objects.filter(pk=message.parent_id, reply_count__gt=0).update(
            reply_count=F("reply_count") - 1, ts_updated_at=timezone.now()
        )
    realtime_push.push_messages_deleted(message.channel, [message])
    return True


def _delete_comment(task_id, comment_id, *, named: bool) -> bool:
    # Locked: of two deletes at once, one writes the history and the count.
    comment = (
        TaskComments.objects.select_for_update(no_key=True)
        .filter(task_id=task_id, comment_id=comment_id, is_deleted=False)
        .first()
    )
    if comment is None:
        return False
    if named:
        soft_delete_comment(comment, index_after_commit=True)
        return True
    with suppress_task_activity():
        soft_delete_comment(comment, index_after_commit=True)
    task = comment.task
    TaskActivity.objects.create(
        team_id=task.team_id,
        project_id=task.project_id,
        task=task,
        actor=None,
        action_type=TaskActivityActionType.COMMENT_DELETED,
        field_name="comment",
        metadata={
            "commentId": comment.comment_id,
            "senderId": str(comment.sender_id) if comment.sender_id else None,
        },
    )
    return True


def _task_is_there(report: ContentReport, task_id) -> bool:
    task = TaskMaster.objects.values("team_id", "project__team_id").filter(task_id=task_id).first()
    if task is None:
        return False
    if (task["project__team_id"] or task["team_id"]) != report.team_id:
        raise _moved()
    return True


def _delete_task_comment(report: ContentReport, *, named: bool) -> bool:
    task_id, comment_id = report.item_key.split(":")
    return _task_is_there(report, task_id) and _delete_comment(task_id, comment_id, named=named)


def _note_is_there(report: ContentReport, model, note_id) -> bool:
    note = model.objects.filter(note_id=note_id).values("team_id").first()
    if note is None:
        return False
    if note["team_id"] != report.team_id:
        raise _moved()
    return True


def _delete_note(report: ContentReport, *, named: bool) -> bool:
    note_type, note_id = report.item_key.split(":")
    model, family = NOTE_FAMILIES[int(note_type)]
    if not _note_is_there(report, model, note_id):
        return False
    try:
        # Only the reported note goes: the notes under it are other content, and stay.
        delete_note(
            team_id=report.team_id,
            family=family,
            note_id=int(note_id),
            index_after_commit=True,
            move_sub_notes_up=True,
        )
    except DeleteRefused as refused:
        if refused.status == 404:
            return False
        raise _cannot_delete(refused.message) from None
    return True


def _delete_document_comment(
    report: ContentReport, document_name: str, key: str, *, surface: int, object_id
) -> bool:
    # The key is a hash when the id is an unusual one; the copy has the id itself.
    copy = json.loads(report.text.item_copy)
    comment_id = copy.get("commentId")
    if not isinstance(comment_id, str) or comment_key(comment_id) != key:
        raise _cannot_delete("This comment cannot be deleted from here. Choose another answer.")
    try:
        deleted = collab_push.delete_comment_in(
            document_name, comment_id, user_id=copy.get("authorInDocument")
        )
    except collab_push.ThreadWriteError as error:
        if error.kind in ("unavailable", "unknown"):
            raise Refused(
                "The comment could not be deleted just now. Try again in a moment.",
                status=503,
                code="comments_unavailable",
            ) from None
        if error.kind == "conflict":
            raise _cannot_delete(
                "The comment was changed after the report, so it is not clear which one is meant. "
                "Nothing was deleted. A new report of it can be used."
            ) from None
        raise _cannot_delete(
            "This comment cannot be deleted from here. Choose another answer."
        ) from None
    # As the editor asks for after its own delete. Also when it was gone: the time before may have
    # stopped half way.
    v3_activity.delete_surface_comment_activities(
        team_id=report.team_id,
        surface_type=surface,
        object_id=int(object_id),
        comment_ids=[comment_id],
    )
    return deleted


def _delete_task_body_comment(report: ContentReport, *, named: bool) -> bool:
    task_id, key = report.item_key.split(":")
    if not _task_is_there(report, task_id):
        return False
    return _delete_document_comment(
        report,
        collab_push.task_body_document(task_id),
        key,
        surface=v3_activity.SURFACE_TASK_BODY,
        object_id=task_id,
    )


def _delete_note_comment(report: ContentReport, *, named: bool) -> bool:
    note_type, note_id, key = report.item_key.split(":")
    model, family = NOTE_FAMILIES[int(note_type)]
    if not _note_is_there(report, model, note_id):
        return False
    return _delete_document_comment(
        report,
        collab_push.note_document_name(family, note_id),
        key,
        surface=_NOTE_SURFACES[int(note_type)],
        object_id=note_id,
    )


_DELETERS: dict[str, Callable[..., bool]] = {
    ReportKind.MESSAGE: _delete_message,
    ReportKind.TASK_COMMENT: _delete_task_comment,
    ReportKind.TASK_BODY_COMMENT: _delete_task_body_comment,
    ReportKind.NOTE: _delete_note,
    ReportKind.NOTE_COMMENT: _delete_note_comment,
}
_IN_A_DOCUMENT = (ReportKind.TASK_BODY_COMMENT, ReportKind.NOTE_COMMENT)


def _has_deleter(report: ContentReport) -> bool:
    if report.kind in _IN_A_DOCUMENT and not collab_push.can_reach_documents():
        return False
    return report.kind in _DELETERS


def can_delete(report: ContentReport) -> bool:
    """Whether the item of `report` is one that is deleted from a report."""
    if report.kind == ReportKind.MESSAGE:
        message = Message.objects.select_related("channel").filter(pk=report.item_key).first()
        return message is None or not _is_card(message)
    return _has_deleter(report)


def delete_reported_item(report: ContentReport, *, named: bool = True) -> bool:
    """Delete the item of `report`. False when it was gone already. Inside the caller's
    transaction, with the report locked. `named=False` leaves out of a task's history who did it."""
    if not _has_deleter(report):
        raise _cannot_delete("This cannot be deleted from a report. Choose another answer.")
    return _DELETERS[report.kind](report, named=named)


def same_item(report: ContentReport) -> Q:
    """Reports of this very item. A task comment is reported from the task or from the chat."""
    query = Q(kind=report.kind, item_key=report.item_key)
    if report.kind == ReportKind.TASK_COMMENT:
        task_id, comment_id = report.item_key.split(":")
        mirror = task_comment_message_uuid(int(task_id), int(comment_id))
        query |= Q(kind=ReportKind.MESSAGE, item_key=str(mirror))
    elif report.kind == ReportKind.MESSAGE:
        message = Message.objects.filter(pk=report.item_key).first()
        comment = _comment_of(message) if message else None
        if comment is not None:
            key = f"{comment.task_id}:{comment.comment_id}"
            query |= Q(kind=ReportKind.TASK_COMMENT, item_key=key)
    return query
