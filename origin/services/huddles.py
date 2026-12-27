"""The rules of huddles: joining, who is in, when one ends, and the limits (MIP-3530).

`join` gives a person a token for their chat's huddle. It does not say that they are in: that is
known only from LiveKit's webhooks, which `apply_event` turns into rows, and each change of who is in
goes to the chat's members through genos-sockets (`realtime_push.push_huddle`).

**Events are repeated, late and out of order.** Nothing is counted by "an event arrived". A person's
row remembers the newest connection it heard of (LiveKit's id and start time); an event about that
one again, or about an older one, does not change who is in, and neither does any event about a huddle
that ended. The time of a connection that no row tells of is still counted, once
(`huddle_connections`).

**Locks.** Every write takes the huddle's row first, so events and joins of one huddle queue up. Who
needs several huddles takes them in the order of their ids. The months (`HuddleUsage`,
`HuddleStarterUsage`) come last, for the moment it takes to add to them. LiveKit is never called while a lock is held.

**One call at a time (MIP-3552).** Whoever comes into a call is put out of the one they came into
before, in any chat.

**Minutes (MIP-3552, MIP-4074).** The time of a connection is added, when it ends and in the same
transaction, to the month of the person who started the call, whoever's connection it is, and to the
month of its team. As LiveKit bills it: whole seconds rounded up, and at least
`livekit.LEAST_SECONDS` (MIP-3657). The starter's plan limits theirs (`quota.get_huddle_minutes`), in
all their teams together; the teams' months added up are the total of Genos (MIP-3553). At a limit
nobody new gets in; `huddle_repair` ends the calls that are clearly over one, and a call that has run
too long. Who comes in more often than
`livekit.MAX_CONNECTIONS_A_MINUTE` is put out, and gets no token until that minute is over.

**Starting needs a paid plan (MIP-4071).** The effective plan of the person who starts decides (their
own, a paid plan of any team of theirs, or the first-month trial), not the plan of the chat's team.
Whoever comes into a call that somebody is in may be on any plan. Who asked while nobody was in and
then comes in first is the starter (`Huddle.starter`); after a break of a minute it is still the call
of before (`_whose_call`).

**Losing access ends the call (MIP-3531).** Every path that takes access away calls one of the
functions under "Taking people out", next to its genos-sockets push and never inside it: that push
does nothing when genos-sockets is not configured. LiveKit is told after the commit, with short
timeouts, and a call that fails costs the person's own action nothing: `huddle_repair` does it again
within minutes. A token cannot be cancelled on every LiveKit server, so a person who is put out gets
a new id for next time, and an id nobody has is put out whenever LiveKit reports it.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import (
    BigIntegerField,
    BooleanField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
)
from django.db.models.functions import Cast, Extract, Greatest, Now
from django.utils import timezone

from origin.models.chat.huddle_models import (
    ROOM_PREFIX,
    Huddle,
    HuddleParticipant,
    HuddleStarterUsage,
    HuddleUsage,
)
from origin.models.chat.unified_models import Channel, ChannelDirectPair, ChannelKind
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.services import (
    block_effects,
    huddle_connections,
    huddle_notices,
    huddle_quiet,
    huddle_ring,
    livekit,
)
from origin.services.livekit import LEAST_SECONDS, MAX_PARTICIPANTS
from origin.services.realtime_push import push_huddle, push_huddle_dismissed

logger = logging.getLogger(__name__)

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


# --- Who may be in ---------------------------------------------------------------------------
#
# A pilot can limit huddles to some teams (`HUDDLES_ONLY_TEAMS`, MIP-3703): a chat of one of those
# teams, for a member of one of them. It limits who is let in and who is shown the calls, nothing
# else: what LiveKit tells us and the repair count and end every call as before.


def team_has_huddles(team_id) -> bool:
    only = settings.HUDDLES_ONLY_TEAMS
    return only is None or team_id in only


def has_huddles(user_id) -> bool:
    """Whether this person has huddles at all. While they are limited to some teams, only the members
    and owners of those have them: a guest from another team does not."""
    only = settings.HUDDLES_ONLY_TEAMS
    if only is None:
        return True
    # Imported here for the reason given in `_member_q`.
    from origin.views.utils.scope_guards import on_team_q  # noqa: PLC0415

    teams = TeamMaster.objects.filter(pk__in=only, is_deleted=False)
    return teams.filter(on_team_q(OuterRef("pk"), user_id)).exists()


def chats_with_calls():
    """The chats that can have a huddle: not deleted, not archived (nor their project), and in a
    team that is open."""
    return Channel.objects.filter(
        is_deleted=False,
        archived_at__isnull=True,
        project__archived_at__isnull=True,
        team__is_deleted=False,
    )


def _member_q(user_id) -> Q:
    # Imported here: `channel_scope` loads most of the app, and that needs the services that import
    # this module to end a call.
    from origin.services.channel_scope import chat_member_q  # noqa: PLC0415

    return chat_member_q(user_id)


def with_allowed(rows):
    """`HuddleParticipant` rows, each with `allowed`: may they be in the call now? The rule of joining:
    a live account, in a chat that can have a call. A View only share is enough."""
    theirs = chats_with_calls().filter(
        _member_q(OuterRef(OuterRef("user_id"))), pk=OuterRef("huddle__channel_id")
    )
    rule = Q(user__is_active=True, user__is_deleted=False) & Q(Exists(theirs))
    return rows.annotate(allowed=ExpressionWrapper(rule, output_field=BooleanField()))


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
    many chats, huddles or people. The caller has checked `has_huddles`.

    `ageSeconds` is by the server's clock, so a page knows how much ringing is left (MIP-3895)."""
    chats = chats_with_calls().filter(_member_q(user_id))
    if settings.HUDDLES_ONLY_TEAMS is not None:
        chats = chats.filter(team_id__in=settings.HUDDLES_ONLY_TEAMS)
    present = HuddleParticipant.objects.filter(present=True).order_by("joined_at", "pk")
    rows = (
        Huddle.objects.filter(
            ended_at__isnull=True, started_at__isnull=False, channel_id__in=chats.values("id")
        )
        .select_related("channel")
        .prefetch_related(Prefetch("participants", queryset=present, to_attr="now_in"))
        .order_by("started_at", "pk")
    )
    now = timezone.now()
    return [
        {
            **describe(h, [_person(p) for p in h.now_in]),
            "ageSeconds": max(0, int((now - h.started_at).total_seconds())),
        }
        for h in rows
        if h.now_in
    ]


