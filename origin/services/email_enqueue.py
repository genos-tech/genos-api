"""Writes email-outbox rows at the same choke points that fan out Web Push.

The enqueue side of the email notification channel. Rows land in
`EmailNotificationEvent` (the outbox) and are drained by the
`email_notify_tick` cron, which does the away-gating, batching, and the
actual send. Everything here is best-effort post-commit — a failure to
enqueue must never fail the message/task/inbox write that triggered it,
mirroring the push posture.

Enqueue is gated on:
  - `settings.EMAIL_NOTIFICATIONS_ENABLED` (the series' dark-ship flag),
  - `should_email(recipient, category)` — so default-off categories
    (`chats`, `reactions`) never write dead rows,
  - mute, via the predicates shared with push (`webpush_gating`):
    `is_activity_muted` on the activity path, `is_chat_muted` on the
    plain-message path, which has a channel but no Activity row.

`should_email` runs AGAIN at send time in the cron: this check is the
volume valve (don't fill the outbox with rows nobody wants), that one is
the correctness gate (prefs may change between enqueue and send).

This module is imported LAZILY from `webpush_dispatch`'s `schedule_*`
wrappers (which this module imports at top level for the shared spec
builders) — keep it that way or the two go circular.
"""

import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction

from origin.models.chat.unified_models import ActivityType, ChannelKind, Message
from origin.models.common.notification_models import EmailNotificationEvent
from origin.services.activity_minimal_card import (
    NoticeLink,
    minimal_card_ids_failing_closed,
    notice_links_failing_open,
)
from origin.services.email_gating import should_email
from origin.services.webpush_dispatch import (
    _chat_url,
    _in_language_of,
    _inbox_title,
    _push_spec,
    _task_url,
    _thread_url,
    _words_of,
    actor_name_of,
    genos_inbox_lines,
)
from origin.services.webpush_gating import is_activity_muted, is_chat_muted

logger = logging.getLogger(__name__)

# The namespace of `_message_row_id`. Changing it orphans the rows already waiting.
_MESSAGE_ROWS = uuid.UUID("7c1c6a52-3f0e-4b8d-9d2a-51c0e6a4b7f3")

# A plain message's rows are written right after its send, well within this.
_ROWS_WRITTEN_WITHIN = timedelta(hours=1)


def _message_row_id(message_id, user_id) -> uuid.UUID:
    """The id of the plain-message row `user_id` is queued for `message_id`. Such a row has no
    link to its message, so its id is made of the two: a delete finds exactly the message's rows,
    whatever the text, the names and the times say."""
    return uuid.uuid5(_MESSAGE_ROWS, f"{message_id}:{user_id}".lower())


def _enabled() -> bool:
    return bool(getattr(settings, "EMAIL_NOTIFICATIONS_ENABLED", False))


# The email panel has four mention switches (genos-frontend `emailCategories.ts`): the category a
# mention's mail is filed and gated under, by the kind's push switch.
_EMAIL_CATEGORY_OF_SWITCH = {
    "mention_chat": "mention_chat",
    "mention_thread": "mention_thread",
    "mention_task_body": "mention_task",
    "mention_task_comment": "mention_task",
    "mention_note_my": "mention_note",
    "mention_note_task": "mention_note",
    "mention_note_chat": "mention_note",
}


def _email_spec(act, *, minimal: bool = False, task_link: NoticeLink | None = None) -> dict | None:
    """Map an Activity to its email (category, title, body, url).

    `minimal`: the recipient cannot open the task or note this @mention is in, `task_link`: where
    a task comment opens for someone who can open the task (`activity_minimal_card.notice_links`).
    Reuses `_push_spec` wholesale, plus the one branch push deliberately
    lacks: `ActivityType.TASK_ASSIGN`. Nothing PRODUCES task_assign rows
    yet (`create_self_assign_activity` deliberately emits MENTION so the
    legacy FE feed renders it) — this is forward wiring so the first real
    producer emails correctly without touching push behavior. Do NOT
    "unify" this into `_push_spec`: that would silently turn on a new
    push category.
    """
    if act.activity_type == ActivityType.AI_APP:
        # The member's own AI app's doings are in-app and push only (MIP-1432).
        return None
    if act.activity_type == ActivityType.TASK_ASSIGN:
        actor_name = getattr(act.actor, "username", None) or "Someone"
        return {
            "category": "task_assign",
            "title": f"{actor_name} assigned you a task",
            "body": (act.meta or {}).get("displayId", ""),
            "url": _task_url(act.meta),
        }
    spec = _push_spec(act, minimal=minimal, task_link=task_link)
    if spec is not None and "switch" in spec:
        spec = {**spec, "category": _EMAIL_CATEGORY_OF_SWITCH[spec["switch"]]}
    return spec


