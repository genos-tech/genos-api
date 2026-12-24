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

None of the three moves the `ts_updated_at` of a message A has, so none of A's answers says that B
did something. The time is kept in `undelivered["changed"]` (per person) and `["changed_at"]` (the
latest of them): B reads it as the message's change time, B's `?since=` sync finds the row by it
(`own_change_q`) and the search index too (`kept_since_q`).

Deleting is always for both. Only chats of two people work this way: a group is a shared place,
where the reader's app folds the message.

`Message.objects` holds the delivered messages, `Message.seen_by(user)` what `user` reads.
"""

from __future__ import annotations

from datetime import datetime
from datetime import timezone as dt_timezone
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
# When a person last changed what only they read, in microseconds since 1970 (numbers, so that
# the database compares them as times).
CHANGED = "changed"
CHANGED_AT = "changed_at"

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


# --- When ---------------------------------------------------------------------


def _micros(at: datetime) -> int:
    return int(at.timestamp()) * 1_000_000 + at.microsecond


def _moment(micros: int) -> datetime:
    seconds, microsecond = divmod(micros, 1_000_000)
    return datetime.fromtimestamp(seconds, dt_timezone.utc).replace(microsecond=microsecond)


def own_change_q(reader_id, since: datetime, prefix: str = "") -> Q:
    """Rows where `reader_id` changed, after `since`, something only they read. Or it with the
    `ts_updated_at` filter of a read for one person. `prefix`: the path to the message."""
    newer = {f"{prefix}undelivered__{CHANGED}__{reader_id}__gt": _micros(since)}
    # `isnull=False` lets the database use the small index of these rows.
    return Q(**{f"{prefix}undelivered__isnull": False}, **newer)


def time_for_everyone(message):
    """The `ts_updated_at` everyone in the chat is shown, also on a row `show_to` has read for
    one person. What is shared between them is keyed by this one."""
    return message.__dict__.get("_time_for_everyone") or message.ts_updated_at


def kept_since_q(since: datetime) -> Q:
    """Rows where anybody changed, at or after `since`, something only they read."""
    return Q(undelivered__isnull=False, **{f"undelivered__{CHANGED_AT}__gte": _micros(since)})


# --- Writing ------------------------------------------------------------------


def forget_unread_times(data: dict) -> None:
    """Take the change times out of `data` where nothing is kept any more and nobody has to read
    the row again: a `ts_updated_at` everyone reads moves with it, or the person is gone."""
    if not (data.get(TEXT) or data.get(REPLIES)):
        data.pop(CHANGED, None)
        data.pop(CHANGED_AT, None)


def without_text(data: dict) -> dict | None:
    """`data` once everyone reads the same words again."""
    left = {key: value for key, value in data.items() if key != TEXT}
    forget_unread_times(left)
    return left or None


def _change(message_id, person_id, change) -> None:
    """Apply `change(data)` to a row's `undelivered`, under its lock, and note when `person_id`
    did, so that their other devices read the row again. `ts_updated_at` stays: the other person
    is shown it. No `person_id`: nothing to note."""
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
        if person_id is None:
            forget_unread_times(data)
        else:
            now = _micros(timezone.now())
            data[CHANGED] = {**(data.get(CHANGED) or {}), str(person_id): now}
            data[CHANGED_AT] = now
        Message.all_rows.filter(pk=message_id).update(undelivered=data or None)


def _count_replies(message_id, sender_id, by: int, *, gone: bool = False) -> None:
    """Add `by` to the replies only `sender_id` counts. `gone`: their account is being erased."""

    def change(data):
        replies = dict(data.pop(REPLIES, None) or {})
        count = max(0, replies.pop(str(sender_id), 0) + by)
        if count:
            replies[str(sender_id)] = count
        if replies:
            data[REPLIES] = replies

    _change(message_id, None if gone else sender_id, change)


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
    _change(message.pk, message.sender_id, lambda data: data.update({TEXT: text}))


def drop_text(message) -> None:
    """The other person now has the sender's version: the caller's save moves `ts_updated_at`."""
    if (message.undelivered or {}).get(TEXT):
        _change(message.pk, None, lambda data: data.pop(TEXT, None))


def file_kept(message) -> None:
    """A file only its uploader reads was added to a message the other person has."""
    _change(message.pk, message.sender_id, lambda data: None)


# --- Reading ------------------------------------------------------------------


def show_to(message, reader_id) -> None:
    """Turn a loaded row into what `reader_id` sees (`Message.read_as`). In memory only."""
    reader = str(reader_id)
    if message.__dict__.get("_shown_to") == reader:
        return
    message._shown_to = reader
    message.reply_count += (message.undelivered.get(REPLIES) or {}).get(reader, 0)
    changed = (message.undelivered.get(CHANGED) or {}).get(reader)
    # Only where the column was loaded: reading a deferred one would be a query per row.
    if changed and message.__dict__.get("ts_updated_at"):
        message._time_for_everyone = message.ts_updated_at
        message.ts_updated_at = max(message.ts_updated_at, _moment(changed))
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
        _count_replies(parent_id, user_id, -len(withheld), gone=True)
    Message.all_rows.filter(pk__in=[pk for pk, _parent in withheld]).delete()
    _forget_change_times(user_id)
    if chats:
        mark_channels_dirty(chats)
        transaction.on_commit(partial(purge_own_chat_copies, str(user_id), chats), robust=True)
    return names


def _forget_change_times(user_id) -> None:
    """Take an erased account's own change times off the rows that stay."""

    def change(data):
        changed = {u: at for u, at in (data.get(CHANGED) or {}).items() if u != str(user_id)}
        data[CHANGED] = changed
        if not changed:
            del data[CHANGED]
            data.pop(CHANGED_AT, None)

    stamped = {f"undelivered__{CHANGED}__has_key": str(user_id)}
    rows = Message.all_rows.filter(undelivered__isnull=False, **stamped)
    for pk in rows.values_list("pk", flat=True):
        _change(pk, None, change)
