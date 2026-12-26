"""An answer typed inside a notification on the phone (MIP-4040).

iOS wakes a closed app for such an answer without starting its screens, so the app's own session is
not there to send it. The notification brings what is needed instead: `offer` puts a pass into its
sealed part (`app_push_message`), and the phone gives the pass back with the text. A pass

* writes ONE message, in the chat or thread of the message the notification was about, as the
  person whose phone it is. It opens nothing else and reads nothing;
* ends with the phone's registration, so with a sign-out, a password reset or an ended session,
  and after `PASS_SECONDS`;
* names the message it will make (`id`, the message's `correlation_id`). The same answer sent
  again, by the phone or by the app's own queue, makes no second message.

Everything a member may not write is refused by `chat_messages.send_message`, as in the app.
"""

from __future__ import annotations

import logging
import re
import uuid

from django.core import signing
from django.db.models import Q
from django.http import Http404

from origin.models.chat.unified_models import Message, ReadCursor, main_timeline_q
from origin.services import app_push_devices, chat_messages, realtime_push, v3_activity
from origin.services.app_badge import app_badge_total

logger = logging.getLogger(__name__)

_SALT = "app-push-reply"
# A notification can stay in the notification centre for days.
PASS_SECONDS = 7 * 24 * 3600
MOST_CHARACTERS = 10_000
# What a person wrote in a chat or a thread. A task's comments are answered on the task.
ANSWERABLE = ("chats", "thread_replies", "mention_chat")

# As the phone app finds an address in what is typed (genos-mobile, `shared/compose.ts`).
_ADDRESS = re.compile(r"https?://[^\s<>\"'`\u3000-\u30ff\u3400-\u9fff\uff00-\uffef]+", re.I)
_AFTER = ".,;:!?。、，．！？」』）]}"


class ReplyRefused(Exception):
    def __init__(self, payload: dict, status: int):
        super().__init__(payload.get("error"))
        self.payload = payload
        self.status = status


def can_answer(user, message, category: str) -> bool:
    """Whether a notification of `category` about `message` gets a Reply for `user`."""
    if message is None or category not in ANSWERABLE or v3_activity.is_task_comment(message):
        return False
    try:
        chat_messages.writable_chat(user, message.channel_id)
    except (Http404, chat_messages.ChatWriteRefused):
        return False
    return True


def offer(device, message) -> dict:
    """The pass for one notification to one phone: `{id, pass, chat}`, and `thread` in a thread.
    The place is for the app's own queue, which sends what could not be sent with the pass."""
    reply_id = str(uuid.uuid4())
    content = {"d": device.pk.hex, "m": message.pk.hex, "i": reply_id}
    root_id = message.thread_root_id
    return {
        "id": reply_id,
        "pass": signing.dumps(content, salt=_SALT),
        "chat": str(message.channel_id),
        **({"thread": str(root_id)} if root_id else {}),
    }


def _paragraph(line: str) -> dict:
    content: list[dict] = []
    start = 0
    for match in _ADDRESS.finditer(line):
        address = match.group().rstrip(_AFTER)
        while address.endswith(")") and address.count(")") > address.count("("):
            address = address[:-1].rstrip(_AFTER)
        if address.lower() in ("http://", "https://", "http:", "https:", "http:/", "https:/"):
            continue
        if match.start() > start:
            content.append({"type": "text", "text": line[start : match.start()], "styles": {}})
        text = {"type": "text", "text": address, "styles": {}}
        content.append({"type": "link", "href": address, "content": [text]})
        start = match.start() + len(address)
    if start < len(line):
        content.append({"type": "text", "text": line[start:], "styles": {}})
    return {"type": "paragraph", "props": {}, "content": content, "children": []}


def _read(given) -> tuple:
    """`(device, message, reply id)` of a pass that still holds."""
    ended = ReplyRefused({"error": "reply_ended"}, 403)
    try:
        said = signing.loads(given, salt=_SALT, max_age=PASS_SECONDS)
        device = app_push_devices.reachable_device(uuid.UUID(said["d"]))
        message_id, reply_id = uuid.UUID(said["m"]), str(uuid.UUID(said["i"]))
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        raise ended from None
    if device is None:
        raise ended
    message = (
        Message.all_rows.filter(pk=message_id)
        .only("id", "channel_id", "thread_root_id", "seq")
        .first()
    )
    if message is None:
        raise ended
    return device, message, reply_id


def _read_until(user, answered, sent) -> None:
    """Reading a notification and answering it reads the message. The mark moves only when that
    message is all that was unread there: what came before or since may not have been seen."""
    from origin.views.chat.read_cursor_views import advance_cursor  # noqa: PLC0415

    root_id = answered.thread_root_id
    cursor = (
        ReadCursor.objects.filter(user=user, channel_id=sent.channel_id, thread_root_id=root_id)
        .select_related("last_read_message")
        .first()
    )
    reached = cursor.last_read_message.seq if cursor and cursor.last_read_message_id else -1
    there = main_timeline_q() if root_id is None else Q(thread_root_id=root_id)
    unseen = (
        Message.seen_by(user.id)
        .filter(there, channel_id=sent.channel_id, seq__gt=reached, seq__lt=sent.seq)
        .filter(deleted_at__isnull=True)
        .exclude(pk=answered.pk)
        .exclude(sender_id=user.id)
    )
    if unseen.exists():
        return
    _, cleared = advance_cursor(
        user=user, channel=sent.channel, target=sent, thread_root_id=root_id
    )
    if cleared:
        realtime_push.push_activity_read(user.id, cleared, True)


def send(given, text) -> dict:
    """Write the answer. `{badge}`: the number for the app's icon now, or None when not known."""
    if not isinstance(given, str) or not isinstance(text, str) or not text.strip():
        raise ReplyRefused({"error": "invalid"}, 400)
    if len(text) > MOST_CHARACTERS:
        raise ReplyRefused({"error": "too_long"}, 400)
    device, answered, reply_id = _read(given)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").strip().split("\n")
    try:
        sent = chat_messages.send_message(
            device.user,
            answered.channel_id,
            body=[_paragraph(line) for line in lines],
            body_text=lines[0].strip(),
            parent_id=answered.thread_root_id,
            correlation_id=reply_id,
        )
    except chat_messages.ChatWriteRefused as refused:
        raise ReplyRefused(refused.payload, refused.status) from None
    # The app's own sends are relayed by genos-sockets. This one has nobody else to do it.
    realtime_push.push_message(sent.message, realtime_push.CREATED)
    realtime_push.push_activities(sent.activities)
    try:
        _read_until(device.user, answered, sent.message)
    except Exception:  # noqa: BLE001 — it is sent: a read mark must not make the phone say it is not
        logger.warning("[apns] reply read mark failed", exc_info=True)
    return {"badge": app_badge_total(device.user_id, device.team_id)}
