"""What a report is about (MIP-3627): find the item, check that the reporter can open it by the rule
that reading it uses, and copy it as it is now.

Everything here comes from the server's own records. The request only names the item. Whatever the
person cannot open answers like an item that does not exist.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

from django.http import Http404

from origin.models.common.content_report_models import ReportKind
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import chat_messages, collab_push, direct_chat_host
from origin.services.html_note_limits import BODY_FORMAT_HTML
from origin.services.report_and_block import NotFound, Refused, visible_person
from origin.views.utils.note_role import (
    NOTE_TYPE_CHAT,
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    readable_note_ref,
)
from origin.views.utils.request_validators import as_int, as_uuid
from origin.views.utils.scope_guards import can_access_task, is_team_member

MAX_COPY_CHARS = 20_000
MAX_FILES = 50
MAX_ADDRESSES = 200
MAX_ADDRESS_CHARS = 500

# The names of an item's ids, in a request and in an answer, in the order `item_key` holds them.
ID_FIELDS: dict[str, tuple[str, ...]] = {
    ReportKind.MESSAGE: ("messageId",),
    ReportKind.TASK_COMMENT: ("taskId", "commentId"),
    ReportKind.TASK_BODY_COMMENT: ("taskId", "commentId"),
    ReportKind.NOTE: ("noteType", "noteId"),
    ReportKind.NOTE_COMMENT: ("noteType", "noteId", "commentId"),
    ReportKind.PERSON: ("teamId", "userId"),
    ReportKind.ASSISTANT_ANSWER: ("runId",),
}

NOTE_FAMILIES = {
    NOTE_TYPE_PERSONAL: (PersonalNoteMaster, "personal"),
    NOTE_TYPE_TASK: (TaskNoteMaster, "task"),
    NOTE_TYPE_CHAT: (ChatNoteMaster, "chat"),
}


@dataclass(frozen=True)
class ReportedItem:
    kind: str
    key: str
    team_id: Any
    # Who wrote it, or the reported person, by our own records. None when nobody did, or when only
    # the document says who did.
    author_id: Any
    copy: dict[str, Any]


def item_ids(kind: str, key: str) -> dict[str, str]:
    """`{"kind": ..., "<id field>": ...}` of a stored report, as a request names the item."""
    fields = ID_FIELDS[kind]
    return {"kind": kind, **dict(zip(fields, key.split(":", len(fields) - 1), strict=True))}


def _key(*ids: Any) -> str:
    return ":".join(str(i) for i in ids)


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _text(body: Any, fallback: str = "") -> dict[str, Any]:
    """The readable text of a body, with the addresses of its links and files."""
    # Local import: the agent's tools import much that a report does not need at start.
    from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown

    return _cut(blocks_to_markdown(body) or fallback or "")


def _storable(text: str) -> str:
    """Without half characters, which cannot be encoded."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _cut(text: str) -> dict[str, Any]:
    text = _storable(text)
    return {"text": text[:MAX_COPY_CHARS], "truncated": len(text) > MAX_COPY_CHARS}


def _uuid(ids: dict, field: str):
    value = as_uuid(ids.get(field))
    if value is None:
        raise NotFound
    return value


def _int(ids: dict, field: str) -> int:
    value = as_int(ids.get(field))
    if value is None:
        raise NotFound
    return value


# ── one function per kind ────────────────────────────────────────────────────────────────────────


def _message(user, ids) -> ReportedItem:
    # Local import: the view module imports the chat services.
    from origin.views.chat.message_views import _retention_cutoff

    try:
        message = chat_messages.member_message(_uuid(ids, "messageId"), user.pk)
    except Http404:
        raise NotFound from None
    _days, cutoff = _retention_cutoff(user)
    if (
        message.deleted_at is not None
        or message.channel.is_deleted
        or (cutoff is not None and message.ts_sent_at < cutoff)
    ):
        raise NotFound
    files = [
        {
            "name": a.original_name or (a.file.name or "").rsplit("/", 1)[-1],
            "type": a.mime,
            "sizeBytes": a.size_bytes,
        }
        for a in message.attachments.order_by("ts_created_at", "id")[:MAX_FILES]
    ]
    return ReportedItem(
        ReportKind.MESSAGE,
        _key(message.pk),
        direct_chat_host.message_report_team(message, user.pk),
        message.sender_id,
        {
            **_text(message.body, message.body_text),
            "files": files,
            "chatKind": message.channel.kind,
            "chatId": str(message.channel_id),
            "threadRootId": str(message.thread_root_id) if message.thread_root_id else None,
            "sentAt": _iso(message.ts_sent_at),
            "editedAt": _iso(message.edited_at),
        },
    )


