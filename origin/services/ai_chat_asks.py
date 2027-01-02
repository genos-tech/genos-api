"""Ask your AI app from a chat message or a thread reply (MIP-4344).

The design of `ai_asks` (MIP-4335) for chat. Two things differ:

* **No copy of the words.** The row names the message, and what an AI app is told is read from the
  message as its sender reads it. So the words are stored and protected as messages are, and a
  deleted message takes the ask's words with it.
* **Nothing is posted.** A chat has no comment thread that only the asker writes in, and an AI app
  does not post in the person's name. `finish_ask` marks the ask Done with a short result that only
  the asker is shown, under their message.

**Who can make an ask.** Only a signed-in person in Genos, on the message send and edit routes, for
their own apps. A scheduled message, a webhook, an import, a task comment's copy, a task card and
anything an AI app or a key writes go other ways, or are refused here. A draft an AI app wrote asks
nothing through a mention it brought with it.
"""

from __future__ import annotations

import logging
from typing import Any

from django.db import transaction
from django.utils import timezone

from origin.models.chat.draft_models import ChatDraft
from origin.models.chat.unified_models import Channel, Message
from origin.models.task.task_ai_ask_models import TaskAiAsk
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.chunkers.base import CHAT_TYPE_LABEL
from origin.services import ai_asks, chat_drafts, message_via
from origin.services.channel_scope import chat_member_q
from origin.services.task_answer_pickup import reader_app

log = logging.getLogger(__name__)

SURFACE_CHAT = "chat"
REPLY_WITH = "finish_ask"
RESULT_CHARS = 500
# A chat shows the asker their newest asks, this many at most.
SHOWN_CAP = 100


# --- making an ask (the person's typed message, and nothing else) -----------------------------


def draft_asks(user_id, metadata: Any) -> bool:
    """Read before a send: does it name a draft whose text already holds the mention? Then an AI
    app may have put it there, and it asks nothing. A draft that is no longer there answers yes:
    what it held cannot be told."""
    draft_id = metadata.get(chat_drafts.SENT_KEY) if isinstance(metadata, dict) else None
    if not draft_id or not ai_asks.enabled():
        return False
    try:
        body = ChatDraft.objects.filter(pk=draft_id, user_id=user_id).values_list("body", flat=True)
        found = list(body[:1])
        return not found or ai_asks.asks_ai(found[0])
    except Exception:  # noqa: BLE001
        log.warning("MIP-4344: could not read the draft being sent", exc_info=True)
        return True


def _plain(message: Message) -> bool:
    """A message a person wrote themselves: not one AI wrote, a task's card or a comment's copy."""
    metadata = message.metadata or {}
    return not any(k in metadata for k in (message_via.KEY, "taskId", "taskCommentId"))


def after_send(request, message: Message, from_asking_draft: bool) -> None:
    """The send route stored `message`. Never fails the send."""
    try:
        if not ai_asks.enabled() or from_asking_draft or not ai_asks.typed_by_person(request):
            return
        user_id = request.user.id
        if str(message.sender_id) != str(user_id) or not _plain(message):
            return
        if not ai_asks.asks_ai(message.body) or not ai_asks.plan_allows(user_id):
            return
        # A re-sent message is the same row: its ask stays as it is.
        with transaction.atomic():
            _file(message)
    except Exception:  # noqa: BLE001 - the message is sent; it reads as a plain message
        log.warning("MIP-4344: could not file the ask", exc_info=True)


def _file(message: Message) -> None:
    TaskAiAsk.objects.get_or_create(
        surface=SURFACE_CHAT,
        comment_ref=str(message.pk),
        defaults={
            "team_id": message.channel.team_id,
            "asker_id": message.sender_id,
            "thread_ref": str(message.channel_id),
            **ai_asks._fresh(""),
        },
    )


def before_edit(request, message_id) -> tuple[bool, bool] | None:
    """Read before the edit route saves: had the message the mention, and was it the person's own
    typing. None when there is nothing to do."""
    try:
        if not ai_asks.enabled() or not ai_asks.typed_by_person(request):
            return None
        message = Message.seen_by(request.user.id).filter(pk=message_id).first()
        if message is None:
            return None
        message.read_as(request.user.id)
        return ai_asks.asks_ai(message.body), _plain(message)
    except Exception:  # noqa: BLE001 - also an id that is not one: the edit answers for it
        log.warning("MIP-4344: could not read the message before its edit", exc_info=True)
        return None