# --- Ringing (MIP-3895) ------------------------------------------------------------------------
#
# A huddle in a direct message rings the other person. One that they did not come into is "missed":
# read from the rows there are, so nothing new is stored. What a person declined or closed is kept
# in the cache: losing it shows a missed notice once more.

MISSED_FOR = timedelta(hours=24)
MISSED_LIMIT = 5
DISMISSED_SECONDS = 48 * 60 * 60


def _dismissed_key(huddle_id, user_id) -> str:
    return f"huddle-dismissed:{huddle_id}:{user_id}"


def ask_again(huddle_id, user_id) -> None:
    """The person is rung into the huddle: an earlier "Not now" no longer hides it."""
    cache.delete(_dismissed_key(huddle_id, user_id))


def dismissed_ids(user_id, huddle_ids) -> list[str]:
    """Those of these huddles that the person declined, or closed the notice of."""
    keys = {_dismissed_key(huddle_id, user_id): str(huddle_id) for huddle_id in huddle_ids}
    return [keys[key] for key in cache.get_many(list(keys))] if keys else []


def been_in(user_id, huddle_ids) -> list[str]:
    """Those of these running huddles that the person was in together with somebody who is still
    there: it is not calling them, and they did not miss it."""
    with_somebody = HuddleParticipant.objects.filter(
        huddle_id=OuterRef("huddle_id"), present=True, connected_at__lte=OuterRef("left_at")
    )
    rows = HuddleParticipant.objects.filter(
        Exists(with_somebody),
        user_id=user_id,
        huddle_id__in=list(huddle_ids),
        present=False,
        left_at__isnull=False,
    )
    return [str(huddle_id) for huddle_id in rows.values_list("huddle_id", flat=True)]


def dismiss(huddle_id, user_id, device_id=None) -> bool:
    """ "Not now", or closing a missed notice. False when the person may not see this huddle."""
    huddle = Huddle.objects.filter(pk=huddle_id).first()
    if huddle is None or not team_has_huddles(huddle.team_id):
        return False
    if not chats_with_calls().filter(_member_q(user_id), pk=huddle.channel_id).exists():
        return False
    cache.set(_dismissed_key(huddle.pk, user_id), 1, DISMISSED_SECONDS)
    huddle_quiet.declined(huddle, user_id, huddle_ring.caller_of(huddle.pk, user_id))
    huddle_ring.forget(huddle.pk, user_id)
    push_huddle_dismissed(user_id, huddle.pk)
    huddle_notices.acted_on(huddle.pk, user_id, device_id)
    huddle_notices.declined(huddle.pk, user_id)
    return True


