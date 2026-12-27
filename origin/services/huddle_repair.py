"""Compare the open huddles with what LiveKit says is running, and put right what differs (MIP-3531).

LiveKit does not promise to deliver its webhooks, a removal can fail, and access can end where no
code of ours runs. So every pass asks LiveKit itself:

* a huddle whose room is gone ends, and its live marker goes;
* a room without an open huddle is closed (it ended, or its chat was deleted for good);
* a huddle in a chat that is gone or archived ends;
* people who came or left without us hearing are marked so, and whoever may not be in is put out;
* somebody who is in two calls stays in the one they came into last;
* one person alone for `ALONE_AFTER` ends the huddle (their "Stay" starts that time again), and so
  does a call that has run for HUDDLES_MAX_CALL_HOURS or whose starter is clearly over their monthly
  minutes (MIP-3552, MIP-4074), and every call does when all together are over the total (MIP-3553).

It also alerts the operator, once a month, before that total is reached (`_warn_of_the_total`).

Runs in every pass of `message_reminder_tick`, the `reminder-tick` service, about once a minute. That
service needs the HUDDLES_* and LIVEKIT_* settings of the web service. What fails for one room does
not keep the others waiting.

What is read here is read BEFORE LiveKit is asked, and every change is decided again under the
huddle's lock, so someone who joins in between is not taken for someone who left.
"""

from __future__ import annotations

import logging
import random
import time
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.common.ops_models import OpsAlert, OpsAlertKind
from origin.services import huddles, livekit, ops_alerts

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
    failed: int = 0  # rooms LiveKit did not answer for; the next pass sees them again


def repair() -> Repaired | None:
    """One pass. None while huddles are off. Never raises for LiveKit being away."""
    now = timezone.now()
    if not huddles.enabled():
        _warn_if_forgotten(now)
        return None
    _warn_of_the_total()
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


def _warn_of_the_total() -> None:
    """One alert a month, which the ops-alert-tick service mails; another one if the total is changed
    and most of the new one is used too."""
    total, warn_at = settings.HUDDLES_TOTAL_MONTHLY_MINUTES, settings.HUDDLES_WARN_AT_PERCENT
    seconds = huddles.total_seconds_this_month()
    if not total or seconds * 100 < total * 60 * warn_at:
        return
    key = f"huddle_minutes:{huddles.month_start():%Y-%m}:{total}"
    if OpsAlert.objects.filter(key=key).exists():
        return
    percent = seconds * 100 // (total * 60)
    ops_alerts.raise_alert(
        OpsAlertKind.HUDDLE_MINUTES,
        key,
        f"Huddles have used {percent}% of this month's minutes of all teams "
        f"({seconds // 60:,} of {total:,})",
        {"percent": percent, "threshold": warn_at},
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
    in_calls = Counter(
        row.user_id for rows in people.values() for row in rows.values() if row.present
    )
    for user_id in (user_id for user_id, calls in in_calls.items() if calls > 1):
        huddles.keep_newest_call(user_id)

    # Asked after the list: a huddle's row is there before its room.
    starters = dict(
        Huddle.objects.filter(
            pk__in=rooms, ended_at__isnull=True, channel__in=huddles.chats_with_calls()
        ).values_list("pk", "starter_id")
    )
    may_run = set(starters)
    running = [h for h in known.values() if h.pk in may_run]
    # Read once, here: the age of a call and the use of a month only grow.
    too_long = now - timedelta(hours=settings.HUDDLES_MAX_CALL_HOURS)
    over = huddles.huddles_over_their_minutes({h.pk: starters[h.pk] for h in running})
    too_old = {h.pk for h in running if h.started_at and h.started_at <= too_long}
    to_end = too_old | over

    # Everything that takes a call to LiveKit, in no order: a pass that runs out of time does not
    # always skip the same rooms.
    work = [lambda pk=pk: _close(pk, now, done) for pk in {*(set(rooms) - may_run), *too_old}]
    work += [lambda pk=pk: _close_if_still_over(pk, now, done) for pk in over - too_old]
    work += [
        lambda h=h: _check(h, rooms[h.pk], people.get(h.pk, {}), now, done)
        for h in running
        if h.pk not in to_end
    ]
    random.shuffle(work)
    for at, one in enumerate(work):
        if time.monotonic() >= until:
            logger.warning("huddles: %s left for the next pass", len(work) - at)
            break
        try:
            one()
        except livekit.LiveKitUnavailable:
            done.failed += 1
    if done.failed:
        logger.warning("huddles: LiveKit did not answer for %s rooms; again next pass", done.failed)


def _close(huddle_id, now, done: Repaired) -> None:
    """End the huddle, if there is one, and close its room."""
    had_one = huddles.end_huddle(huddle_id, at=now)
    done.ended += had_one
    livekit.delete_room(f"{huddles.ROOM_PREFIX}{huddle_id}")
    done.rooms_closed += not had_one


def _close_if_still_over(huddle_id, now, done: Repaired) -> None:
    """Somebody else may have started the same huddle again since the pass began."""
    whose = dict(Huddle.objects.filter(pk=huddle_id).values_list("pk", "starter_id"))
    if huddles.huddles_over_their_minutes(whose):
        _close(huddle_id, now, done)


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
