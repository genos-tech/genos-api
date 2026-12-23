"""The rules of huddles: joining, who is in, when one ends, and the limits (MIP-3530).

`join` gives a person a token for their chat's huddle. It does not say that they are in: that is
known only from LiveKit's webhooks, which `apply_event` turns into rows, and each change of who is in
goes to the chat's members through genos-sockets (`realtime_push.push_huddle`).

**Events are repeated, late and out of order.** Nothing is counted by "an event arrived". A person's
row remembers the newest connection it heard of (LiveKit's id and start time); an event about that
one again, or about an older one, changes nothing, and so does any event about a huddle that ended.

**Locks.** Every write takes the huddle's row first, so events and joins of one huddle queue up and
two huddles never wait for each other. LiveKit is never called while a lock is held.

Not here (MIP-3531): taking a person out of a call, closing a room from our side (also one that a
token still valid opened again after the huddle ended), and repairing rows whose webhook never came.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Prefetch, Sum
from django.db.models.functions import Greatest, Now
from django.utils import timezone

from origin.models.chat.huddle_models import ROOM_PREFIX, Huddle, HuddleParticipant
from origin.models.chat.unified_models import Channel, ChannelDirectPair
from origin.services import livekit
from origin.services.channel_scope import chat_member_q
from origin.services.livekit import MAX_PARTICIPANTS
from origin.services.realtime_push import push_huddle

STARTED, UPDATED, ENDED = "huddle.started", "huddle.updated", "huddle.ended"


class HuddleRefused(Exception):
    """A join that is not possible, with what to answer."""

    def __init__(self, code: str, message: str, status: int, **extra):
        super().__init__(message)
        self.status = status
        self.body = {"error": message, "code": code, **extra}


@dataclass
class Joined:
    huddle: Huddle
    participant: HuddleParticipant
    token: str
    people: list[dict] = field(default_factory=list)


def enabled() -> bool:
    return bool(settings.HUDDLES_ENABLED)


# --- Reading ---------------------------------------------------------------------------------


def _people(huddle) -> list[dict]:
    """Who is in the call now, in the shape the app and genos-sockets both get."""
    rows = huddle.participants.filter(present=True).order_by("joined_at", "pk")
    return [_person(row) for row in rows]


def _person(row) -> dict:
    return {"id": str(row.pk), "userId": str(row.user_id)}


def describe(huddle, people) -> dict:
    """One huddle as the API returns it. Reads `huddle.channel.kind`: select it."""
    return {
        "huddleId": str(huddle.pk),
        "channelId": str(huddle.channel_id),
        "channelKind": huddle.channel.kind,
        "teamId": str(huddle.team_id),
        "startedAt": huddle.started_at,
        "maxParticipants": MAX_PARTICIPANTS,
        "participants": people,
    }


def live_huddles(user_id) -> list[dict]:
    """The huddles with someone in them, in the chats `user_id` is a member of. Two queries, however
    many chats, huddles or people."""
    chats = Channel.objects.filter(
        chat_member_q(user_id),
        is_deleted=False,
        archived_at__isnull=True,
        project__archived_at__isnull=True,
    )
    present = HuddleParticipant.objects.filter(present=True).order_by("joined_at", "pk")
    rows = (
        Huddle.objects.filter(
            ended_at__isnull=True, started_at__isnull=False, channel_id__in=chats.values("id")
        )
        .select_related("channel")
        .prefetch_related(Prefetch("participants", queryset=present, to_attr="now_in"))
        .order_by("started_at", "pk")
    )
    return [describe(h, [_person(p) for p in h.now_in]) for h in rows if h.now_in]


# --- Limits ----------------------------------------------------------------------------------


def month_start() -> datetime:
    return timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def team_seconds_this_month(team_id) -> int:
    """The time people spent in the team's huddles that were made this month (UTC), added up per
    person, with the calls that are running now."""
    since = month_start()
    finished = Huddle.objects.filter(team_id=team_id, created_at__gte=since).aggregate(
        total=Sum("participant_seconds")
    )["total"]
    running = HuddleParticipant.objects.filter(
        present=True, huddle__team_id=team_id, huddle__ended_at__isnull=True
    ).aggregate(total=Sum(Now() - Greatest(F("connected_at"), since)))["total"]
    return int(finished or 0) + max(0, int(running.total_seconds()) if running else 0)


def _check_minutes(team_id) -> None:
    limit = settings.HUDDLES_TEAM_MONTHLY_MINUTES
    if team_seconds_this_month(team_id) >= limit * 60:
        raise HuddleRefused(
            "huddle_minutes_used",
            "This team has used its huddle minutes for this month.",
            403,
            monthlyMinutes=limit,
        )


# --- Joining ---------------------------------------------------------------------------------


def is_self_chat(channel) -> bool:
    return ChannelDirectPair.objects.filter(channel=channel, user_lo=F("user_hi")).exists()


def _open_huddle(channel) -> Huddle | None:
    return Huddle.objects.filter(channel=channel, ended_at__isnull=True).first()


def _open_or_new(channel) -> Huddle | None:
    """The chat's huddle, made when there is none. Of two people who start at once, the database lets
    one row in and the other person reads it. None when that one ended in between."""
    if found := _open_huddle(channel):
        return found
    try:
        with transaction.atomic():
            return Huddle.objects.create(channel=channel, team_id=channel.team_id)
    except IntegrityError:
        return _open_huddle(channel)


def join(channel, user) -> Joined:
    """A token for the chat's huddle. The caller has checked that `user` may use the chat. Raises
    `HuddleRefused`."""
    _check_minutes(channel.team_id)
    for _ in range(3):  # a huddle can end between reading it and joining it
        huddle = _open_or_new(channel)
        if huddle is None:
            continue
        others = huddle.participants.filter(present=True).exclude(user=user)
        if others.count() >= MAX_PARTICIPANTS:
            raise HuddleRefused(
                "huddle_full", "This huddle is full.", 409, maxParticipants=MAX_PARTICIPANTS
            )
        try:
            room_sid = livekit.create_room(huddle.room_name)
        except livekit.LiveKitUnavailable:
            raise HuddleRefused(
                "huddles_unavailable", "Huddles are unavailable right now. Try again shortly.", 503
            ) from None
        with transaction.atomic():
            huddle = (
                Huddle.objects.select_for_update()
                .filter(pk=huddle.pk, ended_at__isnull=True)
                .first()
            )
            if huddle is None:
                continue
            if huddle.room_sid != room_sid:
                huddle.room_sid = room_sid
                huddle.save(update_fields=["room_sid"])
            participant, _created = HuddleParticipant.objects.get_or_create(
                huddle=huddle, user=user
            )
        huddle.channel = channel
        return Joined(
            huddle=huddle,
            participant=participant,
            token=livekit.join_token(huddle.room_name, str(participant.pk)),
            people=_people(huddle),
        )
    raise HuddleRefused("huddle_ended", "This huddle just ended. Try again.", 409)


# --- What LiveKit tells us -------------------------------------------------------------------


def _uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _sid(value) -> str:
    """LiveKit's id of a room or a connection, or empty when it is not one we could store."""
    ok = isinstance(value, str) and len(value) <= 64 and value.isascii() and value.isprintable()
    return value if ok else ""