def after_edit(request, message: Message, before: tuple[bool, bool] | None) -> None:
    """The person edited their message: the ask changes with it. Never fails the edit."""
    if before is None:
        return
    had, typed = before
    try:
        message.read_as(request.user.id)
        has = ai_asks.asks_ai(message.body)
        row = TaskAiAsk.objects.filter(surface=SURFACE_CHAT, comment_ref=str(message.pk)).first()
        with transaction.atomic():
            if row is None:
                if has and not had and typed and ai_asks.plan_allows(message.sender_id):
                    _file(message)
            elif row.done_at is None and row.cancelled_at is None:
                if not has:
                    TaskAiAsk.objects.filter(pk=row.pk).update(cancelled_at=timezone.now())
                else:
                    TaskAiAsk.objects.filter(pk=row.pk).update(seen_at=None, seen_app="")
    except Exception:  # noqa: BLE001
        log.warning("MIP-4344: could not update the ask", exc_info=True)


# --- what the asker's AI apps are told --------------------------------------------------------


def _open(ctx: ToolContext):
    return TaskAiAsk.objects.filter(
        team_id=ctx.team_id,
        asker_id=ctx.user_id,
        surface=SURFACE_CHAT,
        done_at__isnull=True,
        cancelled_at__isnull=True,
    )


def _rows(ctx: ToolContext, asks: list[TaskAiAsk], cap: int) -> list[dict[str, Any]]:
    """The asks whose message still stands, in a chat the asker is still in, as get_* rows."""
    if not asks:
        return []
    messages = {
        str(m.pk): m
        for m in Message.seen_by(ctx.user_id)
        .filter(
            channel__in=Channel.objects.filter(chat_member_q(ctx.user_id)),
            pk__in=[a.comment_ref for a in asks],
            sender_id=ctx.user_id,
            deleted_at__isnull=True,
        )
        .select_related("channel")
    }
    rows = []
    for ask in asks:
        message = messages.get(ask.comment_ref)
        if message is None:
            continue
        message.read_as(ctx.user_id)
        # Text AI has since written over it is not the person's ask.
        if not _plain(message) or not ai_asks.asks_ai(message.body):
            continue
        ask.text = ai_asks._words(message.body)
        row = ai_asks._row(ask)
        del row["comment_id"]
        thread = message.thread_root_id
        rows.append(
            {
                **row,
                "chat_type": CHAT_TYPE_LABEL.get(message.channel.kind),
                "chat_id": str(message.channel_id),
                "thread_id": str(thread) if thread else None,
                "message_id": str(message.pk),
                "reply_with": REPLY_WITH,
            }
        )
        if len(rows) >= cap:
            break
    return rows


def briefing_rows(ctx: ToolContext) -> list[dict[str, Any]]:
    asks = list(_open(ctx).order_by("-asked_at")[: ai_asks.SCAN_CAP])
    return _rows(ctx, asks, ai_asks.BRIEFING_CAP)


def with_chat_asks(
    payload: dict[str, Any], args: dict[str, Any], mcp_args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """`get_chat_thread` augment, after the tool checked the access."""
    channel_id = payload.get("chat_id")
    if not ai_asks.enabled() or reader_app() is None or not channel_id:
        return payload
    asks = list(
        _open(ctx).filter(thread_ref=str(channel_id)).order_by("asked_at")[: ai_asks.SCAN_CAP]
    )
    rows = _rows(ctx, asks, ai_asks.TASK_CAP)
    return ai_asks._first(rows, payload) if rows else payload


# --- done -------------------------------------------------------------------------------------


def finish(ctx: ToolContext, ask_id: Any, result: Any) -> dict[str, Any]:
    """`finish_ask`: the caller's own chat ask is Done, with what came of it."""
    app = reader_app()
    if not ai_asks.enabled() or app is None:
        raise ToolError("There is no ask to finish here.")
    text = " ".join(str(result or "").split())
    if not text:
        raise ToolError("`result` is required: say in a sentence or two what you did.")
    if len(text) > RESULT_CHARS:
        raise ToolError(f"`result` is at most {RESULT_CHARS} characters.")
    pk = int(ask_id) if str(ask_id).isdigit() else 0
    done = _open(ctx).filter(pk=pk).update(done_at=timezone.now(), done_app=app, done_text=text)
    if not done:
        raise ToolError(ai_asks.NOTHING_MARKED)
    return {"ask_id": pk, "ask": ai_asks.MARKED}


# --- the app ----------------------------------------------------------------------------------


def own_asks(channel_id, user_id) -> list[tuple[TaskAiAsk, str]]:
    """The caller's asks in one chat that were not cancelled. Nobody else's: to the others in the
    chat an ask is only its words."""
    rows = list(
        TaskAiAsk.objects.filter(
            surface=SURFACE_CHAT,
            thread_ref=str(channel_id),
            asker_id=user_id,
            cancelled_at__isnull=True,
        ).order_by("-pk")[:SHOWN_CAP]
    )
    return [(a, ai_asks.state_of(a, False)) for a in reversed(rows)]


def act(ask: TaskAiAsk, action: str) -> None:
    """The asker's own Mark done, Cancel and Ask again."""
    ai_asks.act(ask, action)
    if action == "again":
        TaskAiAsk.objects.filter(pk=ask.pk).update(done_text="")
