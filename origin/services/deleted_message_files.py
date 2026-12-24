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

What it cannot see, so such a copy stops showing: a comment inside a note or a task's text (kept by
genos-collab), a draft that is only in somebody's browser (it shows again once it is sent), and
older versions of a note or a task's text (they show again once restored).

What stays served: a picture of a message that was deleted before this existed, since nothing says
which message showed it, and one that was edited out of its message before the delete.
"""

from __future__ import annotations

import json
import re
from urllib.parse import quote, unquote

from django.db.models import Q, QuerySet, TextField
from django.db.models.functions import Cast

from origin.models.chat.draft_models import ChatDraft
from origin.models.chat.todo_models import ToDoItem
from origin.models.chat.unified_models import Channel, Message, MessageMovedAway
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.note_template_models import NoteTemplate
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectTaskTemplate
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services.channel_scope import chat_member_q
from origin.views.utils.note_role import (
    NOTE_TYPE_CHAT,
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    readable_note_ids,
)
from origin.views.utils.scope_guards import member_project_ids, readable_tasks_q

# Read from the percent-decoded text, so every spelling of an address gives the stored path.
_INLINE_PATH = re.compile(r"chats/+([0-9a-fA-F-]{36})/+inline/+([-\w.]+)")


def _inline_paths(body) -> set[str]:
    """The storage path of every inline upload a message body shows."""
    text = unquote(json.dumps(body, ensure_ascii=False))
    return {f"chats/{chat.lower()}/inline/{name}" for chat, name in _INLINE_PATH.findall(text)}


def remember_files(message: Message) -> None:
    """Remember the inline files `message` shows, before its text is emptied by a delete.

    As for a move (`moved_messages.record_moved_away`), only a file that was its chat's to show:
    stored under it, or brought along by an earlier move. A link to some other chat's file
    remembers nothing.
    """
    paths = _inline_paths(message.body)
    own = f"chats/{message.channel_id}/inline/"
    files = {path for path in paths if path.startswith(own)}
    if paths - files:
        for carried in MessageMovedAway.objects.filter(message_id=message.pk).values_list(
            "inline_files", flat=True
        ):
            files |= paths.intersection(carried)
    if files:
        MessageMovedAway.objects.create(
            channel_id=message.channel_id,
            message_id=message.pk,
            is_thread_reply=message.is_thread_reply,
            inline_files=sorted(files),
        )


def _showing(rows: QuerySet, field: str, path: str) -> QuerySet:
    """The `rows` whose JSON `field` holds the address of `path`, plain or percent-encoded."""
    return rows.annotate(shown_json=Cast(field, TextField())).filter(
        Q(shown_json__contains=path) | Q(shown_json__contains=quote(path))
    )


def still_shown_to(user_id, path: str) -> bool:
    """Does something that exists, and that `user_id` can open, still show the file `path`?

    A text search, narrowed to the person's own chats, tasks, teams and to-dos. The first match
    ends it. The caller has checked that the person is in the chat of the file.
    """
    chats = Channel.objects.filter(chat_member_q(user_id), is_deleted=False)
    if _showing(
        Message.objects.filter(channel_id__in=chats.values("id"), deleted_at__isnull=True),
        "body",
        path,
    ).exists():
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
        (ChatDraft.objects.filter(user_id=user_id), "body"),
        (ToDoItem.objects.filter(group__user_id=user_id), "notes"),
        (NoteTemplate.objects.filter(team_id__in=teams), "body"),
        (ProjectTaskTemplate.objects.filter(project_id__in=member_project_ids(user_id)), "body"),
    )
    if any(_showing(rows, field, path).exists() for rows, field in simple):
        return True

    for note_type, model in (
        (NOTE_TYPE_PERSONAL, PersonalNoteMaster),
        (NOTE_TYPE_TASK, TaskNoteMaster),
        (NOTE_TYPE_CHAT, ChatNoteMaster),
    ):
        notes = model.objects.filter(Q(team_id__in=teams) | Q(owner_id=user_id))
        found = _showing(notes, "body", path).values_list("note_id", flat=True)
        if readable_note_ids(user_id, note_type, found):
            return True
    return False
