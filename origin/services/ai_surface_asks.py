"""Ask your AI app from a comment on a note or on a task's description (MIP-4343).

The design of `ai_asks` (MIP-4335), for the comments that live in a collaborative document. The
server does not see them being written, so the app sends the comment the person just saved to
`/api/v2/task/asks/comment/`, on the person's own session.

**Who can make an ask.** The same rule: only a signed-in person in Genos, for their own apps. The
words come from that request, never from the shared document, which every editor of the note can
write. So nothing another person, an AI app or a key puts in the document becomes an ask, or
changes one. The document is read only to refuse: a stored comment that somebody else wrote, or an
AI app (`via`), makes no ask; and an edit makes a new ask only when that read confirms the comment.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from django.db.models import Q
from django.utils import timezone

from origin.models.task.task_ai_ask_models import TaskAiAsk
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.note_access import load_readable_note
from origin.services import collab_push, task_questions
from origin.services.item_lines import readable_task_q
from origin.services.task_answer_pickup import reader_app
from origin.services.task_comment_fanout import task_team_id
from origin.views.utils.scope_guards import can_access_task

log = logging.getLogger(__name__)

SURFACE_NOTE = "note"
SURFACE_TASK_BODY = "task_body"
NOTE_FAMILY = {1: "personal", 2: "task", 3: "chat"}
REPLY_WITH = {
    SURFACE_NOTE: "reply_to_note_comment",
    SURFACE_TASK_BODY: "reply_to_task_body_comment",
}
# A note or a task description shows this many asks at most.
SHOWN_CAP = 200
# The briefing reads at most this many documents to see that the comments are still there.
BRIEFING_DOCUMENTS = 5
REF_CHARS = 64


@dataclass(frozen=True)
class Target:
    """One document whose comments can ask."""

    surface: str
    team_id: str
    task_id: int | None = None
    note_type: int | None = None
    note_id: int | None = None

    def rows(self):
        if self.surface == SURFACE_NOTE:
            where = {"note_type": self.note_type, "note_id": self.note_id}
        else:
            where = {"task_id": self.task_id}
        return TaskAiAsk.objects.filter(surface=self.surface, **where)

    def new_row(self) -> dict[str, Any]:
        return {
            "surface": self.surface,
            "team_id": self.team_id,
            "task_id": self.task_id,
            "note_type": self.note_type,
            "note_id": self.note_id,
        }

    def threads(self):
        if self.surface == SURFACE_NOTE:
            return collab_push.read_note_threads(NOTE_FAMILY[self.note_type], self.note_id)
        return collab_push.read_task_body_threads(self.task_id)


def _readable_note(note_type: int, note_id: int, team_id: str, user_id: str):
    family = NOTE_FAMILY.get(note_type)
    if family is None:
        return None
    try:
        return load_readable_note(
            {"note_type": family, "note_id": note_id},
            ToolContext(team_id=str(team_id), user_id=str(user_id)),
            reading=True,
        )
    except ToolError:
        return None


def note_target(note_type: int, note_id: int, user_id) -> Target | None:
    """The note, when `user_id` may read it."""
    from origin.services.note_delete import FAMILIES  # noqa: PLC0415 - it imports the models here

    family = NOTE_FAMILY.get(note_type)
    if family is None:
        return None
    model = FAMILIES[family][0]
    team_id = model.objects.filter(note_id=note_id).values_list("team_id", flat=True).first()
    if team_id is None or _readable_note(note_type, note_id, team_id, user_id) is None:
        return None
    return Target(SURFACE_NOTE, str(team_id), note_type=note_type, note_id=note_id)


def task_target(task_id: int, user_id) -> Target | None:
    if not can_access_task(task_id, user_id):
        return None
    return Target(SURFACE_TASK_BODY, str(task_team_id(task_id)), task_id=task_id)


# --- writing (the app's own request, and nothing else) ---------------------------------------


def _stored(threads, comment_ref: str) -> tuple[dict[str, Any] | None, bool]:
    """The comment in the document, and whether its thread is resolved."""
    for thread in threads or []:
        if not isinstance(thread, dict):
            continue
        for comment in thread.get("comments") or []:
            if isinstance(comment, dict) and comment.get("id") == comment_ref:
                return comment, bool(thread.get("resolved"))
    return None, False


def _gone(comment: dict[str, Any] | None) -> bool:
    return comment is None or bool(comment.get("deleted"))


def write(
    target: Target, user_id, thread_ref: str, comment_ref: str, body: Any, before: Any
) -> None:
    """The person saved the comment `comment_ref`. `before` is its body before an edit, None for a
    new comment."""
    from origin.services import ai_asks  # noqa: PLC0415 - ai_asks imports this module

    has = ai_asks.asks_ai(body)
    # A comment has one writer: another person's row under this id is never taken over.
    if target.rows().filter(comment_ref=comment_ref).exclude(asker_id=user_id).exists():
        return
    row = target.rows().filter(comment_ref=comment_ref, cancelled_at__isnull=True).first()
    if row is None:
        if not has or (before is not None and ai_asks.asks_ai(before)):
            return
    elif row.done_at is not None:
        return
    elif not has:
        TaskAiAsk.objects.filter(pk=row.pk).update(cancelled_at=timezone.now())
        return

    comment, _resolved = _stored(target.threads(), comment_ref)
    if comment is not None and (
        comment.get("via") or str(comment.get("userId") or "") != str(user_id)
    ):
        return
    words = ai_asks._words(body)
    if row is not None:
        if words != row.text:
            TaskAiAsk.objects.filter(pk=row.pk).update(text=words, seen_at=None, seen_app="")
    elif (before is None or comment is not None) and ai_asks.plan_allows(user_id):
        TaskAiAsk.objects.update_or_create(
            **{k: v for k, v in target.new_row().items() if k != "team_id"},
            comment_ref=comment_ref,
            defaults={
                "team_id": target.team_id,
                "asker_id": user_id,
                "thread_ref": thread_ref,
                "done_comment_ref": "",
                **ai_asks._fresh(words),
            },
        )


def forget(target: Target, user_id, comment_refs: list[str]) -> None:
    """The person deleted these comments: their asks, and their copy of the words, go. Somebody
    else's ask goes only when the document confirms that its comment is gone."""
    rows = list(target.rows().filter(comment_ref__in=comment_refs))
    threads = None
    if any(str(r.asker_id) != str(user_id) for r in rows):
        threads = target.threads()
    drop = [
        r.pk
        for r in rows
        if str(r.asker_id) == str(user_id)
        or (threads is not None and _gone(_stored(threads, r.comment_ref)[0]))
    ]
    TaskAiAsk.objects.filter(pk__in=drop).delete()