def _moment(value, per_second=1) -> datetime | None:
    """A time from an event: a whole number of seconds (or milliseconds), sent as text."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    try:
        number = int(value)
        return (
            datetime.fromtimestamp(number / per_second, tz=dt_timezone.utc) if number > 0 else None
        )
    except (ValueError, OverflowError, OSError):
        return None


def _seconds(start, end) -> int:
    return max(0, int((end - start).total_seconds())) if start and end else 0


def apply_event(event: dict) -> bool:
    """Write what one verified webhook event says. False when it changes nothing: a kind we do not
    use, a room or a person we do not know, a huddle that ended, a repeat, or old news."""
    kind, room = event.get("event"), event.get("room")
    if kind not in ("participant_joined", "participant_left", "room_finished"):
        return False
    if not isinstance(room, dict) or not isinstance(room.get("name"), str):
        return False
    if not room["name"].startswith(ROOM_PREFIX):
        return False
    huddle_id = _uuid(room["name"][len(ROOM_PREFIX) :])
    if huddle_id is None:
        return False
    at = _moment(event.get("createdAt")) or timezone.now()
    if kind == "room_finished":
        return end_huddle(huddle_id, at=at, room_sid=_sid(room.get("sid")))
    person = event.get("participant")
    if not isinstance(person, dict):
        return False
    return _apply_connection(
        huddle_id,
        participant_id=_uuid(person.get("identity")),
        room_sid=_sid(room.get("sid")),
        sid=_sid(person.get("sid")),
        since=_moment(person.get("joinedAtMs"), 1000) or _moment(person.get("joinedAt")) or at,
        until=at if kind == "participant_left" else None,
    )


def _locked(huddle_id) -> Huddle | None:
    return Huddle.objects.select_for_update().filter(pk=huddle_id, ended_at__isnull=True).first()


@transaction.atomic
def _apply_connection(huddle_id, *, participant_id, room_sid, sid, since, until) -> bool:
    """One connection of one person: open since `since`, and closed at `until` when that is set."""
    if participant_id is None or not sid:
        return False
    huddle = _locked(huddle_id)
    row = huddle and huddle.participants.filter(pk=participant_id).first()
    if not row:
        return False

    if sid == row.connection_sid:
        if until is None or not row.present:
            return False  # told before
    elif row.connected_at and since < row.connected_at:
        return False  # about an older connection than the one we know
    else:
        # A new connection. It took the call over from the one before, if that was still open.
        if row.present:
            huddle.participant_seconds += _seconds(row.connected_at, since)
        row.connection_sid, row.connected_at = sid, since
        row.joined_at = row.joined_at or since

    was_in = row.present
    if until is not None:
        # The end is told in whole seconds, the start in milliseconds.
        until = max(until, row.connected_at)
        huddle.participant_seconds += _seconds(row.connected_at, until)
    elif room_sid:
        huddle.room_sid = room_sid  # the room this person is in is the one that is open
    row.present, row.left_at = until is None, until
    # Named fields: a row that account deletion removed meanwhile must not come back.
    row.save(update_fields=["present", "joined_at", "left_at", "connection_sid", "connected_at"])

    first = row.present and huddle.started_at is None
    if first:
        huddle.started_at = since
    huddle.save(update_fields=["room_sid", "started_at", "participant_seconds"])
    if row.present != was_in:
        push_huddle(STARTED if first else UPDATED, huddle, _people(huddle))
    return True


@transaction.atomic
def end_huddle(huddle_id, *, at, room_sid=None) -> bool:
    """Close the huddle and everybody still marked as in. With `room_sid`, only if that is the room
    that is open: LiveKit tells the end of an earlier room late."""
    huddle = _locked(huddle_id)
    if huddle is None:
        return False
    if room_sid is not None and huddle.room_sid and room_sid != huddle.room_sid:
        return False
    still_in = list(huddle.participants.filter(present=True))
    huddle.participant_seconds += sum(_seconds(row.connected_at, at) for row in still_in)
    huddle.participants.filter(present=True).update(present=False, left_at=at)
    # Asked for a token and never came: nothing to remember.
    huddle.participants.filter(joined_at__isnull=True).delete()
    huddle.ended_at = at
    huddle.save(update_fields=["ended_at", "participant_seconds"])
    if huddle.started_at:
        push_huddle(ENDED, huddle, [])
    return True
