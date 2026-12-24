"""Direct messages that stay with their sender (MIP-3628).

While A blocks B, what B writes in their direct message is kept for B alone. B reads it like any
message of theirs, on every device and in every export and search; A never gets it, also not after
unblocking. It is decided once, when B writes, and stored on the row, so nothing that reads later
has to ask about blocks (or about the feature switch):

* a new message: `Message.withheld`. So is a reply under such a message, whenever it is written.
* a new version of a message A already has: `Message.undelivered["text"]`. A keeps the version
  they have. An edit after unblocking is delivered and replaces it.
* a file added to a message A already has: `MessageAttachment.withheld`.
* the number of replies B sees on a delivered message: `Message.undelivered["replies"]`.

Deleting is always for both. Only chats of two people work this way: a group is a shared place,
where the reader's app folds the message.

`Message.objects` holds the delivered messages, `Message.seen_by(user)` what `user` reads.
"""

from __future__ import annotations

from functools import partial

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from origin.models.chat.unified_models import (
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
    MessageMention,
)
from origin.models.common.content_report_models import UserBlock
from origin.search_engine.acl_dirty import mark_channels_dirty
from origin.search_engine.purge import purge_own_chat_copies
from origin.services import block_effects

TEXT = "text"
REPLIES = "replies"

# Keys of an answer to genos-sockets, see `room_keys`.
ONLY_TO = "_only_to"
REPLY_COUNTS = "_reply_counts"
COPIES = "_copies"
EVERYONE = "all"


def stays_with_sender(channel, sender_id) -> bool:
    """Whether what `sender_id` writes in `channel` now is kept from the other person. One query
    in a direct message, none anywhere else or while the switch is off."""
    if channel.kind != ChannelKind.DM or not sender_id or not block_effects.enabled():
        return False
    others = ChannelMember.objects.filter(channel=channel).exclude(user_id=sender_id)
    return UserBlock.objects.filter(
        blocked_id=sender_id, blocker_id__in=others.values("user_id")
    ).exists()


def new_message_is_withheld(channel, sender_id, parent) -> bool:
    if parent is not None and parent.withheld:
        return True
    return stays_with_sender(channel, sender_id)


# --- Writing ------------------------------------------------------------------


def _change(message_id, change) -> None:
    """Apply `change(data)` to a row's `undelivered`, under its lock, and stamp the row so the
    sender's other devices read it again."""
    with transaction.atomic(savepoint=False):
        row = (
            Message.all_rows.select_for_update(no_key=True)
            .only("pk", "undelivered")
            .filter(pk=message_id)
            .first()
        )
        if row is None:
            return
        data = dict(row.undelivered or {})
        change(data)
        Message.all_rows.filter(pk=message_id).update(
            undelivered=data or None, ts_updated_at=timezone.now()
        )


def _count_replies(message_id, sender_id, by: int) -> None:
    def change(data):
        replies = dict(data.pop(REPLIES, None) or {})
        count = max(0, replies.pop(str(sender_id), 0) + by)
        if count:
            replies[str(sender_id)] = count
        if replies:
            data[REPLIES] = replies

    _change(message_id, change)


def reply_added(message, parent) -> None:
    """Count a new reply on its parent. In the transaction that holds the chat's lock."""
    if message.withheld and not parent.withheld:
        _count_replies(parent.pk, message.sender_id, 1)
        return
    parent.reply_count += 1
    parent.save(update_fields=["reply_count", "ts_updated_at"])


def reply_removed(message) -> None:
    """Take a deleted reply off its parent's count."""
    if message.parent_id is None:
        return
    if message.withheld and Message.objects.filter(pk=message.parent_id).exists():
        _count_replies(message.parent_id, message.sender_id, -1)
        return
    # In SQL, so two deletes cannot lose one; `gt=0` floors it. `.update()` skips `auto_now`, and
    # the `?since=` delta finds the parent's new count by `ts_updated_at`.
    Message.all_rows.filter(pk=message.parent_id, reply_count__gt=0).update(
        reply_count=F("reply_count") - 1, ts_updated_at=timezone.now()
    )


def current_metadata(message) -> dict | None:
    """The metadata of the sender's own version of `message`."""
    text = (message.undelivered or {}).get(TEXT)
    return text["metadata"] if text else message.metadata


def keep_text(message, *, body, body_text, metadata, mentioned_ids) -> None:
    """The sender's new version of a message the other person already has."""
    now = timezone.now()
    text = {
        "body": body,
        "body_text": body_text,
        "metadata": metadata,
        "edited_at": now.isoformat(),
        "mentions": [
            {"id": str(row.pk), "user": str(row.mentioned_user_id), "at": now.isoformat()}
            for row in (MessageMention(mentioned_user_id=uid) for uid in sorted(mentioned_ids))
        ],
    }
    _change(message.pk, lambda data: data.update({TEXT: text}))


def drop_text(message) -> None:
    """The other person now has the sender's version."""
    if (message.undelivered or {}).get(TEXT):
        _change(message.pk, lambda data: data.pop(TEXT, None))


# --- Reading ------------------------------------------------------------------