def _readable_task(user, ids) -> tuple[int, Any]:
    """`(task id, team id)` of a task the person can open."""
    task_id = _int(ids, "taskId")
    if not can_access_task(task_id, user.pk):
        raise NotFound
    row = TaskMaster.objects.values("team_id", "project__team_id").get(task_id=task_id)
    return task_id, row["project__team_id"] or row["team_id"]


def _task_comment(user, ids) -> ReportedItem:
    task_id, team_id = _readable_task(user, ids)
    comment = TaskComments.objects.filter(
        task_id=task_id, comment_id=_int(ids, "commentId"), is_deleted=False
    ).first()
    if comment is None:
        raise NotFound
    return ReportedItem(
        ReportKind.TASK_COMMENT,
        _key(task_id, comment.comment_id),
        team_id,
        comment.sender_id,
        {**_text(comment.comment_body), "sentAt": _iso(comment.ts_sent_at)},
    )


_PLAIN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def comment_key(comment_id: str) -> str:
    """A document comment's id as `item_key` holds it: itself, or its hash when it is not a short
    plain id. The copy has the id itself."""
    if _PLAIN_ID.fullmatch(comment_id):
        return comment_id
    return f"sha256-{hashlib.sha256(comment_id.encode()).hexdigest()}"


def _confirmed_author(comment: dict) -> Any:
    """Who wrote a document's comment, when the server's own record confirms it: genos-collab keeps
    who sent each one and marks `confirmed` those where that and the document agree (MIP-3644).
    None for every other, which only the document names."""
    if comment.get("confirmed") is not True:
        return None
    author = as_uuid(comment.get("userId"))
    if author is None or not CustomUser.objects.filter(pk=author).exists():
        return None
    return author


def _document_comment(threads, ids) -> tuple[str, Any, dict[str, Any]]:
    """`(comment key, author, copy)` of one live comment in a document's threads. The author is None
    unless confirmed (`_confirmed_author`); the copy says what the document says."""
    if threads is None:
        raise Refused(
            "The comment could not be read just now. Try again in a moment.",
            status=503,
            code="comments_unavailable",
        )
    wanted = ids.get("commentId")
    for thread in threads:
        for comment in (thread.get("comments") or []) if isinstance(thread, dict) else []:
            if not isinstance(comment, dict) or comment.get("deleted"):
                continue
            if isinstance(wanted, str) and wanted and comment.get("id") == wanted:
                author = as_uuid(comment.get("userId"))
                created = comment.get("createdAt")
                return (
                    comment_key(wanted),
                    _confirmed_author(comment),
                    {
                        **_text(comment.get("body")),
                        "commentId": wanted[:MAX_ADDRESS_CHARS],
                        "authorInDocument": str(author) if author else None,
                        "sentAt": _storable(created)[:40] if isinstance(created, str) else None,
                    },
                )
    raise NotFound


def _task_body_comment(user, ids) -> ReportedItem:
    task_id, team_id = _readable_task(user, ids)
    comment, author, copy = _document_comment(collab_push.read_task_body_threads(task_id), ids)
    return ReportedItem(ReportKind.TASK_BODY_COMMENT, _key(task_id, comment), team_id, author, copy)


def _readable_note(user, ids):
    ref = readable_note_ref(user.pk, _int(ids, "noteId"), _int(ids, "noteType"))
    if ref is None:
        raise NotFound
    note_id, note_type = ref
    model, family = NOTE_FAMILIES[note_type]
    note = model.objects.filter(note_id=note_id).first()
    if note is None:
        raise NotFound
    return note_type, family, note


