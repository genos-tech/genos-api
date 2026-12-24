"""What is remembered for a while about single connections to a huddle (MIP-3657).

A person's row knows their newest connection only, and it can be gone, or have another id, when
LiveKit tells the end of one. Two things are kept in the cache instead of a table, since nobody needs
them for long:

* which connections were counted, by LiveKit's id, so that one told again is not counted again;
* how many connections each person began in a minute.

With the cache down a connection counts as new and nobody as coming too often: time may then be
counted twice, and is never left out.
"""

from __future__ import annotations

from datetime import timedelta
from time import time

from origin.services import throttles
from origin.services.livekit import MAX_CONNECTIONS_A_MINUTE

# LiveKit signs an event for minutes, and the repair finds what is still open within minutes.
REMEMBER = timedelta(days=1)


def _in_cache(do, *, if_down):
    try:
        return do(throttles.throttle_cache())
    except throttles.CACHE_ERRORS as exc:
        if not isinstance(exc, throttles.CacheDown):
            throttles._trip_breaker()
        return if_down


def _counted_key(sid: str) -> str:
    return f"huddle_counted:{sid}"


def first_time(sid: str) -> bool:
    """Mark this connection as counted. False when it was already; of two at once, one gets True."""
    key, seconds = _counted_key(sid), REMEMBER.total_seconds()
    return bool(_in_cache(lambda cache: cache.add(key, 1, int(seconds)), if_down=True))


def was_counted(sid: str) -> bool:
    return _in_cache(lambda cache: cache.get(_counted_key(sid)), if_down=None) is not None


def not_counted(sid: str) -> None:
    """Take `first_time` back: writing it down failed."""
    _in_cache(lambda cache: cache.delete(_counted_key(sid)), if_down=None)


def _minute_key(user_id, seconds: float) -> str:
    return f"huddle_connections:{user_id}:{int(seconds // 60)}"


def came_too_often(user_id, since) -> bool:
    """Count one more connection of this person, begun at `since`. True when it is more than
    `MAX_CONNECTIONS_A_MINUTE` in that minute of the clock."""
    key = _minute_key(user_id, since.timestamp())

    def count(cache):
        return 1 if cache.add(key, 1, 120) else cache.incr(key)

    try:
        return _in_cache(count, if_down=0) > MAX_CONNECTIONS_A_MINUTE
    except ValueError:  # it expired in between
        return False


def comes_too_often(user_id) -> bool:
    """Did they, in the minute that runs now?"""
    key = _minute_key(user_id, time())
    return (_in_cache(lambda cache: cache.get(key), if_down=0) or 0) > MAX_CONNECTIONS_A_MINUTE
