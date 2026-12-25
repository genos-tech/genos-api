"""Mark the search results that show the words of a person the reader blocks (MIP-3628).

The result list shows one short text per row, and it is not always the text of the row's own
author: a chat message is indexed with the messages before it, and a thread also as one long text.
So a row says how its text came about (`written_by`, private), and `mark_hits` finds out whose
words the reader sees."""

from __future__ import annotations

import re

from django.db.models import Q

from origin.search_engine.text_extraction import extract_text
from origin.services import block_effects
from origin.views.utils.request_validators import as_uuid

WRITTEN_BY = "_written_by"

_COMMENT_ID_RE = re.compile(r"^task:(\d+):comment:(\d+)$")
# `chat_chunker._search_text_with_context`, as the highlighter gives it back (it may mark a word).
_CONTEXT_RE = re.compile(r"\A\x02?Previously\x03?:\n.*\n\n\x02?Message\x03?:\n", re.DOTALL)


def without_context(highlight: dict | None) -> dict | None:
    """The highlight of a chat message without the messages before it, None when it has none."""
    if not highlight:
        return None
    cut = {
        field: [_CONTEXT_RE.sub("", text, count=1) if text else text for text in fragments]
        for field, fragments in highlight.items()
        if isinstance(fragments, list)
    }
    return None if cut == {k: highlight[k] for k in cut} else cut


def comment_of(chunk_id: str | None) -> tuple[int, int] | None:
    """The `(task id, comment number)` of a task comment's chunk, None for any other chunk."""
    match = _COMMENT_ID_RE.match(chunk_id or "")
    return (int(match[1]), int(match[2])) if match else None


def written_by(chunk: dict) -> dict | None:
    """What `mark_hits` needs to know of the chunk whose text a row shows. None for a text that is
    not one a person said in a chat or a comment."""
    src = chunk["source"]
    kind = src.get("chunk_type")
    if kind == "chat_message":
        by = {"author": src.get("author_id")}
        if chunk.get("match_snippet") and "own_snippet" in chunk:
            by["own_text"] = chunk["own_snippet"] or src.get("snippet_text")
        return by
    if kind == "chat_thread_window":
        return {"thread": as_uuid(src.get("thread_id"))}
    if kind == "task_comment" and (comment := comment_of(chunk["chunk_id"])):
        return {"comment": comment}
    return None


def mark_hits(rows: list[dict], viewer_id) -> None:
    """Put `fromBlocked` on the rows whose shown text a blocked person wrote, and take the private
    key out of all. For a reader who blocks nobody that is one query; else up to three."""
    said = [row.pop(WRITTEN_BY, None) for row in rows]
    blocked = {str(uid) for uid in block_effects.blocked_ids(viewer_id)} if any(said) else set()
    if not blocked:
        return
    comments = _comment_senders({by["comment"] for by in said if by and "comment" in by})
    threads = _said_in_threads(
        {by["thread"] for by in said if by and by.get("thread")}, blocked, viewer_id
    )
    for row, by in zip(rows, said):
        if not by:
            continue
        if "own_text" in by:
            # The words found are in a message before this one, by anyone: show the row's own.
            row["snippet"] = by["own_text"]
        if (
            by.get("author") in blocked
            or comments.get(by.get("comment")) in blocked
            or any(_shows(row.get("snippet"), text) for text in threads.get(by.get("thread"), ()))
        ):
            row[block_effects.MARK_KEY] = True


def _comment_senders(comments: set) -> dict:
    from origin.models.task.task_models import TaskComments  # noqa: PLC0415

    if not comments:
        return {}
    found = TaskComments.objects.filter(
        task_id__in={task_id for task_id, _ in comments},
        comment_id__in={comment_id for _, comment_id in comments},
    ).values_list("task_id", "comment_id", "sender_id")
    return {(task_id, comment_id): str(sender) for task_id, comment_id, sender in found}


def _said_in_threads(roots: set, blocked: set, viewer_id) -> dict:
    """`{root id: [text]}`: what the blocked people wrote in these threads."""
    from origin.models.chat.unified_models import Message  # noqa: PLC0415

    texts: dict = {}
    if not roots:
        return texts
    rows = Message.seen_by(viewer_id).filter(
        Q(pk__in=roots) | Q(thread_root_id__in=roots),
        sender_id__in=blocked,
        deleted_at__isnull=True,
    )
    for row in rows.only("pk", "thread_root_id", "body", "sender_id", "undelivered", "reply_count"):
        if text := " ".join(extract_text(row.body).split()):
            texts.setdefault(row.thread_root_id or row.pk, []).append(text)
    return texts


def _shows(shown: str | None, text: str) -> bool:
    """Whether a passage of a thread shows (a part of) the message `text`. The thread's messages
    stand one after the other with a space between, so a message is in it whole, or fills it, or
    is cut at one of its ends."""
    shown = (shown or "").removeprefix("… ").removesuffix(" …").removesuffix("...")
    if not shown:
        return False
    if shown in text or f" {text} " in f" {shown} ":
        return True
    return any(
        (shown[:n] == text[-n:] and shown[n] == " ")
        or (shown[-n:] == text[:n] and shown[-n - 1] == " ")
        for n in range(1, min(len(shown), len(text) + 1))
    )
