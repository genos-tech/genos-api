"""An answer typed inside a notification on the phone (MIP-4040).

iOS wakes a closed app for such an answer without starting its screens, so the app's own session is
not there to send it. The notification brings what is needed instead: `offer` puts a pass into its
sealed part (`app_push_message`), and the phone gives the pass back with the text. A pass

* writes ONE message, in the chat or thread of the message the notification was about, as the
  person whose phone it is. One about a task comment (or a mention in one) writes ONE comment on
  that task instead (MIP-4049). It opens nothing else and reads nothing;
* ends with the phone's registration, so with a sign-out, a password reset or an ended session,
  and after `PASS_SECONDS`;
* names what it will make (`id`, the `correlation_id` of the message or the comment). The same
  answer sent again, by the phone or by the app itself, makes no second one.

Everything a member may not write is refused as in the app: a message by
`chat_messages.send_message`, a comment by the checks of the comment route (`TaskCommentsView`).
"""

from __future__ import annotations

import logging
import re
import uuid

from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.http import Http404

from origin.middleware.current_user import acting_as
from origin.models.chat.unified_models import Message, ReadCursor, main_timeline_q
from origin.models.task.task_models import TaskComments
from origin.services import (
    app_push_devices,
    chat_messages,
    create_correlation,
    realtime_push,
    unified_writer,
    v3_activity,
)
from origin.services.app_badge import app_badge_total
from origin.services.archive import archived_task_response
from origin.services.channel_scope import is_chat_member
from origin.services.content_filter import REFUSED_STATUS, check_text
from origin.services.task_comment_ids import next_task_comment_id
from origin.views.utils.scope_guards import can_access_task

logger = logging.getLogger(__name__)

_SALT = "app-push-reply"
# A notification can stay in the notification centre for days.
PASS_SECONDS = 7 * 24 * 3600
MOST_CHARACTERS = 10_000
# What a person wrote in a chat or a thread.
ANSWERABLE = ("chats", "thread_replies", "mention_chat")
# A task comment, and a mention in one. The answer is a comment on the task.
ANSWERABLE_COMMENT = ("task_comments", "mention_chat")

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
    if message is None:
        return False
    if v3_activity.is_task_comment(message):
        return category in ANSWERABLE_COMMENT and _refused_task(user, message.task_id) is None
    if category not in ANSWERABLE:
        return False
    try:
        chat_messages.writable_chat(user, message.channel_id)
    except (Http404, chat_messages.ChatWriteRefused):
        return False
    return True


def _refused_task(user, task_id) -> ReplyRefused | None:
    """Why `user` may not comment on the task now, or None."""
    if not can_access_task(task_id, user.id):
        return ReplyRefused({"error": "not_found"}, 404)
    if archived := archived_task_response(task_id, user.id):
        return ReplyRefused(archived.data, archived.status_code)
    return None


def offer(device, message) -> dict:
    """The pass for one notification to one phone: `{id, pass}` and the place, which is for the
    app itself when the pass did not get the answer through: `chat`, and `thread` in a thread, or
    `task` for a task comment."""
    reply_id = str(uuid.uuid4())
    content = {"d": device.pk.hex, "m": message.pk.hex, "i": reply_id}
    given = {"id": reply_id, "pass": signing.dumps(content, salt=_SALT)}
    if v3_activity.is_task_comment(message):
        return {**given, "task": str(message.task_id)}
    root_id = message.thread_root_id
    return {
        **given,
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
        .only("id", "channel_id", "thread_root_id", "seq", "task_id", "metadata")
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


def _comment(user, task_id, lines, reply_id: str):
    """One comment on the task, as the app's comment route writes it. None when an earlier try
    wrote it already."""
    # Not at the top: the fan-out sends notifications, and a notification asks this module.
    from origin.services.task_comment_fanout import (  # noqa: PLC0415
        fan_out_task_comment,
        task_team_id,
    )

    claim = create_correlation.Claim(user.id, uuid.UUID(reply_id), create_correlation.KIND_COMMENT)
    # Before every check: a comment that is there is not judged again as a new one.
    if create_correlation.made_already(claim):
        return None
    if refused := _refused_task(user, task_id):
        raise refused
    body = [_paragraph(line) for line in lines]
    team_id = task_team_id(task_id)
    if refusal := check_text(body, team_id=team_id):
        raise ReplyRefused(refusal.payload, REFUSED_STATUS)
    # Nobody is signed in on this request: the task's history must still name the person.
    with acting_as(user, {"kind": "app"}):
        try:
            with transaction.atomic():
                claim.take()
                comment = TaskComments.objects.create(
                    task_id=task_id,
                    sender=user,
                    comment_id=next_task_comment_id(task_id),
                    comment_body=body,
                )
                claim.done(comment.pk, team_id)
        except create_correlation.Taken:
            return None
        fanout = fan_out_task_comment(comment)
    realtime_push.push_activities(fanout.activities)
    return comment


def _read_after_comment(user, answered, comment) -> None:
    """`_read_until` for a comment: its copy in the project chat is what was read up to."""
    if not is_chat_member(answered.channel_id, user.id):
        return
    mirror = Message.all_rows.filter(
        pk=unified_writer.task_comment_message_uuid(comment.task_id, comment.comment_id)
    ).first()
    if mirror is not None:
        _read_until(user, answered, mirror)


def send(given, text) -> dict:
    """Write the answer. `{badge}`: the number for the app's icon now, or None when not known."""
    if not isinstance(given, str) or not isinstance(text, str) or not text.strip():
        raise ReplyRefused({"error": "invalid"}, 400)
    if len(text) > MOST_CHARACTERS:
        raise ReplyRefused({"error": "too_long"}, 400)
    device, answered, reply_id = _read(given)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").strip().split("\n")
    if v3_activity.is_task_comment(answered):
        comment = _comment(device.user, answered.task_id, lines, reply_id)
        if comment is not None:
            try:
                _read_after_comment(device.user, answered, comment)
            except Exception:  # noqa: BLE001 — as below
                logger.warning("[apns] reply read mark failed", exc_info=True)
        return {"badge": app_badge_total(device.user_id, device.team_id)}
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
