"""How much a signed-in person's own apps read (web, desktop, phone), and an alert when it is far
out of the ordinary (MIP-3813).

`credential_guard` watches API keys and connected apps. This is the same sliding hour and day for
everything else a person's session is answered, protected files under `/media/` included: calls
and response size, of the person, whatever the browser or device. An alert goes to the operator
alone; nothing is refused or paused, and the person sees nothing. The size is the answer's full
length, also when a transfer stops early or the request was a HEAD.

It runs on every request of the app, so a process adds up what one person reads and writes it to
Redis every `FLUSH_SECONDS`, in one round trip. With the cache down nothing is counted. The numbers
are high on purpose until the real peaks are known: each `security.session_volume` log line says
which step a person passed in an hour, once.
"""

from __future__ import annotations

import logging
import threading
import time

from django.conf import settings

from origin.models.common.security_event_models import SecurityAction
from origin.services import credential_guard

logger = logging.getLogger(__name__)

FLUSH_SECONDS = 5
MB = 1_000_000
STEPS_MB = (800, 400, 200, 100, 50)

_lock = threading.Lock()
_waiting: dict[str, list] = {}  # user id -> [since, calls, bytes], not yet in Redis


def limits(window: str) -> tuple[int, int]:
    """(calls, bytes) in one hour or day from which the operator is told; 0 is off."""
    upper = window.upper()
    calls = getattr(settings, f"SECURITY_SESSION_CALLS_PER_{upper}")
    return calls, getattr(settings, f"SECURITY_SESSION_MB_PER_{upper}") * MB


def note(request, size: int) -> None:
    """One answered request of a signed-in person. Never raises."""
    try:
        user_id = getattr(getattr(request, "user", None), "pk", None)
        if user_id is None:
            return
        now = time.monotonic()
        with _lock:
            row = _waiting.setdefault(str(user_id), [now, 0, 0])
            row[1] += 1
            row[2] += size
            if now - row[0] < FLUSH_SECONDS:
                return
            del _waiting[str(user_id)]
        _judge(request, str(user_id), row[1], row[2])
    except Exception:
        logger.exception("security.session_volume count failed")


def _judge(request, user_id: str, calls: int, size: int) -> None:
    who = f"session:{user_id}"
    totals = credential_guard.record_windows([(who, "hour"), (who, "day")], calls, size)
    hour_calls, hour_size = totals[who, "hour"]
    step = next((mb for mb in STEPS_MB if hour_size >= mb * MB), None)
    if step and credential_guard._once(f"secsession:{who}:{step}", 3600):
        logger.info(
            "security.session_volume user=%s mb_over=%s calls=%s",
            user_id,
            step,
            hour_calls,
        )
    for window, (length, quiet) in credential_guard.SUSTAINED.items():
        if (who, window) not in totals:
            continue
        calls, size = totals[who, window]
        max_calls, max_size = limits(window)
        if not ((max_calls and calls >= max_calls) or (max_size and size >= max_size)):
            continue
        if credential_guard._once(f"secsession:{who}:{window}", quiet):
            _tell(request, window, length, calls, size)


def _tell(request, window: str, length: int, calls: int, size: int) -> None:
    from origin.services import security_events  # noqa: PLC0415 - it imports this chain

    logger.warning(
        "security.alert action=%s session window=%s calls=%s mb=%s",
        SecurityAction.ALERT_READ_VOLUME,
        window,
        calls,
        size // MB,
    )
    security_events.page_operator_only(
        SecurityAction.ALERT_READ_VOLUME,
        request=request,
        metadata={
            "session": True,
            "window": window,
            "window_seconds": length,
            "calls": calls,
            "mb": size // MB,
            "path": _path(request),
        },
    )


def _path(request) -> str:
    """The address for the alert. A stored file's own name is not part of it."""
    path = getattr(request, "path", "")
    return settings.MEDIA_URL if path.startswith(settings.MEDIA_URL) else path
