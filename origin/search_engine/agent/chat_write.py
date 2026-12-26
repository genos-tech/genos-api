"""The rules of the assistant's three chat writes: send, edit and delete a message (MIP-3518).

The write itself is the app's own (`services/chat_messages`), with the person as the actor, so its
rules on membership, sender, archive and view-only shares hold here as they do there. What this
module adds is what an assistant needs on top:

* **a card first.** `propose` runs when the model asks for a write and does nothing but read. It
  gives the facts the approval card shows and a `snapshot` of them: ids, and hashes of the texts.
  A write the person could not make is refused there, so it never becomes a card.
* **exactly the card.** `execute` runs only for the step the person approved: it reads that step
  again, reads the same facts again, and refuses when they are no longer those of the snapshot. The
  words a person typed on the card replace the model's; nothing else on it can be changed.
* **the person's own team.** A chat of another team, one shared with or offered to another team,
  and one with somebody in it who is not on the team are refused, when proposed and when approved.
* **the person's own messages**, for an edit and a delete. The app lets a chat's owner delete what
  others wrote; the assistant does not.

A task's card in a project chat and the comments under it are chat rows too. They are the task's,
and the task tools write them.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from django.db import transaction
from django.http import Http404

from origin.middleware.current_user import acting_as
from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    Message,
    MessageAttachment,
    ReadCursor,
)
from origin.models.common.team_models import ExternalGrant
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMembers
from origin.search_engine.agent import chat_target
from origin.search_engine.agent.model_fence import unfence_arguments
from origin.search_engine.agent.tools.base import (
    Proposed,
    ToolContext,
    ToolError,
    ToolForbidden,
    wrap_workspace_content,
)
from origin.search_engine.agent.tools.body_limits import check_body_size
from origin.search_engine.agent.tools.note_targets import parse_chat_ref
from origin.search_engine.chunkers.base import CHAT_TYPE_LABEL
from origin.services import app_links, chat_messages, message_via, plain_text
from origin.services.archive import ARCHIVED_MESSAGE
from origin.services.channel_scope import can_read_chat, channel_titles, chat_member_rows
from origin.services.external_grants import externally_shared
from origin.services.member_removal import active_team_member_ids

FLAG = "AGENT_CHAT_WRITE_TOOLS"
# The delete has a switch of its own, and needs both (`tools/base.py::FLAG_NEEDS`).
DELETE_FLAG = "AGENT_CHAT_DELETE_TOOL"

SEND, EDIT, DELETE = "send", "edit", "delete"
TOOL_NAMES = ("send_chat_message", "edit_chat_message", "delete_chat_message")

# How many people the card names; `count` always counts them all.
NAMES_SHOWN = 5
# The first message of a thread is there to recognise the thread by.
THREAD_TEXT_CHARS = 300

NO_CHAT = "Chat not found, or the person is not a member of it."
NO_MESSAGE = "Message not found, or the person is not in its chat."
NOT_TEXT = "`body_text` is required and must be non-empty."
OUTSIDE = (
    "This chat has people from outside the team in it, or is shared with another team. "
    "The assistant writes only in chats of the person's own team."
)
NOT_OWN = "The assistant changes only messages the person wrote. This one was written by another."
A_TASKS = (
    "This message is a task's card or a comment on a task. "
    "Use the task tools (`add_comment`, `update_comment`, `delete_comment`)."
)
MESSAGE_DELETED = "That message is already deleted."
NO_THREAD = "Thread not found, or its first message was deleted."
NOT_ONLY_TEXT = (
    "This message holds more than text (a file, a picture, a table, code), which an "
    "edit here would remove. The person can edit it in Genos."
)
NOT_APPROVED = "This needs the person's approval on its card first. Nothing was done."
CARD_IS_OLD = " Nothing was {done}. Propose it again if the person still wants it."
_DONE = {SEND: "sent", EDIT: "changed", DELETE: "deleted"}

# Why a card that was shown no longer holds (`_what_changed`).
UNCHECKABLE = "This card cannot be checked any more."
CHAT_CHANGED = "The chat was changed after the card was shown."
THREAD_CHANGED = "The thread was changed after the card was shown."
THREAD_START_CHANGED = "The thread's first message was changed after the card was shown."
MESSAGE_CHANGED = "The message was changed after the card was shown."
SOMEBODY_JOINED = "Somebody joined the chat after the card was shown."
MORE_TOLD = "More people would be told than the card showed."
TEXT_CHANGED = "The text was changed after the card was shown."

# A card opened again that no longer holds, and a refused approval, say why twice: the sentence
# (English, some written for the model) and this code, which the app writes in the person's language:
# `out_of_date_code` on the card, `error_code` on the `tool_call_error` event. A code an app does not
# know shows the sentence. The model reads the sentence alone.
_REASON_CODES = {
    UNCHECKABLE: "cannot_check",
    CHAT_CHANGED: "chat_changed",
    THREAD_CHANGED: "thread_changed",
    THREAD_START_CHANGED: "thread_start_changed",
    MESSAGE_CHANGED: "message_changed",
    SOMEBODY_JOINED: "somebody_joined",
    MORE_TOLD: "more_people_told",
    TEXT_CHANGED: "text_changed",
    NO_CHAT: "chat_unavailable",
    OUTSIDE: "outside_team",
    ARCHIVED_MESSAGE: "chat_archived",
    NO_THREAD: "thread_gone",
    NO_MESSAGE: "message_unavailable",
    NOT_OWN: "not_your_message",
    MESSAGE_DELETED: "message_deleted",
    A_TASKS: "task_message",
    NOT_ONLY_TEXT: "not_only_text",
}
# The code of every other sentence.
NOT_POSSIBLE = "not_possible"


def _reason_code(sentence: str) -> str:
    from origin.views.public.mcp.draft_write.message_markdown import (  # noqa: PLC0415
        NO_GROUP,
        NO_PERSON,
    )

    if sentence in (NO_GROUP, NO_PERSON):
        return "mention_gone"
    return _REASON_CODES.get(sentence, NOT_POSSIBLE)


def error_code(tool_name: str, error: Exception | None = None) -> str | None:
    """The code of a refused approval, for its event; None for every other tool."""
    if tool_name not in TOOL_NAMES:
        return None
    return getattr(error, "reason_code", None) or NOT_POSSIBLE


def refusal_code(tool_name: str, sentence: str) -> str:
    """The code of a refusal made before any card, for its event."""
    return _reason_code(sentence) if tool_name in TOOL_NAMES else NOT_POSSIBLE


# --------------------------------------------------------------------------- #
# Reading the facts                                                           #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Facts:
    """One write, as it would be made now."""

    action: str
    user: CustomUser
    channel: Channel
    title: str
    people: set[str]
    root: Message | None = None
    message: Message | None = None
    files: int = 0
    blocks: list[dict[str, Any]] | None = None
    notified: set[str] = field(default_factory=set)
    not_in_chat: set[str] = field(default_factory=set)


def _uuid(raw: Any, name: str) -> str:
    try:
        return str(uuid.UUID(raw.strip()))
    except (ValueError, AttributeError, TypeError):
        raise ToolError(f"`{name}` must be one id (a UUID), got {str(raw)[:80]!r}.") from None


def message_body(body_text: Any, ctx: ToolContext) -> list[dict[str, Any]]:
    """The blocks a message with this markdown holds, or `ToolError` saying what to change."""
    # The one reader of markdown for a chat message (MIP-3520). Imported here: the package files
    # an MCP tool, which imports the tools this module is imported by.
    from origin.views.public.mcp.draft_write.message_markdown import (  # noqa: PLC0415
        message_blocks,
    )

    if not isinstance(body_text, str) or not body_text.strip():
        raise ToolError(NOT_TEXT)
    check_body_size(body_text, "body_text")
    try:
        blocks = message_blocks(body_text.strip(), ctx, groups=True)
    except ToolError as exc:
        raise ToolError(str(exc).replace("A chat draft", "A chat message")) from None
    if not plain_text.body_text(blocks).strip():
        raise ToolError(NOT_TEXT)
    return blocks


def _people(channel: Channel) -> set[str]:
    """Everyone who reads the chat, the person included."""
    ids = {str(uid) for uid in chat_member_rows(channel).values_list("user_id", flat=True)}
    if channel.kind == ChannelKind.PM:
        ids |= {
            str(uid)
            for uid in ProjectMembers.objects.filter(
                project_id=channel.project_id, attendee__is_deleted=False
            ).values_list("attendee_id", flat=True)
        }
    return ids


def _writable_chat(
    channel: Channel | None, user: CustomUser, ctx: ToolContext, missing: str
) -> tuple[Channel, set[str]]:
    """The chat and its people, when the person may write in it now and it is their own team's."""
    if channel is None or channel.is_deleted:
        raise ToolError(missing)
    if not can_read_chat(channel, ctx.team_id, user.id):
        raise ToolForbidden(missing)
    shared = externally_shared(ExternalGrant.ObjectType.CHANNEL, channel.id) or (
        channel.project_id is not None
        and externally_shared(ExternalGrant.ObjectType.PROJECT, channel.project_id)
    )
    if str(channel.team_id) != str(ctx.team_id) or channel.is_external or shared:
        raise ToolForbidden(OUTSIDE)
    people = _people(channel)
    if (people | {str(user.id)}) - active_team_member_ids(ctx.team_id, people | {str(user.id)}):
        raise ToolForbidden(OUTSIDE)
    try:
        channel = chat_messages.writable_chat(user, channel.id)
    except Http404:
        raise ToolError(missing) from None
    except chat_messages.ChatWriteRefused as exc:
        raise ToolError(str(exc)) from None
    return channel, people