def missed_huddles(user_id) -> list[dict]:
    """The direct-message huddles of the last day that ended without `user_id`, newest first. Never
    one from a person they block, and only while it is the last huddle of its chat: a later one that
    somebody came into takes its place.

    One that everybody has left counts as ended: LiveKit keeps its room a moment, and a page that
    opens then must not find nothing."""
    chats = chats_with_calls().filter(_member_q(user_id), kind=ChannelKind.DM)
    if settings.HUDDLES_ONLY_TEAMS is not None:
        chats = chats.filter(team_id__in=settings.HUDDLES_ONLY_TEAMS)
    came = HuddleParticipant.objects.filter(huddle_id=OuterRef("pk"), joined_at__isnull=False)
    theirs = came.exclude(user_id=user_id)
    if blocked := block_effects.blocked_ids(user_id):
        theirs = theirs.exclude(user_id__in=blocked)
    somebody = HuddleParticipant.objects.filter(huddle_id=OuterRef("pk"), present=True)
    later = Huddle.objects.filter(
        Exists(came), channel_id=OuterRef("channel_id"), started_at__gt=OuterRef("started_at")
    )
    rows = list(
        Huddle.objects.filter(
            Q(ended_at__isnull=False) | ~Exists(somebody),
            ~Exists(came.filter(user_id=user_id)),
            Exists(theirs),
            ~Exists(later),
            started_at__gte=timezone.now() - MISSED_FOR,
            channel_id__in=chats.values("id"),
        )
        .annotate(caller=Subquery(theirs.order_by("joined_at", "pk").values("user_id")[:1]))
        .order_by("-started_at", "pk")
        .values("pk", "channel_id", "caller", "ended_at")[:MISSED_LIMIT]
    )
    hidden = set(dismissed_ids(user_id, [row["pk"] for row in rows]))
    return [
        {
            "huddleId": str(row["pk"]),
            "channelId": str(row["channel_id"]),
            "callerId": str(row["caller"]),
            "endedAt": row["ended_at"] or timezone.now(),
        }
        for row in rows
        if str(row["pk"]) not in hidden
    ]


# --- Limits ----------------------------------------------------------------------------------


def _first_of(moment: datetime) -> datetime:
    return moment.astimezone(dt_timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )


def month_start() -> datetime:
    return _first_of(timezone.now())


def _running_seconds(since) -> Sum:
    """The time of the calls that run now, from `since` on, over rows of `HuddleParticipant`."""
    return Sum(Now() - Greatest(F("connected_at"), since))


def total_seconds_this_month() -> int:
    """The time of `seconds_this_month`, of all teams together: also closed ones, and the ones deleted
    during the month. One statement, for the same reason."""
    since = month_start()
    finished = (
        HuddleUsage.objects.filter(month=since.date())
        .values("month")
        .annotate(total=Cast(Sum("seconds"), BigIntegerField()))
    )
    running = (
        HuddleParticipant.objects.filter(present=True, huddle__ended_at__isnull=True)
        .values("present")
        .annotate(total=Cast(Extract(_running_seconds(since), "epoch"), BigIntegerField()))
    )
    both = finished.values_list("total", flat=True).union(
        running.values_list("total", flat=True), all=True
    )
    return sum(max(0, seconds or 0) for seconds in both)


def seconds_this_month(starter_ids) -> dict:
    """`{user id: seconds}`: the time everybody spent this month (UTC) in the huddles each of these people
    started, in any team, with the calls that are running now.

    One statement, so somebody who leaves meanwhile is counted once: as running or as finished."""
    since = month_start()
    finished = HuddleStarterUsage.objects.filter(starter_id=OuterRef("pk"), month=since.date())
    running = (
        HuddleParticipant.objects.filter(
            present=True, huddle__starter_id=OuterRef("pk"), huddle__ended_at__isnull=True
        )
        .values("huddle__starter_id")
        .annotate(total=_running_seconds(since))
    )
    people = CustomUser.objects.filter(pk__in=starter_ids).values_list(
        "pk", Subquery(finished.values("seconds")), Subquery(running.values("total"))
    )
    return {
        user_id: (done or 0) + max(0, int(now_in.total_seconds()) if now_in else 0)
        for user_id, done, now_in in people
    }


def minutes_of(user_id) -> int | None:
    """The minutes a month in the huddles this person starts, by their plan. None = unlimited."""
    from origin.search_engine import quota  # noqa: PLC0415 - search_engine is heavy

    return quota.get_huddle_minutes(str(user_id))


def _has_minutes(starter_id) -> bool:
    """Has this person minutes left? A call nobody is known to have started has no limit but the total."""
    if starter_id is None:
        return True
    limit = minutes_of(starter_id)
    return limit is None or seconds_this_month([starter_id]).get(starter_id, 0) < limit * 60


def _check_minutes(starter_id, user) -> None:
    if not _has_minutes(starter_id):
        mine = starter_id == user.pk
        if mine and not can_start(user.pk):
            raise _needs_plan()
        # The code is the total's: the apps from before this rule say of it that the minutes are used up
        # and when new ones come, and of `huddle_minutes_used` that the TEAM used them.
        whose = (
            "You have used your" if mine else "The person who started this huddle has used their"
        )
        raise HuddleRefused(
            "huddle_total_minutes_used",
            f"{whose} huddle minutes for this month. New ones come on the 1st (UTC).",
            403,
            minutesOf="you" if mine else "starter",
        )