class _Addresses(HTMLParser):
    """Every address a page links to, loads from or sends to, in order, each once."""

    _NAMES = frozenset(
        {"href", "xlink:href", "src", "srcset", "poster", "data", "action", "formaction"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: dict[str, None] = {}

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            value = (value or "").strip()
            if name not in self._NAMES or not value or value.startswith("#"):
                continue
            if value[:5].lower() == "data:":  # a file inside the page: its type, not its bytes
                value = value[:100].split(",", 1)[0]
            if len(self.found) < MAX_ADDRESSES:
                self.found[_storable(value)[:MAX_ADDRESS_CHARS]] = None


def _page(note_type: int, note_id: int) -> dict[str, Any]:
    """What an HTML note's page has beyond its words: the version, and the addresses in it."""
    from origin.services.html_notes import latest_revision

    revision = latest_revision(note_type, note_id)
    if revision is None:
        return {}
    page = _Addresses()
    try:
        page.feed(revision.html)
        page.close()
    except Exception:  # noqa: BLE001 - as `html_notes.scan_html`: what was read so far still counts
        pass
    return {"pageVersion": revision.rev, "addresses": list(page.found)}


def _note(user, ids) -> ReportedItem:
    note_type, _family, note = _readable_note(user, ids)
    return ReportedItem(
        ReportKind.NOTE,
        _key(note_type, note.note_id),
        note.team_id,
        note.owner_id,
        {
            "title": note.title or "",
            **_text(note.body),
            "format": note.body_format,
            **(_page(note_type, note.note_id) if note.body_format == BODY_FORMAT_HTML else {}),
            "sentAt": _iso(note.ts_created_at),
            "editedAt": _iso(note.ts_updated_at),
        },
    )


def _note_comment(user, ids) -> ReportedItem:
    note_type, family, note = _readable_note(user, ids)
    threads = collab_push.read_note_threads(family, note.note_id)
    comment, author, copy = _document_comment(threads, ids)
    return ReportedItem(
        ReportKind.NOTE_COMMENT,
        _key(note_type, note.note_id, comment),
        note.team_id,
        author,
        copy,
    )


def _person(user, ids) -> ReportedItem:
    team_id = _uuid(ids, "teamId")
    person = visible_person(user, _uuid(ids, "userId"), team_id)
    return ReportedItem(
        ReportKind.PERSON,
        _key(team_id, person.pk),
        direct_chat_host.person_report_team(team_id, user.pk, person.pk),
        person.pk,
        {
            "name": person.username,
            "jobTitle": person.role or "",
            "customStatus": person.custom_status or "",
            **_cut(person.about_me or ""),
            "avatarImgPath": person.profile_image_file_name or "",
        },
    )


def _shared_with(user, run) -> bool:
    """Whether search shows this person the run's answer, as a teammate's collected answer: the
    rule the search result itself goes through."""
    # Local import: `search` imports the OpenSearch client, which a report does not need at start.
    from origin.search_engine.shared_answers import LANE, readable_hits

    team_id = as_uuid(run.team_id)
    if team_id is None or not is_team_member(team_id, user.pk):
        return False
    hit = {"entity_type": LANE, "entity_id": f"{LANE}:{run.run_id}"}
    return bool(readable_hits([hit], team_id=str(team_id), user_id=str(user.pk)))


def _assistant_answer(user, ids) -> ReportedItem:
    """An answer the person asked for, or a teammate's that search shows them."""
    from origin.search_engine.models import AgentRun

    run = (
        AgentRun.objects.filter(run_id=_uuid(ids, "runId"))
        .only("run_id", "user_id", "team_id", "query", "final_answer_text", "started_at")
        .first()
    )
    if run is None or not run.final_answer_text:
        raise NotFound
    if run.user_id != str(user.pk) and not _shared_with(user, run):
        raise NotFound
    copy = {**_cut(run.final_answer_text), "sentAt": _iso(run.started_at)}
    # The question goes only when the reporter agrees to send it: their own, or for a teammate's
    # answer the one search shows with it.
    if ids.get("includeQuestion") is True:
        copy["question"] = run.query[:MAX_COPY_CHARS]
    team_id = as_uuid(run.team_id)
    if team_id and not TeamMaster.objects.filter(team_id=team_id).exists():
        team_id = None
    # A teammate's answer is about whoever asked for it: they never read a report of it, and their
    # account's deletion takes its copy. An answer of one's own is about nobody.
    asker = None if run.user_id == str(user.pk) else as_uuid(run.user_id)
    return ReportedItem(ReportKind.ASSISTANT_ANSWER, _key(run.run_id), team_id, asker, copy)


_FINDERS: dict[str, Callable[[Any, dict], ReportedItem]] = {
    ReportKind.MESSAGE: _message,
    ReportKind.TASK_COMMENT: _task_comment,
    ReportKind.TASK_BODY_COMMENT: _task_body_comment,
    ReportKind.NOTE: _note,
    ReportKind.NOTE_COMMENT: _note_comment,
    ReportKind.PERSON: _person,
    ReportKind.ASSISTANT_ANSWER: _assistant_answer,
}


def find_item(user, item: Any) -> ReportedItem:
    """The item a request names, when `user` can open it. May call genos-collab: never inside a
    transaction."""
    kind = item.get("kind") if isinstance(item, dict) else None
    if not isinstance(kind, str) or kind not in _FINDERS:
        raise Refused(f"`item.kind` must be one of: {', '.join(ReportKind.values)}.")
    return _FINDERS[kind](user, item)