def _is_a_tasks(message: Message) -> bool:
    metadata = message.metadata or {}
    # A card from before the `task` column carries the task's id in its metadata alone.
    return message.task_id is not None or any(
        metadata.get(key) for key in ("taskId", "taskCommentId")
    )


def _mentions(channel: Channel, blocks: list) -> tuple[set[str], set[str]]:
    from origin.views.chat.message_views import (  # noqa: PLC0415 (import cycle)
        _split_mentions_by_membership,
    )

    return _split_mentions_by_membership(channel, blocks)


def _send_facts(args: dict[str, Any], user: CustomUser, ctx: ToolContext) -> _Facts:
    from origin.services.v3_activity import thread_participant_ids  # noqa: PLC0415

    if not isinstance(args.get("chat_id"), str) or not args["chat_id"].strip():
        raise ToolError("`chat_id` is required: the chat's id (a UUID) or its Genos URL.")
    chat_id, thread_id = parse_chat_ref(args["chat_id"], args.get("thread_id"))
    channel, people = _writable_chat(
        Channel.objects.filter(id=_uuid(chat_id, "chat_id")).first(), user, ctx, NO_CHAT
    )
    root = None
    if thread_id:
        rows = Message.seen_by(user.id).select_related("sender", "thread_root__sender")
        root = rows.filter(id=_uuid(thread_id, "thread_id"), channel=channel).first()
        if root is not None and root.is_thread_reply and root.thread_root_id:
            root = root.thread_root
        if root is None or root.deleted_at is not None:
            raise ToolError(NO_THREAD)
        if _is_a_tasks(root):
            raise ToolError(A_TASKS)

    blocks = message_body(args.get("body_text"), ctx)
    mentioned, not_in_chat = _mentions(channel, blocks)
    if root is None:
        notified = people
    else:
        reply = Message(channel=channel, sender=user, thread_root=root, parent=root)
        notified = mentioned | thread_participant_ids(reply=reply, parent=root, actor=user)
    return _Facts(
        action=SEND,
        user=user,
        channel=channel,
        title=channel_titles([channel], str(user.id)).get(channel.id, ""),
        people=people,
        root=root,
        blocks=blocks,
        notified=(notified & people) - {str(user.id)},
        not_in_chat=not_in_chat,
    )