def _check_total() -> None:
    if total_seconds_this_month() >= settings.HUDDLES_TOTAL_MONTHLY_MINUTES * 60:
        raise HuddleRefused(
            "huddle_total_minutes_used",
            "Genos has used all its huddle minutes for this month. New ones come on the 1st.",
            403,
        )


def huddles_over_their_minutes(starters: dict) -> set:
    """Of `{huddle id: who started it}`, those that end: that person is so far over their minutes, or
    everybody together over the total. A little later than nobody new gets in, so that a call is not cut
    on the exact minute."""

    def over(seconds, minutes):
        return seconds * 100 >= minutes * 60 * settings.HUDDLES_END_CALLS_AT_PERCENT

    if not starters or over(total_seconds_this_month(), settings.HUDDLES_TOTAL_MONTHLY_MINUTES):
        return set(starters)
    used = seconds_this_month({user_id for user_id in starters.values() if user_id})
    limits = {user_id: minutes_of(user_id) for user_id in used}
    ended = {u for u, limit in limits.items() if limit is not None and over(used[u], limit)}
    return {huddle_id for huddle_id, user_id in starters.items() if user_id in ended}


def _by_month(huddle, start, end) -> Counter:
    """One connection's time as LiveKit bills it: `{(team, starter, month): seconds}`, each month with
    its own part. For `_save_spent`."""
    whose = (huddle.team_id, huddle.starter_id) if huddle else (None, None)
    out: Counter = Counter()
    seconds = max(LEAST_SECONDS, _seconds(start, end)) if start else 0
    done = 0
    while done < seconds:
        month = _first_of(start + timedelta(seconds=done))
        following = _first_of(month + timedelta(days=32))
        until_then = min(seconds, max(done + 1, _seconds(start, following)))
        out[*whose, month.date()] += until_then - done
        done = until_then
    return out


def _spent(huddle, row, until) -> Counter:
    """Add the time of this person's connection to the huddle, and return it. The caller saves the
    huddle, then this with `_save_spent`."""
    huddle_connections.first_time(row.connection_sid)
    out = _by_month(huddle, row.connected_at, until)
    huddle.participant_seconds += out.total()
    return out


def _count_unknown(huddle, sid, since, until) -> bool:
    """The end of a connection that is nobody's newest one: to a huddle that ended or whose row is
    gone (None), with an id that was replaced, or older than what we know. LiveKit bills it like any
    other. False when it was counted before."""
    if huddle and huddle.participants.filter(connection_sid=sid).exists():
        return False
    if not huddle_connections.first_time(sid):
        return False
    try:
        # Without a huddle nobody knows whose it was: the time is in the total.
        spent = _by_month(huddle, since, until)
        if huddle:
            huddle.participant_seconds += spent.total()
            huddle.save(update_fields=["participant_seconds"])
        _save_spent(spent)
    except Exception:
        huddle_connections.not_counted(sid)  # LiveKit sends the event again
        raise
    return True


def _save_spent(spent: Counter) -> None:
    """Add to the months of the teams and of the people who started. The last thing a transaction locks,
    after every huddle it needs, and in one order: many huddles share these rows, so two transactions
    could wait for each other."""
    teams, starters = Counter(), Counter()
    for (team_id, starter_id, month), seconds in spent.items():
        teams[team_id, month] += seconds
        if starter_id:
            starters[starter_id, month] += seconds
    for months, model, whose in (
        (teams, HuddleUsage, "team_id"),
        (starters, HuddleStarterUsage, "starter_id"),
    ):
        for (pk, month), seconds in sorted(months.items()):
            row = model.objects.filter(**{whose: pk}, month=month)
            if row.update(seconds=F("seconds") + seconds):
                continue
            # Two may write the month's first time at once: one makes the row, both add to it.
            model.objects.bulk_create([model(**{whose: pk}, month=month)], ignore_conflicts=True)
            row.update(seconds=F("seconds") + seconds)
            if model is HuddleStarterUsage:
                _forget_earlier_months()


def _forget_earlier_months() -> None:
    """How long anybody's calls took in a month that is over is needed for nothing. After the commit, so
    that no other row is locked with it."""
    earlier = HuddleStarterUsage.objects.filter(month__lt=month_start().date())
    transaction.on_commit(lambda: earlier.delete(), robust=True)


def usage_row_deleted(usage) -> None:
    """A team is deleted for good, and its months with it. This month's time stays in the total, in
    the row that names no team."""
    if usage.team_id and usage.month >= month_start().date():
        _save_spent(Counter({(None, None, usage.month): usage.seconds}))


# --- Joining ---------------------------------------------------------------------------------


def can_start(user_id) -> bool:
    """May this person start a huddle, by their plan (MIP-4071)?"""
    return minutes_of(user_id) != 0


