"""Repeated calls in a direct message (MIP-3953).

The same caller's next calls are quiet for the person called, for `QUIET_SECONDS`, after "Not now",
and while `UNANSWERED_LIMIT` calls of the last `QUIET_SECONDS` went unanswered. A quiet call makes
no sound and no ringing push (`huddle_notices`, and `quiet` of the live list for the app), and can
still be joined. Coming into a call of that chat ends it.

Kept in the cache: losing it lets a call ring.
"""

from __future__ import annotations

from django.core.cache import cache
from django.utils import timezone

from origin.models.chat.unified_models import ChannelKind

UNANSWERED_LIMIT = 3
QUIET_SECONDS = 10 * 60
# What one call was decided to be is read while that call runs.
_CALL_SECONDS = 24 * 60 * 60


def _now() -> float:
    return timezone.now().timestamp()


def _pair_key(channel_id, caller_id, callee_id) -> str:
    return f"huddle-unanswered:{channel_id}:{caller_id}:{callee_id}"


def _declined_key(channel_id, caller_id, callee_id) -> str:
    return f"huddle-declined:{channel_id}:{caller_id}:{callee_id}"


def _call_key(huddle_id, user_id) -> str:
    return f"huddle-quiet:{huddle_id}:{user_id}"


def _rung_by_key(channel_id, user_id) -> str:
    return f"huddle-rung-by:{channel_id}:{user_id}"


def _others(channel, user_id):
    from origin.services.channel_scope import chat_member_rows  # noqa: PLC0415 - loads the app

    return chat_member_rows(channel).exclude(user_id=user_id).values_list("user_id", flat=True)


def rang(huddle, caller_id) -> None:
    """A call starts: decide for each person called whether it is quiet. It counts as unanswered
    until they come into a call of the chat."""
    channel = huddle.channel
    if channel.kind != ChannelKind.DM:
        return
    for callee_id in _others(channel, caller_id):
        if _count_ring(channel.id, caller_id, callee_id):
            cache.set(_call_key(huddle.pk, callee_id), 1, _CALL_SECONDS)


def rung(channel_id, caller_id, callee_id) -> bool:
    """One person is rung into a running call, in any kind of chat (`huddle_ring`). True when this
    ring is quiet; otherwise it counts as unanswered."""
    callers = cache.get(_rung_by_key(channel_id, callee_id), set())
    cache.set(_rung_by_key(channel_id, callee_id), callers | {str(caller_id)}, QUIET_SECONDS)
    return _count_ring(channel_id, caller_id, callee_id)


def _count_ring(channel_id, caller_id, callee_id) -> bool:
    now = _now()
    pair = _pair_key(channel_id, caller_id, callee_id)
    rings = [at for at in cache.get(pair, []) if now - at < QUIET_SECONDS]
    declined = cache.get(_declined_key(channel_id, caller_id, callee_id))
    if len(rings) >= UNANSWERED_LIMIT or (declined and now - declined < QUIET_SECONDS):
        return True
    cache.set(pair, [*rings, now], QUIET_SECONDS)
    return False


def declined(huddle, user_id, rung_by=None) -> None:
    """ "Not now" to a call that runs, `rung_by` the person who rang them into it. Closing the notice
    of one that is over says nothing."""
    is_direct = huddle.channel.kind == ChannelKind.DM
    if not (is_direct or rung_by):
        return
    present = huddle.participants.filter(present=True).exclude(user_id=user_id)
    callers = {str(uid) for uid in present.values_list("user_id", flat=True)}
    if not callers:
        return
    if not is_direct:
        callers = set()
    if rung_by:
        callers.add(str(rung_by))
    for caller_id in callers:
        cache.set(_declined_key(huddle.channel_id, caller_id, user_id), _now(), QUIET_SECONDS)


def came_in(huddle, user_id) -> None:
    """The person is in a call of this chat: nobody there is quiet for them any more."""
    if huddle.channel.kind == ChannelKind.DM:
        callers = _others(huddle.channel, user_id)
    else:
        callers = cache.get(_rung_by_key(huddle.channel_id, user_id), set())
    cache.delete_many(
        [
            key(huddle.channel_id, caller_id, user_id)
            for caller_id in callers
            for key in (_pair_key, _declined_key)
        ]
    )


def is_quiet(huddle_id, user_id) -> bool:
    return bool(cache.get(_call_key(huddle_id, user_id)))


def quiet_ids(user_id, huddle_ids) -> list[str]:
    """Those of these huddles that are quiet for the person."""
    keys = {_call_key(huddle_id, user_id): str(huddle_id) for huddle_id in huddle_ids}
    return [keys[key] for key in cache.get_many(list(keys))] if keys else []