def _holds_only_text(blocks: Any) -> bool:
    from origin.views.public.mcp.draft_write.message_markdown import (  # noqa: PLC0415
        TEXT_BLOCKS,
    )

    return isinstance(blocks, list) and all(
        isinstance(block, dict)
        and block.get("type") in TEXT_BLOCKS
        and _holds_only_text(block.get("children") or [])
        for block in blocks
    )


def _own_message_facts(
    action: str, args: dict[str, Any], user: CustomUser, ctx: ToolContext
) -> _Facts:
    message = (
        Message.seen_by(user.id)
        .select_related("channel", "sender", "thread_root__sender")
        .filter(id=_uuid(args.get("message_id"), "message_id"))
        .first()
    )
    channel, people = _writable_chat(message and message.channel, user, ctx, NO_MESSAGE)
    if message.sender_id != user.id:
        raise ToolForbidden(NOT_OWN)
    if message.deleted_at is not None:
        raise ToolError(MESSAGE_DELETED)
    if _is_a_tasks(message):
        raise ToolError(A_TASKS)
    files = MessageAttachment.all_rows.filter(message=message).count()
    blocks, not_in_chat = None, set()
    if action == EDIT:
        if files or not _holds_only_text(message.body):
            raise ToolError(NOT_ONLY_TEXT)
        blocks = message_body(args.get("body_text"), ctx)
        # An edit tells nobody again, a person it newly mentions included.
        not_in_chat = _mentions(channel, blocks)[1]
    return _Facts(
        action=action,
        user=user,
        channel=channel,
        title=channel_titles([channel], str(user.id)).get(channel.id, ""),
        people=people,
        root=message.thread_root if message.is_thread_reply else None,
        message=message,
        files=files,
        blocks=blocks,
        not_in_chat=not_in_chat,
    )