def show_to(message, reader_id) -> None:
    """Turn a loaded row into what `reader_id` sees (`Message.read_as`). In memory only."""
    reader = str(reader_id)
    if message.__dict__.get("_shown_to") == reader:
        return
    message._shown_to = reader
    message.reply_count += (message.undelivered.get(REPLIES) or {}).get(reader, 0)
    text = message.undelivered.get(TEXT)
    if not text or str(message.sender_id) != reader:
        return
    message.body = text["body"]
    message.body_text = text["body_text"]
    message.metadata = text["metadata"]
    message.edited_at = parse_datetime(text["edited_at"])
    mentions = []
    for row in text["mentions"]:
        mention = MessageMention(id=row["id"], message_id=message.pk, mentioned_user_id=row["user"])
        mention.ts_created_at = parse_datetime(row["at"])
        mentions.append(mention)
    message.__dict__.setdefault("_prefetched_objects_cache", {})["mentions"] = mentions


def room_keys(request, message, *, words=False) -> dict:
    """Private keys for genos-sockets, which tells the chat's room what a call changed. Only on a
    call it signed: a client never sees them. Empty for a message everyone in the chat reads the
    same, so for any chat but these.

    `_only_to`: the ids of the people whose own devices alone are told. `words`: the event carries
    the message's text, so a new version kept by its sender counts too.
    `_reply_counts`: the number of replies per person, and under `all` for everyone else.
    """
    from origin.services.realtime_push import signed_by_sockets  # noqa: PLC0415

    data = message.undelivered or {}
    replies = data.get(REPLIES) or {}
    if not message.withheld and not replies and not (words and data.get(TEXT)):
        return {}
    if not signed_by_sockets(request):
        return {}
    keys = {}
    if message.withheld or (words and data.get(TEXT)):
        keys[ONLY_TO] = [str(message.sender_id)]
    if replies:
        keys[REPLY_COUNTS] = _reply_counts(message, replies)
    return keys


def _reply_counts(message, replies) -> dict:
    total = message.reply_count - replies.get(message.__dict__.get("_shown_to"), 0)
    return {EVERYONE: total, **{user: total + n for user, n in replies.items()}}


def room_copies(message, sent: dict) -> dict:
    """`{"all": {...}, "<user id>": {...}}`: the fields of `sent` (the sender's serialized message)
    that people of the chat do not read alike, as everyone reads them and as a person does. Empty
    for a message they all read the same. No query: the files are prefetched."""
    copies: dict[str, dict] = {}
    if replies := (message.undelivered or {}).get(REPLIES):
        for user, count in _reply_counts(message, replies).items():
            copies.setdefault(user, {})["replyCount"] = count
    own = {str(a.pk) for a in message.attachments.all() if a.withheld}
    if own:
        files = sent["attachments"]
        copies.setdefault(EVERYONE, {})["attachments"] = [
            f for f in files if str(f["id"]) not in own
        ]
        copies.setdefault(str(message.sender_id), {})["attachments"] = files
    return copies


def answer_keys(request, message, sent: dict) -> dict:
    """`room_keys` of a send or an edit, whose answer genos-sockets sends on to the chat's room.
    `_copies`: see `room_copies`."""
    from origin.services.realtime_push import signed_by_sockets  # noqa: PLC0415

    keys = room_keys(request, message, words=True)
    if ONLY_TO in keys:
        return keys
    copies = room_copies(message, sent)
    if copies and signed_by_sockets(request):
        keys[COPIES] = copies
    return keys


def differs_by_reader_q() -> Q:
    """The rows whose words are not the same for both people of the chat."""
    return Q(withheld=True) | Q(undelivered__isnull=False, undelivered__has_key=TEXT)


# --- Erasing ------------------------------------------------------------------


def erase_for_account(user_id) -> list[str]:
    """What a deleted account kept to itself: nobody else ever saw it, so it goes. In the caller's
    transaction; returns the names of the stored files, to remove after the commit. The search
    index drops the account's own copies then, and its next pass writes these chats again."""
    own = Message.all_rows.filter(sender_id=user_id).filter(
        Q(withheld=True) | Q(undelivered__isnull=False)
    )
    withheld = list(own.filter(withheld=True).values_list("pk", "parent_id"))
    chats = {str(pk) for pk in own.order_by().values_list("channel_id", flat=True).distinct()}
    files = MessageAttachment.all_rows.filter(
        Q(message_id__in=[pk for pk, _parent in withheld]) | Q(withheld=True, uploader_id=user_id)
    )
    names = [name for name in files.values_list("file", flat=True) if name]
    files.delete()
    for message in own.filter(withheld=False).only("pk", "undelivered"):
        drop_text(message)
    for parent_id in {parent for _pk, parent in withheld if parent}:
        _count_replies(parent_id, user_id, -len(withheld))
    Message.all_rows.filter(pk__in=[pk for pk, _parent in withheld]).delete()
    if chats:
        mark_channels_dirty(chats)
        transaction.on_commit(partial(purge_own_chat_copies, str(user_id), chats), robust=True)
    return names