# A break this short may have taken everybody out at once (the media server restarted): it is still the
# call of before. The web app trusts a break for as long (`TRUST_BREAK_MS`).
COMES_BACK = timedelta(seconds=60)


def _needs_plan() -> HuddleRefused:
    # The code and the 0 are what the apps from before this rule read as "not in the plan".
    return HuddleRefused(
        "huddle_minutes_used",
        "Starting a huddle needs the Core plan or higher. You can join one that somebody else started.",
        403,
        monthlyMinutes=0,
        needsPlan="core",
    )


def _whose_call(channel, user) -> tuple[uuid.UUID | None, bool]:
    """Whose minutes the call uses that `user` asks to join, and whether they start it. Raises
    `HuddleRefused` when those are used up. Who comes into a running call may be on any plan. Who comes
    in while nobody is in it needs a paid one, and starts a call, unless they were in it a moment ago:
    then it stays its starter's."""
    calls = HuddleParticipant.objects.filter(huddle__channel=channel)
    running = calls.filter(present=True, huddle__ended_at__isnull=True)
    for starter_id in running.values_list("huddle__starter_id", flat=True)[:1]:
        _check_minutes(starter_id, user)
        return starter_id, False
    if not can_start(user.pk):
        raise _needs_plan()
    since = timezone.now() - COMES_BACK
    was_in = calls.filter(user=user, left_at__gte=since, huddle__starter__isnull=False)
    was_in = was_in.order_by("-left_at")
    for starter_id in was_in.values_list("huddle__starter_id", flat=True)[:1]:
        # A call that ended because its starter's minutes did can go on at once, on somebody else's.
        if _has_minutes(starter_id):
            return starter_id, False
    _check_minutes(user.pk, user)
    return user.pk, True


def is_self_chat(channel) -> bool:
    return ChannelDirectPair.objects.filter(channel=channel, user_lo=F("user_hi")).exists()


def _open_huddle(channel) -> Huddle | None:
    return Huddle.objects.filter(channel=channel, ended_at__isnull=True).first()


def _close_emptied_call(channel) -> None:
    """A direct message called again after everybody left is a new call, with its own huddle: it
    rings, and it can be missed. LiveKit keeps the old room a moment, and closes it itself."""
    if channel.kind != ChannelKind.DM:
        return
    huddle = _open_huddle(channel)
    if huddle and huddle.started_at and not huddle.participants.filter(present=True).exists():
        end_huddle(huddle.pk, at=timezone.now())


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


def _may_still_join(participant, user) -> bool:
    """LiveKit was asked since `user` was let in here, which can take seconds. Read after their row is
    committed: whoever loses the chat or their session later finds that row, and puts them out."""
    rows = HuddleParticipant.objects.filter(pk=participant.pk)
    return with_allowed(rows).filter(allowed=True, user__token_version=user.token_version).exists()


def join(channel, user) -> Joined:
    """A token for the chat's huddle. The caller has checked that `user` may use the chat. Raises
    `HuddleRefused`."""
    if huddle_connections.comes_too_often(user.pk):
        raise HuddleRefused(
            "huddle_too_many_connections", "You joined too often. Try again in a minute.", 429
        )
    _check_total()  # first: a plan is not offered when it would not help
    _whose_call(channel, user)
    _close_emptied_call(channel)
    for attempt in range(3):  # a huddle can end between reading it and joining it
        if attempt:  # the call they came into may be the one that ended: now they would start one
            _whose_call(channel, user)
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
            # Again under the lock, which every leave waits for.
            starter_id, starts = _whose_call(channel, user)
            if starts:  # they are the starter once they are in: somebody else may be faster
                starter_id = huddle.starter_id
            # The call of before goes on after a break in a direct message with a new row.
            if (huddle.room_sid, huddle.starter_id) != (room_sid, starter_id):
                huddle.room_sid, huddle.starter_id = room_sid, starter_id
                huddle.save(update_fields=["room_sid", "starter"])
            participant, _created = HuddleParticipant.objects.update_or_create(
                huddle=huddle, user=user, defaults={"starts": starts}
            )
        if not _may_still_join(participant, user):
            raise HuddleRefused("huddle_ended", "This huddle just ended. Try again.", 409)
        huddle.channel = channel
        return Joined(
            huddle=huddle,
            participant=participant,
            token=livekit.join_token(huddle.room_name, str(participant.pk)),
            people=_people(huddle),
        )
    raise HuddleRefused("huddle_ended", "This huddle just ended. Try again.", 409)


# --- Staying ---------------------------------------------------------------------------------