def _facts(action: str, args: dict[str, Any], ctx: ToolContext) -> _Facts:
    user = CustomUser.objects.filter(pk=ctx.user_id, is_deleted=False).first()
    if user is None:
        raise ToolForbidden(NO_CHAT)
    if action == SEND:
        return _send_facts(args, user, ctx)
    return _own_message_facts(action, args, user, ctx)


# --------------------------------------------------------------------------- #
# The snapshot: what the card showed                                          #
# --------------------------------------------------------------------------- #


def _without_ids(node: Any) -> Any:
    """Blocks without the random `id` each one gets when it is made."""
    if isinstance(node, list):
        return [_without_ids(item) for item in node]
    if isinstance(node, dict):
        return {k: _without_ids(v) for k, v in node.items() if k != "id"}
    return node


def _hash(value: Any) -> str:
    text = json.dumps(_without_ids(value), sort_keys=True, ensure_ascii=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _snapshot(facts: _Facts) -> dict[str, Any]:
    """Ids and hashes only, never a text or a name: it stays on the step when the step's own
    texts are cleared."""
    message, root = facts.message, facts.root
    snapshot = {
        "v": 1,
        "action": facts.action,
        "chat": _hash([str(facts.channel.id), facts.channel.kind, facts.title]),
        "thread": str(root.id) if root else None,
        "message": str(message.id) if message else None,
        "message_text": _hash([message.body, facts.files]) if message else None,
        "text": _hash(facts.blocks) if facts.blocks is not None else None,
    }
    if facts.action == SEND:
        snapshot["thread_text"] = _hash(root.body) if root else None
        snapshot["people"] = sorted(facts.people)
        snapshot["notified"] = sorted(facts.notified)
    return snapshot


def _what_changed(shown: Any, now: dict[str, Any]) -> str | None:
    """Why the card no longer holds, in a sentence, or None."""
    if not isinstance(shown, dict) or shown.get("v") != now["v"]:
        return UNCHECKABLE
    for key, sentence in (
        ("action", UNCHECKABLE),
        ("chat", CHAT_CHANGED),
        ("thread", THREAD_CHANGED),
        ("thread_text", THREAD_START_CHANGED),
        ("message", MESSAGE_CHANGED),
        ("message_text", MESSAGE_CHANGED),
    ):
        if shown.get(key) != now.get(key):
            return sentence
    if set(now.get("people") or ()) - set(shown.get("people") or ()):
        return SOMEBODY_JOINED
    if set(now.get("notified") or ()) - set(shown.get("notified") or ()):
        return MORE_TOLD
    if shown.get("text") != now["text"]:
        return TEXT_CHANGED
    return None


# --------------------------------------------------------------------------- #
# The card                                                                    #
# --------------------------------------------------------------------------- #


def _names(user_ids: set[str], limit: int | None = None) -> list[str]:
    names = CustomUser.objects.filter(id__in=user_ids).order_by("username", "id")
    return list(names.values_list("username", flat=True)[:limit])


def _card(facts: _Facts, out_of_date: str | None = None) -> dict[str, Any]:
    """The facts for the person. For the app's card only: the model never reads them."""
    channel, root, message = facts.channel, facts.root, facts.message
    chat_type = CHAT_TYPE_LABEL[channel.kind]
    thread = message_card = None
    if root is not None:
        thread = {
            "thread_id": str(root.id),
            "sender_name": root.sender.username if root.sender else None,
            "text": plain_text.message_text(root)[:THREAD_TEXT_CHARS],
        }
    if message is not None:
        message_card = {
            "message_id": str(message.id),
            "text": plain_text.message_text(message),
            "blocks": message.body,
            "files": facts.files,
            # Above 0, the message starts a thread.
            "reply_count": message.reply_count,
            "sent_at": message.ts_sent_at.isoformat() if message.ts_sent_at else None,
        }
    return {
        "action": facts.action,
        "chat_id": str(channel.id),
        "chat_type": chat_type,
        "chat_name": facts.title,
        "chat_url": app_links.chat_url(chat_type, str(channel.id), str(root.id) if root else None),
        "people_count": len(facts.people),
        "thread": thread,
        "message": message_card,
        # What will be stored, block for block: the card draws these, not the model's markdown.
        "blocks": facts.blocks,
        "notifies": {
            "count": len(facts.notified),
            "names": _names(facts.notified, NAMES_SHOWN),
        },
        "mentioned_not_in_chat": _names(facts.not_in_chat, NAMES_SHOWN),
        "mentioned_not_in_chat_count": len(facts.not_in_chat),
        "out_of_date": out_of_date,
        "out_of_date_code": _reason_code(out_of_date) if out_of_date else None,
    }


def propose(
    action: str, args: dict[str, Any], ctx: ToolContext, shown: Any = None, again: bool = False
) -> Proposed:
    """What the card of this call shows, and the snapshot to hold the approval to.

    `again`: the card is built a second time, for a conversation that is opened again. `shown` is
    then the snapshot kept with the step, and a card that no longer holds says so (`out_of_date`)
    instead of being refused.
    """
    try:
        facts = _facts(action, unfence_arguments(args), ctx)
        if action == SEND and not again:
            chat_target.check(facts.channel, facts.title, args.get("body_text"), ctx)
    except ToolError as exc:
        if not again:
            raise
        why = str(exc)
        chat = {"action": action, "out_of_date": why, "out_of_date_code": _reason_code(why)}
        return Proposed(snapshot={}, card={"chat": chat})
    snapshot = _snapshot(facts)
    old = _what_changed(shown, snapshot) if again else None
    return Proposed(snapshot=snapshot, card={"chat": _card(facts, old)})


# --------------------------------------------------------------------------- #
# Making the write                                                            #
# --------------------------------------------------------------------------- #


def _approved_step(tool_name: str, args: dict[str, Any], ctx: ToolContext):
    """The step this call was approved on, locked; `ToolForbidden` for every other caller.

    `ctx.approved_step_id` is set by the approve path alone, and it is not taken at its word: the
    row has to say that this person approved this tool with these arguments, and that it has not
    run."""
    from origin.search_engine.agent import approval_edits  # noqa: PLC0415 (import cycle)
    from origin.search_engine.agent.controller import is_pending_step  # noqa: PLC0415
    from origin.search_engine.models import AgentStep  # noqa: PLC0415

    step = (
        AgentStep.objects.select_for_update(of=("self",))
        .select_related("run")
        .filter(step_id=ctx.approved_step_id)
        .first()
        if ctx.approved_step_id is not None
        else None
    )
    if (
        step is None
        or step.tool_name != tool_name
        or step.decision != "approve"
        or step.decided_at is None
        or not is_pending_step(step)
        or step.run.status != "running"
        or step.run.pending_approval_token is not None
        or str(step.run.user_id) != str(ctx.user_id)
        or str(step.run.team_id) != str(ctx.team_id)
        or not isinstance(step.approval_snapshot_json, dict)
    ):
        raise ToolForbidden(NOT_APPROVED)
    approved = approval_edits.apply_edits(
        step.arguments_json, step.edited_arguments_json or {}, for_run=True
    )
    if unfence_arguments(approved) != args:
        raise ToolForbidden(NOT_APPROVED)
    return step


def _or_say_nothing_was_done(action: str, step: Callable[[], Any]) -> Any:
    """`step()`; a refusal, the app's own included, ends with the sentence that nothing was done,
    and carries the code of its reason (`reason_code`)."""
    try:
        return step()
    except Http404:
        why, kind = NO_CHAT, ToolError
    except (ToolError, chat_messages.ChatWriteRefused) as exc:
        why = str(exc)
        kind = ToolForbidden if isinstance(exc, ToolForbidden) else ToolError
    refusal = kind(f"{why}{CARD_IS_OLD.format(done=_DONE[action])}")
    refusal.reason_code = _reason_code(why)
    raise refusal from None


def _send(facts: _Facts, step: Any) -> tuple[Message, list]:
    from origin.services.schedule_delivery import _read_to_the_end  # noqa: PLC0415

    caught_up = facts.root is None and _read_to_the_end(facts.user.id, facts.channel)
    sent = chat_messages.send_message(
        facts.user,
        facts.channel.id,
        body=facts.blocks,
        body_text=plain_text.body_text(facts.blocks[:1]),
        parent_id=facts.root.id if facts.root else None,
        # One approval, one message: the same step sent again gets the row it made.
        correlation_id=f"agent-step:{step.run_id}:{step.step_id}",
    )
    if sent.message.sender_id != facts.user.id or _hash(sent.message.body) != _hash(facts.blocks):
        raise ToolError("The chat did not take the message.")
    if caught_up:
        # The app marks what a person sends as read; nobody is there to do it here.
        ReadCursor.objects.update_or_create(
            user_id=facts.user.id,
            channel=facts.channel,
            thread_root=None,
            defaults={"last_read_message": sent.message},
        )
    return sent.message, sent.activities


def _still_the_card(action: str, args: dict[str, Any], step: Any, ctx: ToolContext) -> _Facts:
    """The facts of the write, when what the card showed still holds; `ToolError` otherwise."""
    _lock(action, args)
    # What was proposed, looked at again. The words a person typed on the card are read after: they
    # replace the proposed ones, and excuse nothing else that changed.
    facts = _facts(action, unfence_arguments(step.arguments_json), ctx)
    if why := _what_changed(step.approval_snapshot_json, _snapshot(facts)):
        raise ToolError(why)
    return _facts(action, args, ctx) if step.edited_arguments_json else facts


def _write(facts: _Facts, step: Any) -> tuple[Message, list]:
    """The app's own write, and the activities it filed."""
    if facts.action == SEND:
        return _send(facts, step)
    if facts.action == DELETE:
        return chat_messages.delete_message(facts.user, facts.message.id), []
    message = chat_messages.edit_message(
        facts.user,
        facts.message.id,
        body=facts.blocks,
        body_text=plain_text.body_text(facts.blocks[:1]),
    )
    return message, []


def execute(tool_name: str, action: str, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Make the approved write, or refuse with a sentence and change nothing."""
    from origin.services import realtime_push  # noqa: PLC0415

    with transaction.atomic():
        step = _approved_step(tool_name, args, ctx)
        facts = _or_say_nothing_was_done(action, lambda: _still_the_card(action, args, step, ctx))
        with acting_as(facts.user, message_via.ASSISTANT):
            message, activities = _or_say_nothing_was_done(action, lambda: _write(facts, step))
    # Open screens: the app's own writes are relayed by genos-sockets, this one has nobody else.
    if action == DELETE:
        realtime_push.push_messages_deleted(facts.channel, [message])
    else:
        realtime_push.push_message(
            message, realtime_push.CREATED if action == SEND else realtime_push.UPDATED
        )
        realtime_push.push_activities(activities)
    return _result(facts, message)


def _lock(action: str, args: dict[str, Any]) -> None:
    """Hold the rows the facts are read from until the write is done, so what is compared with the
    card is what is written. A send: the chat, then the thread's first message, the order the
    app's own send takes them in. An edit or a delete: the message."""
    if action == SEND:
        chat_id, thread_id = parse_chat_ref(args.get("chat_id"), args.get("thread_id"))
        list(Channel.objects.select_for_update().filter(id=_uuid(chat_id, "chat_id")))
        if not thread_id:
            return
        thread_id = _uuid(thread_id, "thread_id")
        given = Message.all_rows.filter(id=thread_id).values_list("thread_root_id", flat=True)
        message_id = given.first() or thread_id
    else:
        message_id = _uuid(args.get("message_id"), "message_id")
    list(Message.all_rows.select_for_update().filter(id=message_id))


def _result(facts: _Facts, message: Message) -> dict[str, Any]:
    """What the model reads. Names and texts are fenced: they are data."""
    chat_type = CHAT_TYPE_LABEL[facts.channel.kind]
    thread_id = str(facts.root.id) if facts.root else None
    out: dict[str, Any] = {
        "status": {SEND: "sent", EDIT: "edited", DELETE: "deleted"}[facts.action],
        "message_id": str(message.id),
        "chat_type": chat_type,
        "chat_id": str(facts.channel.id),
        "chat_name": wrap_workspace_content(facts.title),
        "thread_id": thread_id,
        "chat_url": app_links.chat_url(chat_type, str(facts.channel.id), thread_id),
    }
    if facts.blocks is not None:
        # The words that were stored: the person may have changed the proposed ones.
        key = "sent_text" if facts.action == SEND else "new_text"
        out[key] = wrap_workspace_content(plain_text.body_text(facts.blocks))
        if facts.not_in_chat:
            out["mentioned_but_not_in_this_chat"] = [
                wrap_workspace_content(name) for name in _names(facts.not_in_chat, NAMES_SHOWN)
            ]
            # All of them: the list above holds at most `NAMES_SHOWN`.
            out["mentioned_but_not_in_this_chat_count"] = len(facts.not_in_chat)
    if facts.action == SEND:
        out["people_notified"] = len(facts.notified)
    out["__summary__"] = {
        SEND: "Sent the message.",
        EDIT: "Edited the message.",
        DELETE: "Deleted the message.",
    }[facts.action]
    return out