# --- what the asker's AI apps are told -------------------------------------------------------


def _open(ctx: ToolContext):
    return TaskAiAsk.objects.filter(
        team_id=ctx.team_id,
        asker_id=ctx.user_id,
        done_at__isnull=True,
        cancelled_at__isnull=True,
        surface__in=(SURFACE_NOTE, SURFACE_TASK_BODY),
    )


def _live(target: Target, asks: list[TaskAiAsk]) -> list[TaskAiAsk]:
    """Those whose comment is still there, in a thread still open. A document that cannot be read
    takes nothing away: the words are the ones the person typed."""
    if not asks:
        return []
    threads = target.threads()
    if threads is None:
        return asks
    out = []
    for ask in asks:
        comment, resolved = _stored(threads, ask.comment_ref)
        if not _gone(comment) and not resolved:
            out.append(ask)
    return out


def _row(a: TaskAiAsk) -> dict[str, Any]:
    from origin.services import ai_asks  # noqa: PLC0415

    where = (
        {"note_type": NOTE_FAMILY[a.note_type], "note_id": a.note_id}
        if a.surface == SURFACE_NOTE
        else {}
    )
    row = ai_asks._row(a)
    del row["comment_id"]
    return {**row, **where, "thread_id": a.thread_ref, "reply_with": REPLY_WITH[a.surface]}


def body_rows(task_id: int, ctx: ToolContext) -> list[dict[str, Any]]:
    """The caller's waiting asks on one task's description, for `get_task`."""
    from origin.services import ai_asks  # noqa: PLC0415

    asks = list(
        _open(ctx)
        .filter(surface=SURFACE_TASK_BODY, task_id=task_id)
        .order_by("asked_at")[: ai_asks.TASK_CAP]
    )
    return [_row(a) for a in _live(Target(SURFACE_TASK_BODY, ctx.team_id, task_id), asks)]