@transaction.atomic
def stay(huddle_id, user_id) -> bool:
    """ "Stay", from somebody who is alone: the time until `huddle_repair` ends the call for that
    starts again (MIP-3704). False when they are not in this call. Only `alone_since` moves: how long
    a call may run and the month's minutes are counted as before."""
    huddle = _locked(huddle_id)
    if huddle is None or not team_has_huddles(huddle.team_id):
        return False
    mine = huddle.participants.filter(user_id=user_id, present=True)
    if not with_allowed(mine).filter(allowed=True).exists():
        return False
    # Only when we count one person as in: a time written on a call of several would end it later.
    if huddle.alone_since:
        huddle.alone_since = timezone.now()
        huddle.save(update_fields=["alone_since"])
    return True


# --- What LiveKit tells us -------------------------------------------------------------------


def _uuid(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def huddle_of_room(name) -> uuid.UUID | None:
    """The huddle a LiveKit room belongs to, or None when it is no room of ours."""
    if not isinstance(name, str) or not name.startswith(ROOM_PREFIX):
        return None
    return _uuid(name[len(ROOM_PREFIX) :])


def sid_or_empty(value) -> str:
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


def came_at(milliseconds, seconds) -> datetime | None:
    """When a connection began, as LiveKit tells it."""
    return _moment(milliseconds, 1000) or _moment(seconds)


def _seconds(start, end) -> int:
    """Whole seconds, rounded up."""
    return max(0, math.ceil((end - start).total_seconds())) if start and end else 0


def apply_event(event: dict) -> bool:
    """Write what one verified webhook event says. False when it changes nothing: a kind we do not
    use, a room or a person we do not know, a huddle that ended, a repeat, or old news."""
    kind, room = event.get("event"), event.get("room")
    if kind not in (
        "participant_joined",
        "participant_left",
        "participant_connection_aborted",
        "room_finished",
    ):
        return False
    huddle_id = huddle_of_room(room.get("name")) if isinstance(room, dict) else None
    if huddle_id is None:
        return False
    at = _moment(event.get("createdAt")) or timezone.now()
    if kind == "room_finished":
        return end_huddle(huddle_id, at=at, room_sid=sid_or_empty(room.get("sid")))
    person = event.get("participant")
    if not isinstance(person, dict):
        return False
    return apply_connection(
        huddle_id,
        identity=person.get("identity"),
        room_sid=sid_or_empty(room.get("sid")),
        sid=sid_or_empty(person.get("sid")),
        since=came_at(person.get("joinedAtMs"), person.get("joinedAt")) or at,
        until=None if kind == "participant_joined" else at,
        got_in=kind != "participant_connection_aborted",
    )


def _locked(huddle_id) -> Huddle | None:
    return Huddle.objects.select_for_update().filter(pk=huddle_id, ended_at__isnull=True).first()


def _told(huddle, event: str, people: list[dict], at) -> None:
    """Who is in changed: since when one person is alone, and the news for the chat."""
    if len(people) != 1:
        huddle.alone_since = None
    elif huddle.alone_since is None:
        huddle.alone_since = at
    huddle.save(update_fields=["alone_since"])
    push_huddle(event, huddle, people)


@transaction.atomic
def apply_connection(
    huddle_id, *, identity, room_sid, sid, since, until, got_in: bool = True
) -> bool:
    """One connection of one person: open since `since`, and closed at `until` when that is set.
    Without `got_in` it closed before the person was in: it only counts.

    Someone who came in is looked at again, also when the news is a repeat: the huddle has to be
    open, the chat still there, and the person still allowed in it."""
    if not sid or not isinstance(identity, str) or not identity:
        return False
    came = until is None
    # The first and only news of it, so whoever may not be here is dealt with now.
    is_new = came or not got_in
    huddle = Huddle.objects.select_for_update().filter(pk=huddle_id).first()
    if huddle is None or huddle.ended_at:
        # Over, or its chat is gone for good. A token that is still valid opened the room again: the
        # removal ends that token too, where LiveKit can.
        if is_new:
            _ask_after_commit([_deletion(huddle_id), _removal(huddle_id, identity)])
        return not came and _count_unknown(huddle, sid, since, until)
    participant_id = _uuid(identity)
    row = participant_id and with_allowed(huddle.participants).filter(pk=participant_id).first()
    if came and not (row and row.allowed):
        if not chats_with_calls().filter(pk=huddle.channel_id).exists():
            _ask_after_commit([_deletion(huddle_id)])
            return end_huddle(huddle_id, at=timezone.now())
        if not row:
            _ask_after_commit([_removal(huddle_id, identity)])
            return False
        asks, spent = _put_out(huddle, [row], timezone.now())
        _save_spent(spent)
        _ask_after_commit(asks)
        return True
    if not row:
        if is_new:
            _ask_after_commit([_removal(huddle_id, identity)])
        return _count_unknown(huddle, sid, since, until)
    if not got_in:
        counted = _count_unknown(huddle, sid, since, until)
        if counted and huddle_connections.came_too_often(row.user_id, since):
            _stop_after_commit(row.user_id)
        return counted

    spent: Counter = Counter()
    too_often = False
    if sid == row.connection_sid:
        if came or not row.present:
            return False  # told before
    elif row.connected_at and (
        since < row.connected_at
        or (since == row.connected_at and huddle_connections.was_counted(sid))
    ):
        # About an older connection than the one we know.
        return not came and _count_unknown(huddle, sid, since, until)
    else:
        # A new connection. It took the call over from the one before, if that was still open.
        if row.present:
            spent += _spent(huddle, row, since)
        # Before the time is counted: the news that they left can be the first that comes.
        if row.starts:
            if not huddle.participants.filter(present=True).exists():
                huddle.starter_id = row.user_id
            row.starts = False
        row.connection_sid, row.connected_at = sid, since
        row.joined_at = row.joined_at or since
        too_often = huddle_connections.came_too_often(row.user_id, since)

    was_in = row.present
    if not came:
        # The end is told in whole seconds, the start in milliseconds.
        until = max(until, row.connected_at)
        spent += _spent(huddle, row, until)
    elif room_sid:
        huddle.room_sid = room_sid  # the room this person is in is the one that is open
    row.present, row.left_at = came, until
    # Named fields: a row that account deletion removed meanwhile must not come back.
    row.save(
        update_fields=[
            "present",
            "joined_at",
            "left_at",
            "connection_sid",
            "connected_at",
            "starts",
        ]
    )

    first = row.present and huddle.started_at is None
    if first:
        huddle.started_at = since
    huddle.save(update_fields=["room_sid", "started_at", "starter", "participant_seconds"])
    if row.present != was_in:
        people = _people(huddle)
        # Before the chat is told: a page that hears of the call asks whether it is quiet.
        if row.present:
            _note_for_quiet(huddle, row.user_id, first)
        _told(huddle, STARTED if first else UPDATED, people, until or since)
        if first:
            huddle_notices.started(huddle.pk, row.user_id)
        elif row.present:
            huddle_notices.answered(huddle.pk, row.user_id)
        elif not people:
            huddle_notices.nobody_left(huddle.pk)
    _save_spent(spent)
    if too_often:
        _stop_after_commit(row.user_id)
    elif came:
        # After the commit: it takes other huddles' rows, and this one's is held until then.
        transaction.on_commit(lambda: keep_newest_call(row.user_id), robust=True)
    return True


def _note_for_quiet(huddle, user_id, first: bool) -> None:
    """The person is in the call; with `first`, they started it. Written after the commit."""

    def run():
        huddle_quiet.came_in(huddle, user_id)
        huddle_ring.forget(huddle.pk, user_id)
        if first:
            huddle_quiet.rang(huddle, user_id)

    transaction.on_commit(run, robust=True)


def _stop_after_commit(user_id) -> None:
    """More connections in a minute than a person makes: out of every call, and the ids their tokens
    name are replaced. `join` gives them no other token in that minute."""
    logger.warning("huddles: too many connections of one person in a minute; they are put out")
    transaction.on_commit(lambda: _put_out_where(user_id=user_id), robust=True)


@transaction.atomic
def end_huddle(huddle_id, *, at, room_sid=None, alone_since_before=None) -> bool:
    """Close the huddle and everybody still marked as in. With `room_sid`, only if that is the room
    that is open: LiveKit tells the end of an earlier room late. With `alone_since_before`, only if
    one person has been alone in it since then."""
    huddle = _locked(huddle_id)
    if huddle is None:
        return False
    if room_sid is not None and huddle.room_sid and room_sid != huddle.room_sid:
        return False
    if alone_since_before is not None and not (
        huddle.alone_since and huddle.alone_since <= alone_since_before
    ):
        return False
    still_in = list(huddle.participants.filter(present=True))
    spent: Counter = Counter()
    for row in still_in:
        spent += _spent(huddle, row, at)
    huddle.participants.filter(present=True).update(present=False, left_at=at)
    # Asked for a token and never came: nothing to remember.
    huddle.participants.filter(joined_at__isnull=True).delete()
    huddle.ended_at, huddle.alone_since = at, None
    huddle.save(update_fields=["ended_at", "alone_since", "participant_seconds"])
    if huddle.started_at:
        push_huddle(ENDED, huddle, [])
        huddle_notices.nobody_left(huddle.pk)
    _save_spent(spent)
    return True


# --- Taking people out -----------------------------------------------------------------------
#
# Called in the transaction that takes the access away, or after it. All do nothing, and read
# nothing, while huddles are off.

# After this long a person's own action starts no further call to LiveKit. The repair does the rest.
ASK_SECONDS = 5


def after_access_lost(user_ids) -> None:
    """These people may have lost a chat, a project, a team or a share. Once that is committed, each
    is put out of the calls they may not be in any more."""
    ids = [user_id for user_id in user_ids if user_id]
    if enabled() and ids:
        transaction.on_commit(lambda: _put_out_where(user_id__in=ids, allowed=False), robust=True)


def after_sessions_ended(user_id) -> None:
    """The person was signed out, by themselves elsewhere or by an operator: out of every call. We do
    not know which session a call belongs to, so one that goes on has to join again."""
    if enabled():
        transaction.on_commit(lambda: _put_out_where(user_id=user_id), robust=True)


def put_out_everywhere(user_id) -> None:
    """The account is being deleted. Call it BEFORE its rows go: they are the only link from the
    person to their ids in LiveKit. Part of the caller's transaction; LiveKit is told after it."""
    if enabled():
        _put_out_where(user_id=user_id)


def end_after_commit(**which) -> None:
    """End the open huddles that `which` selects (a filter on `Huddle`), once the caller's change is
    committed: their chat was archived or deleted, or their team closed."""
    if enabled():
        transaction.on_commit(lambda: _end_where(**which), robust=True)


def end_before_delete(**which) -> None:
    """As `end_after_commit`, for huddles whose rows are about to be deleted with their chat. Part of
    the caller's transaction, so the time spent in them is counted; LiveKit is told after it."""
    if enabled():
        _end_where(**which)


def huddle_row_deleted(huddle) -> None:
    """The row of a huddle that has not ended is being deleted, with its team. Its room must not run
    on."""
    if huddle.ended_at is None and enabled():
        _ask_after_commit([_deletion(huddle.pk)])


def keep_newest_call(user_id) -> None:
    """A person is in one call at a time: the one they came into last. Out of the others."""
    calls = (
        HuddleParticipant.objects.filter(
            user_id=user_id, present=True, huddle__ended_at__isnull=True, connected_at__isnull=False
        )
        .order_by("-connected_at", "-huddle_id")
        .values_list("huddle_id", "connected_at")
    )
    if len(calls) > 1:
        newest, since = calls[0]
        _put_out_where(~Q(huddle_id=newest), user_id=user_id, present=True, connected_at__lte=since)


def _put_out_where(*conditions, **which) -> None:
    rows = with_allowed(HuddleParticipant.objects.filter(huddle__ended_at__isnull=True))
    rows = rows.filter(*conditions, **which)
    ids = set(rows.values_list("huddle_id", flat=True))
    if not ids:
        return
    asks, spent = [], Counter()
    with transaction.atomic():
        # All of them first, in one order, so that two of these never wait for each other.
        open_ones = Huddle.objects.select_for_update().filter(pk__in=ids, ended_at__isnull=True)
        for huddle in list(open_ones.order_by("pk")):
            more, seconds = _put_out(huddle, list(rows.filter(huddle=huddle)), timezone.now())
            asks += more
            spent += seconds
        _save_spent(spent)
        _ask_after_commit(asks)


def _put_out(huddle, rows, at) -> tuple[list, Counter]:
    """Mark these people as out, under the huddle's lock. Returns what to ask of LiveKit, and the time
    to give to `_save_spent`.

    Each row gets a new id, which is a person's identity in LiveKit: the tokens they hold name the
    old one, so none opens the call again, and a person who may come back joins as someone new."""
    asks = [_removal(huddle.pk, str(row.pk)) for row in rows]
    spent: Counter = Counter()
    was_in = [row for row in rows if row.present]
    for row in rows:
        out = {"present": False, "left_at": at} if row.present else {}
        huddle.participants.filter(pk=row.pk).update(
            id=uuid.uuid4(), connection_sid="", connected_at=None, **out
        )
    if was_in:
        for row in was_in:
            spent += _spent(huddle, row, at)
        huddle.save(update_fields=["participant_seconds"])
        _told(huddle, UPDATED, _people(huddle), at)
    return asks, spent


def _end_where(**which) -> None:
    asks = []
    for huddle_id in Huddle.objects.filter(ended_at__isnull=True, **which).values_list(
        "pk", flat=True
    ):
        end_huddle(huddle_id, at=timezone.now())
        asks.append(_deletion(huddle_id))
    _ask_after_commit(asks)


def _removal(huddle_id, identity: str):
    room = f"{ROOM_PREFIX}{huddle_id}"
    return lambda: livekit.remove_participant(room, identity)


def _deletion(huddle_id):
    room = f"{ROOM_PREFIX}{huddle_id}"
    return lambda: livekit.delete_room(room)


def _ask_after_commit(asks: list) -> None:
    if asks:
        transaction.on_commit(lambda: _ask(asks), robust=True)


def _ask(asks: list) -> None:
    """Tell LiveKit, one call after the other. Stops at the first that fails, and after
    `ASK_SECONDS`: the repair finds whoever is still in."""
    until = time.monotonic() + ASK_SECONDS
    for done, ask in enumerate(asks):
        try:
            if time.monotonic() < until:
                ask()
                continue
        except livekit.LiveKitUnavailable:
            pass
        logger.warning("huddles: %s removals left to the repair", len(asks) - done)
        return