def enqueue_email_for_activities(activities) -> None:
    """Outbox rows for freshly-committed Activity rows. Never raises."""
    if not _enabled() or not activities:
        return
    minimal = minimal_card_ids_failing_closed(activities)
    links = notice_links_failing_open(activities, skip=minimal)
    rows = []
    for act in activities:
        try:
            spec = _email_spec(act, minimal=act.id in minimal, task_link=links.get(act.id))
            if spec is None:
                continue
            recipient_id = str(act.recipient_id)
            if not should_email(recipient_id, spec["category"]):
                continue
            # Same mute gate as push, through the same predicate. Muting a
            # chat / thread / task / note has to silence BOTH away channels
            # or it merely moves the noise from an OS card into an inbox —
            # and email is the worse place for it, because the outbox row
            # outlives the moment and still sends later.
            if is_activity_muted(act, spec["category"]):
                continue
            rows.append(
                EmailNotificationEvent(
                    user_id=recipient_id,
                    category=spec["category"],
                    title=spec["title"],
                    body=_in_language_of(recipient_id, spec["body"]) or "",
                    url=spec["url"] or "",
                    actor_name=actor_name_of(act) if act.actor else "",
                    activity_id=act.id,
                )
            )
        except Exception as exc:  # noqa: BLE001 — never break the caller
            logger.warning(
                "[email] enqueue error for activity %s: %s", getattr(act, "id", "?"), exc
            )
    if not rows:
        return
    try:
        EmailNotificationEvent.objects.bulk_create(rows)
    except Exception as exc:  # noqa: BLE001 — never break the caller
        logger.warning("[email] outbox bulk_create failed: %s", exc)


def _inbox_item_link(item, recipient_id) -> str:
    """The item itself, in its own team (MIP-4172): the app changes to the team the address
    names. `openable_team_id`: a person who has left it is not sent there."""
    from origin.services.direct_chat_membership import openable_team_id  # noqa: PLC0415
    from origin.services.webpush_dispatch import inbox_item_path  # noqa: PLC0415 - cycle

    team_id = openable_team_id(recipient_id, item.team_id) if item.team_id else None
    return inbox_item_path(item) + (f"?team={team_id}" if team_id else "")


def enqueue_email_for_inbox_item(item, *, title: str | None = None) -> None:
    """Outbox row for the inbox item's receiver. Never raises. `title`
    overrides the item_type-derived default (same contract as the push
    dispatcher)."""
    if not _enabled() or item is None or not item.receiver_id:
        return
    try:
        recipient_id = str(item.receiver_id)
        if not should_email(recipient_id, "inbox"):
            return
        sender_name = getattr(item.sender, "username", None) or "Someone"
        own = genos_inbox_lines(item)
        EmailNotificationEvent.objects.create(
            user_id=recipient_id,
            category="inbox",
            title=title or _inbox_title(item, sender_name),
            body=own[1] if own else "",
            url=_inbox_item_link(item, recipient_id),
            actor_name="Genos" if own else (sender_name if item.sender_id else ""),
            inbox_item=item,
        )
    except Exception as exc:  # noqa: BLE001 — never break the caller
        logger.warning(
            "[email] inbox enqueue error for item %s: %s", getattr(item, "item_id", "?"), exc
        )