def briefing_rows(ctx: ToolContext, project_id: int | None) -> list[dict[str, Any]]:
    """The caller's newest waiting asks in documents, for `get_my_briefing`."""
    from origin.services import ai_asks  # noqa: PLC0415

    readable = TaskMaster.objects.filter(readable_task_q(ctx, "")).values("pk")
    qs = _open(ctx).filter(Q(surface=SURFACE_NOTE) | Q(task__in=readable))
    if project_id is not None:
        qs = qs.filter(task__project_id=project_id)
    found = list(qs.select_related("task").order_by("-asked_at")[: ai_asks.SCAN_CAP])
    closed_ids = {a.task_id for a in found if a.task_id}
    closed = task_questions.closed_task_ids(closed_ids, ctx.team_id) if closed_ids else set()

    # Read each document once, and only until the briefing is full.
    live: dict[tuple, set[int] | None] = {}
    rows: list[dict[str, Any]] = []
    for a in found:
        if len(rows) >= ai_asks.BRIEFING_CAP:
            break
        if a.task_id in closed:
            continue
        key = (a.surface, a.task_id, a.note_type, a.note_id)
        if key not in live:
            if len(live) >= BRIEFING_DOCUMENTS:
                continue
            if a.surface == SURFACE_NOTE and not _readable_note(
                a.note_type, a.note_id, ctx.team_id, ctx.user_id
            ):
                live[key] = set()
            else:
                target = Target(a.surface, ctx.team_id, a.task_id, a.note_type, a.note_id)
                same = [b for b in found if (b.surface, b.task_id, b.note_type, b.note_id) == key]
                live[key] = {b.pk for b in _live(target, same)}
        if a.pk not in live[key]:
            continue
        task = {"task": a.task.display_id, "task_id": a.task_id} if a.task else {}
        rows.append({**task, **_row(a)})
    return rows


def with_note_asks(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """`get_note` augment, after `fetch_note` checked the access. One query while there is none."""
    from origin.services import ai_asks  # noqa: PLC0415

    note_id = payload.get("note_id")
    note_type = {"personal": 1, "team": 1, "shared": 1, "task": 2, "chat": 3}.get(
        str(args.get("note_type") or "").lower().strip()
    )
    if not ai_asks.enabled() or reader_app() is None or note_type is None:
        return payload
    if not isinstance(note_id, int):
        return payload
    target = Target(SURFACE_NOTE, ctx.team_id, note_type=note_type, note_id=note_id)
    asks = list(
        _open(ctx)
        .filter(surface=SURFACE_NOTE, note_type=note_type, note_id=note_id)
        .order_by("asked_at")[: ai_asks.TASK_CAP]
    )
    rows = [_row(a) for a in _live(target, asks)]
    return ai_asks._first(rows, payload) if rows else payload


# --- done ------------------------------------------------------------------------------------


def mark_done(ask_id: Any, ctx: ToolContext, app: str, reply_ref: str = "", **where: Any) -> bool:
    """Mark the caller's ask Done, when it is one of those `where` names. The first Done stands."""
    pk = int(ask_id) if str(ask_id).isdigit() else 0
    mine = _open(ctx).filter(pk=pk, **where)
    return bool(
        mine.update(done_at=timezone.now(), done_app=app, done_comment_ref=reply_ref[:REF_CHARS])
    )


def answered(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """`reply_to_note_comment` and `reply_to_task_body_comment` augment: `answers_ask` marks the ask
    of the thread that was just answered."""
    from origin.services import ai_asks  # noqa: PLC0415

    ask_id = mcp_args.get("answers_ask")
    app = reader_app()
    if ask_id in (None, "") or not ai_asks.enabled() or app is None:
        return payload
    thread_ref = payload.get("thread_id")
    reply_ref = str(payload.get("comment_id") or "")
    if not thread_ref or not reply_ref:
        return payload
    if "note_type" in payload:
        where = {
            "surface": SURFACE_NOTE,
            "note_type": {"personal": 1, "task": 2, "chat": 3}.get(payload["note_type"]),
            "note_id": payload.get("note_id"),
        }
    else:
        where = {"surface": SURFACE_TASK_BODY, "task_id": payload.get("task_id")}
    done = mark_done(ask_id, ctx, app, reply_ref, thread_ref=thread_ref, **where)
    return {**payload, "ask": ai_asks.MARKED if done else ai_asks.NOTHING_MARKED}


# --- the app ---------------------------------------------------------------------------------


def asks_of(target: Target) -> list[tuple[TaskAiAsk, str]]:
    """Every ask in one document that was not cancelled, with its state."""
    from origin.services import ai_asks  # noqa: PLC0415

    rows = list(
        target.rows()
        .filter(cancelled_at__isnull=True)
        .select_related("asker")
        .order_by("-pk")[:SHOWN_CAP]
    )
    closed = bool(
        target.task_id and rows and task_questions.closed_task_ids([target.task_id], target.team_id)
    )
    return [(a, ai_asks.state_of(a, closed)) for a in reversed(rows)]


def act(ask: TaskAiAsk, action: str) -> None:
    """The asker's own Mark done, Cancel and Ask again."""
    from origin.services import ai_asks  # noqa: PLC0415

    ai_asks.act(ask, action)
    if action == "again":
        TaskAiAsk.objects.filter(pk=ask.pk).update(done_comment_ref="")
