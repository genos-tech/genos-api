"""The files of a deleted chat message are not served any more (MIP-3671).

They stay in storage and no row loses its file: only `/media/` answers "not found". Two kinds:

  * an attachment (`chats/<channel>/messages/<message>/…`) names its message in the path, so the
    message's own row says that it is deleted;
  * a picture pasted into the text (`chats/<channel>/inline/…`) has no row, and a delete empties
    the text that showed it. So the delete remembers which files the text showed
    (`remember_files`), in the same table a move uses (`MessageMovedAway`).

One exception: something that still exists may show the same file, because its address was pasted
there. `still_shown_to` looks for that, at the moment of the request, in what THIS person can open.
It runs only for a file of a deleted message, so no other file pays for it.

A picture in words that stay with their sender (`undelivered`, MIP-3628) is remembered when they
are written, with the mark `KEPT`: the other person is in the chat too, and that alone must not
open it. For them such a message never shows anything, deleted or not (`may_read_moved_file`).

What it cannot see, so such a copy stops showing: a comment inside a note or a task's text (kept by
genos-collab), a draft that is only in somebody's browser (it shows again once it is sent), and
older versions of a note or a task's text (they show again once restored).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from functools import reduce
from operator import or_
from urllib.parse import quote, unquote

from django.core.files.storage import default_storage
from django.db.models import Case, F, JSONField, Q, QuerySet, TextField, When
from django.db.models.functions import Cast
from django.utils.encoding import filepath_to_uri

from origin.models.chat.todo_models import ToDoItem
from origin.models.chat.unified_models import (
    Channel,
    Message,
    MessageAttachment,
    MessageMovedAway,
    seen_q,
)
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.note_template_models import NoteTemplate
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectTaskTemplate
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import stored_files
from origin.services.channel_scope import chat_member_q
from origin.services.chat_drafts import waiting_drafts
from origin.views.utils.note_role import (
    NOTE_TYPE_CHAT,
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    readable_note_ids,
)
from origin.views.utils.scope_guards import member_project_ids, readable_tasks_q

# The name runs to the end of the address, since an old upload may have a space or a bracket in it.
_INLINE_PATH = re.compile(r"chats/+([0-9a-fA-F-]{36})/+inline/+([^/?#]+)")
_SIMPLE_NAME = re.compile(r"[-\w.]+")

#: In a record's `inline_files`, next to the paths (so never one itself): only the sender of the
#: message reads the words that show them.
KEPT = "kept by its sender"


def _strings(value) -> Iterator[str]:
    """Every string in a JSON value. A loop, not recursion: a sender chooses how deeply a body
    is nested, and that must not stop the message being deleted."""
    waiting = [value]
    while waiting:
        item = waiting.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            waiting.extend(item.values())
        elif isinstance(item, list):
            waiting.extend(item)


def inline_paths(body) -> set[tuple[str, str]]:
    """`(chat id, storage path)` of every inline upload a message body shows, however its address
    is spelled. An address inside a longer text gives its simple name too; a name that is no file
    does no harm."""
    found = set()
    for text in _strings(body):
        # Decoded as well, for an address whose slashes are percent-encoded.
        for chat, raw in _INLINE_PATH.findall(text) + _INLINE_PATH.findall(unquote(text)):
            chat, name = chat.lower(), unquote(raw)
            simple = _SIMPLE_NAME.match(name)
            for one in {name, simple[0]} if simple else {name}:
                found.add((chat, f"chats/{chat}/inline/{one}"))
    return found


def remember_files(message: Message, kept_body=None) -> None:
    """Remember the inline files `message` shows, before its text is emptied by a delete. Asked
    also when words that stay with their sender are written: for a withheld message, and with
    `kept_body` for the sender's own version of a delivered one.

    As for a move (`moved_messages.record_moved_away`), only a file that was its chat's to show:
    stored under it, or brought along by an earlier move. One the move did not bring (an old name)
    is remembered for the chat it was left in. A link to some other chat's file remembers nothing.
    """
    here = str(message.channel_id)
    shown = inline_paths(message.body if kept_body is None else kept_body)
    mark = [KEPT] if message.withheld or kept_body is not None else []
    files: dict[str, set[str]] = {here: {path for chat, path in shown if chat == here}}
    if any(chat != here for chat, _ in shown):
        moves = MessageMovedAway.objects.filter(message_id=message.pk)
        for left, carried in moves.values_list("channel_id", "inline_files"):
            files[here] |= {path for _, path in shown if path in carried}
            files.setdefault(str(left), set()).update(
                path for chat, path in shown if chat == str(left) and path not in carried
            )
    MessageMovedAway.objects.bulk_create(
        [
            MessageMovedAway(
                channel_id=chat,
                message_id=message.pk,
                is_thread_reply=message.is_thread_reply,
                inline_files=sorted(paths) + mark,
            )
            for chat, paths in files.items()
            if paths
        ]
    )


def files_of(message: Message) -> list[str]:
    """The files of a message that count in its sender's storage (`stored_files`), those pasted into
    its text too. Asked before the text is emptied, for `release_files`."""
    if message.sender_id is None:
        return []
    paths = {path for _, path in inline_paths([message.body, message.undelivered])}
    paths.update(MessageAttachment.all_rows.filter(message=message).values_list("file", flat=True))
    return stored_files.held_by(message.sender_id, paths) if paths else []


def release_files(message: Message, files: list[str]) -> None:
    """The message is deleted: its `files_of` no longer count in its sender's storage, though they
    stay on the disk. One that something else still shows them (a note, another message) still
    counts: it can still be opened."""
    sender = message.sender_id
    stored_files.release([path for path in files if not still_shown_to(sender, path)], sender)


def showing(rows: QuerySet, field, path: str) -> QuerySet:
    """The `rows` whose JSON `field` (a name or an expression) holds the address of `path`, plain
    or percent-encoded."""
    spellings = {path, quote(path), filepath_to_uri(path)}
    return rows.annotate(shown_json=Cast(field, TextField())).filter(
        reduce(or_, (Q(shown_json__contains=one) for one in spellings))
    )


def messages_showing(user_id, chat_ids, path: str) -> QuerySet:
    """The messages in `chat_ids` that show `path` to `user_id`: those they may see, and of their
    own ones the words they read themselves."""
    own_version = Case(
        When(sender_id=user_id, undelivered__has_key="text", then=F("undelivered__text__body")),
        default=F("body"),
        output_field=JSONField(),
    )
    rows = Message.all_rows.filter(
        seen_q(user_id), channel_id__in=chat_ids, deleted_at__isnull=True
    )
    return showing(rows, own_version, path)


def still_shown_to(user_id, path: str) -> bool:
    """Does something that exists, and that `user_id` can open, still show the file `path`?

    A text search, narrowed to the person's own chats, tasks, teams and to-dos. The first match
    ends it, and a file that is not there is not looked for. The caller has checked that the
    person is in the chat of the file.
    """
    if not default_storage.exists(path):
        return False
    chats = Channel.objects.filter(chat_member_q(user_id), is_deleted=False)
    if messages_showing(user_id, chats.values("id"), path).exists():
        return True

    tasks = TaskMaster.objects.filter(readable_tasks_q(user_id), is_deleted=False)
    teams = chats.values("team_id")
    simple = (
        (tasks, "content"),
        # Its copy in the project chat was found above, for the people of the project.
        (
            TaskComments.objects.filter(task_id__in=tasks.values("task_id"), is_deleted=False),
            "comment_body",
        ),
        (waiting_drafts(user_id), "body"),
        (ToDoItem.objects.filter(group__user_id=user_id), "notes"),
        (NoteTemplate.objects.filter(team_id__in=teams), "body"),
        (ProjectTaskTemplate.objects.filter(project_id__in=member_project_ids(user_id)), "body"),
    )
    if any(showing(rows, field, path).exists() for rows, field in simple):
        return True

    for note_type, model in (
        (NOTE_TYPE_PERSONAL, PersonalNoteMaster),
        (NOTE_TYPE_TASK, TaskNoteMaster),
        (NOTE_TYPE_CHAT, ChatNoteMaster),
    ):
        notes = model.objects.filter(Q(team_id__in=teams) | Q(owner_id=user_id))
        found = showing(notes, "body", path).values_list("note_id", flat=True)
        if readable_note_ids(user_id, note_type, found):
            return True
    return False