def enqueue_email_to_user(*, recipient_id, category, title, url) -> None:
    """Outbox row for a one-off notice with no Activity/InboxItems source
    (the `schedule_push_to_user` path). Both source FKs stay NULL, so the
    cron sends it without a read-state check. Its `category` is one the send check knows as
    written without an activity row (`email_send_access`). Never raises."""
    if not _enabled() or not recipient_id:
        return
    try:
        rid = str(recipient_id)
        if not should_email(rid, category):
            return
        EmailNotificationEvent.objects.create(
            user_id=rid,
            category=category,
            title=title,
            body="",
            url=url or "",
        )
    except Exception as exc:  # noqa: BLE001 — never break the caller
        logger.warning("[email] user enqueue error for %s: %s", recipient_id, exc)


def enqueue_email_for_message(message, recipient_ids) -> None:
    """Outbox rows for a plain (non-mention) message. Gated by the `chats`
    category, which defaults OFF for email — so for most users this is a
    cheap no-op; only explicit `email:chats` opt-ins get rows. Honors the
    per-chat mute exactly like the push path. Never raises."""
    if not _enabled() or message is None or not recipient_ids:
        return
    try:
        channel = message.channel
        if channel is None:
            return
        sender_name = getattr(message.sender, "username", None) or "Someone"
        if channel.kind == ChannelKind.DM:
            title = sender_name
        else:
            title = f"{sender_name} in {getattr(channel, 'title', '') or 'a chat'}"
        body = _words_of(message)
        url = _thread_url(_chat_url(channel), message)
        rows = []
        for rid in recipient_ids:
            rid = str(rid)
            if is_chat_muted(rid, channel.id):
                continue
            if not should_email(rid, "chats"):
                continue
            rows.append(
                EmailNotificationEvent(
                    id=_message_row_id(message.pk, rid),
                    user_id=rid,
                    category="chats",
                    title=title,
                    body=_in_language_of(rid, body),
                    url=url,
                    actor_name=sender_name,
                )
            )
        if not rows:
            return
        with transaction.atomic():
            # Under the message's row lock, which a delete takes too: the delete either finds
            # these rows or is seen here.
            deleted = (
                Message.objects.select_for_update(no_key=True)
                .filter(pk=message.pk)
                .values_list("deleted_at", flat=True)
            )
            if not any(deleted):
                # A message queued a second time keeps the row it has.
                EmailNotificationEvent.objects.bulk_create(rows, ignore_conflicts=True)
    except Exception as exc:  # noqa: BLE001 — never break the caller
        logger.warning("[email] message enqueue error for %s: %s", getattr(message, "id", "?"), exc)


def erase_queued_message_emails(message) -> int:
    """Take a deleted message's plain-message rows (`_message_row_id`) out of the outbox, edited
    or not, and whichever chat it is in by now. Rows already sent stay."""
    waiting = EmailNotificationEvent.objects.filter(
        status__in=(
            EmailNotificationEvent.STATUS_PENDING,
            EmailNotificationEvent.STATUS_SENDING,
        ),
        category="chats",
        ts_created_at__range=(message.ts_sent_at, message.ts_sent_at + _ROWS_WRITTEN_WITHIN),
    ).values_list("id", "user_id")
    own = [row for row, user_id in waiting if row == _message_row_id(message.pk, user_id)]
    if not own:
        return 0
    return EmailNotificationEvent.objects.filter(id__in=own).delete()[0]


def erase_queued_message_emails_from(reader_id, sender_id) -> int:
    """Take the waiting plain-message rows of `sender_id`'s messages out of `reader_id`'s outbox
    (they have just blocked the sender). Every other row names what it is about, and is checked
    when it is sent (`email_send_access`)."""
    waiting = dict(
        EmailNotificationEvent.objects.filter(
            user_id=reader_id,
            status__in=(
                EmailNotificationEvent.STATUS_PENDING,
                EmailNotificationEvent.STATUS_SENDING,
            ),
            category="chats",
        ).values_list("id", "ts_created_at")
    )
    if not waiting:
        return 0
    sent = Message.objects.filter(
        sender_id=sender_id,
        ts_sent_at__range=(
            min(waiting.values()) - _ROWS_WRITTEN_WITHIN,
            max(waiting.values()),
        ),
    ).values_list("id", flat=True)
    theirs = {_message_row_id(message_id, reader_id) for message_id in sent} & set(waiting)
    if not theirs:
        return 0
    return EmailNotificationEvent.objects.filter(id__in=theirs).delete()[0]
