"""Compare the open huddles with what LiveKit says is running, and put right what differs (MIP-3531).

LiveKit does not promise to deliver its webhooks, a removal can fail, and access can end where no
code of ours runs. So every pass asks LiveKit itself:

* a huddle whose room is gone ends, and its live marker goes;
* a room without an open huddle is closed (it ended, or its chat was deleted for good);
* a huddle in a chat that is gone or archived ends;
* people who came or left without us hearing are marked so, and whoever may not be in is put out;
* one person alone for `ALONE_AFTER` ends the huddle.

Runs in every pass of `message_reminder_tick`, the `reminder-tick` service, about once a minute. That
service needs HUDDLES_ENABLED and the three LIVEKIT_* settings of the web service.

What is read here is read BEFORE LiveKit is asked, and every change is decided again under the
huddle's lock, so someone who joins in between is not taken for someone who left.
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from datetime import timedelta

from django.utils import timezone

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.services import huddles, livekit

logger = logging.getLogger(__name__)

ALONE_AFTER = timedelta(minutes=10)
# A huddle is written before its room is made.
ROOM_EXISTS_AFTER = timedelta(minutes=1)
# One pass, all LiveKit calls together. What is left waits for the next one.
BUDGET_SECONDS = 20


@dataclass
class Repaired:
    ended: int = 0  # huddles closed here
    rooms_closed: int = 0  # rooms that had no open huddle
    corrected: int = 0  # connections that LiveKit and Genos did not agree on


def repair() -> Repaired | None:
    """One pass. None while huddles are off. Never raises for LiveKit being away."""
    now = timezone.now()
    if not huddles.enabled():
        _warn_if_forgotten(now)
        return None
    done = Repaired()
    try:
        _repair(now, done)
    except livekit.LiveKitUnavailable:
        logger.warning("huddles: LiveKit did not answer; the check goes on in the next pass")
    return done


def _warn_if_forgotten(now) -> None:
    """Off here but on in the web service would leave huddles live for ever, without a word."""
    if Huddle.objects.filter(
        ended_at__isnull=True,
        created_at__range=(now - timedelta(days=1), now - timedelta(minutes=15)),
    ).exists():
        logger.warning(
            "huddles: there are open ones but HUDDLES_ENABLED is off here; set it and LIVEKIT_* "
            "on this service as on the web service"
        )


def _repair(now, done: Repaired) -> None:
    until = time.monotonic() + BUDGET_SECONDS
    known = {h.pk: h for h in Huddle.objects.filter(ended_at__isnull=True)}
    people = _people_of(known)

    rooms = {}
    for room in livekit.list_rooms():
        if huddle_id := huddles.huddle_of_room(room.get("name")):
            rooms[huddle_id] = room.get("sid")

    for huddle in known.values():
        if huddle.pk not in rooms and huddle.created_at < now - ROOM_EXISTS_AFTER:
            done.ended += huddles.end_huddle(huddle.pk, at=now, room_sid=huddle.room_sid)

    # Asked after the list: a huddle's row is there before its room.
    may_run = set(
        Huddle.objects.filter(
            pk__in=rooms, ended_at__isnull=True, channel__in=huddles.chats_with_calls()
        ).values_list("pk", flat=True)
    )
    for huddle_id in set(rooms) - may_run:
        done.ended += huddles.end_huddle(huddle_id, at=now)
        livekit.delete_room(f"{huddles.ROOM_PREFIX}{huddle_id}")
        done.rooms_closed += 1

    running = [h for h in known.values() if h.pk in may_run]
    random.shuffle(running)  # so that a pass that runs out of time does not always skip the same
    for at, huddle in enumerate(running):
        if time.monotonic() >= until:
            logger.warning("huddles: %s left for the next pass", len(running) - at)
            return
        _check(huddle, rooms[huddle.pk], people.get(huddle.pk, {}), now, done)


def _people_of(known) -> dict:
    """`{huddle id: {identity: row}}`."""
    out: dict = {}
    for row in huddles.with_allowed(HuddleParticipant.objects.filter(huddle__in=known)):
        out.setdefault(row.huddle_id, {})[str(row.pk)] = row
    return out


def _check(huddle, room_sid, rows, now, done: Repaired) -> None:
    connected = set()
    for person in livekit.list_participants(huddle.room_name):
        sid = person.get("sid")
        connected.add(sid)
        row = rows.get(person.get("identity"))
        if row and row.allowed:
            if row.present and row.connection_sid == sid:
                continue
            if person.get("state") != "ACTIVE":
                continue  # still on their way in; the next pass sees them
        done.corrected += huddles.apply_connection(
            huddle.pk,
            identity=person.get("identity"),
            room_sid=huddles.sid_or_empty(room_sid),
            sid=huddles.sid_or_empty(sid),
            since=huddles.came_at(person.get("joined_at_ms"), person.get("joined_at")) or now,
            until=None,
        )
    for identity, row in rows.items():
        if row.present and row.connection_sid not in connected:
            done.corrected += huddles.apply_connection(
                huddle.pk,
                identity=identity,
                room_sid="",
                sid=row.connection_sid,
                since=row.connected_at,
                until=now,
            )
    if huddle.alone_since and huddle.alone_since <= now - ALONE_AFTER:
        if huddles.end_huddle(huddle.pk, at=now, alone_since_before=now - ALONE_AFTER):
            livekit.delete_room(huddle.room_name)
            done.ended += 1
