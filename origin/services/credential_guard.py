"""Detection that acts (MIP-2259): read volume per credential, and pausing a credential on a burst.

Two detectors feed one reaction.

- **Read volume.** A sliding one-minute window of calls and response characters per API key,
  connected app (MCP connection) and user, counted for the public API and MCP only. One credential can
  pull about 10 MB of text a minute over MCP (400 calls times 24k characters), and until now nothing
  watched that. Passing a threshold writes `alert.read_volume`, which opens an `OpsAlert` that
  `ops_alert_tick` mails to the operator, like the export and refused-burst alerts.
- **Sustained reading (MIP-2636).** The per-minute numbers above sit over the plan limits, so
  reading AT the limit never reached them. Three more windows per credential and per person (a
  minute, an hour, a day) are judged against thresholds derived from the person's plan, and so are
  the refusals themselves: hitting the daily limit, or being refused by the per-minute limit many
  times in an hour. These **alert only**: they never pause anything, in any mode.
  `SECURITY_READ_PLAN_ALERTS` says who hears of them: `shadow` (default) the operator alone (an
  `OpsAlert`, nothing in the member's security log); `member` also writes the `alert.read_volume`
  row. `manage.py read_alert_counts` reads what they produced.
- **Refused burst.** `security_events.note_forbidden` calls `on_burst` when a credential reaches
  `SECURITY_FORBIDDEN_BURST` refusals in a minute.

**The reaction is a switch**, `CREDENTIAL_AUTOSUSPEND_MODE`:

- `off` (default): nothing is paused. The read-volume alert still fires (it only emails).
- `shadow`: the credential is NOT paused; the alert row says `would_suspend: true`, so the thresholds
  can be tuned against real traffic first.
- `enforce`: the key or connection is paused (`suspended_at`), a `credential.suspended` event is
  written, the owner is emailed (`credential_pause_alert`) and re-enables it in Settings
  (`resume`), which writes `credential.resumed`.

A suspension is reversible and is not a revocation: nothing about the credential is deleted, and a
revoked one is never touched. Only a key or a connected app is paused; a person's own browser session
is not (the sign-in throttles cover it, and `session_read_volume` alerts on what it reads).

Every function here never raises: a detector must not turn a request into a 500. With the throttle
cache down nothing is counted.
"""

from __future__ import annotations

import logging
import time

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from origin.models.common.security_event_models import SecurityAction
from origin.services import throttles

logger = logging.getLogger(__name__)

WINDOW = 60
HOUR = 3600
DAY = 86400
# name -> (window length, how long one alert silences the next)
SUSTAINED = {"minute": (WINDOW, HOUR), "hour": (HOUR, HOUR), "day": (DAY, DAY)}

# The plan row a plan with no per-minute/day number is judged by: Free keys are REST only and
# carry none, Enterprise is unlimited.
_NUMBERS_LIKE = {"free": "core", "enterprise": "max"}

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ENFORCE = "enforce"

PLAN_ALERTS_SHADOW = "shadow"
PLAN_ALERTS_MEMBER = "member"

REASON_READ_VOLUME = "read_volume"
REASON_FORBIDDEN_BURST = "forbidden_burst"


def mode() -> str:
    value = str(getattr(settings, "CREDENTIAL_AUTOSUSPEND_MODE", MODE_OFF) or MODE_OFF).lower()
    return value if value in (MODE_SHADOW, MODE_ENFORCE) else MODE_OFF


def plan_alerts_mode() -> str:
    """Who hears of the alerts under the plan limits (MIP-2636). Anything unknown is `shadow`."""
    value = str(getattr(settings, "SECURITY_READ_PLAN_ALERTS", "") or "").strip().lower()
    return PLAN_ALERTS_MEMBER if value == PLAN_ALERTS_MEMBER else PLAN_ALERTS_SHADOW


def _int(name: str, default: int) -> int:
    try:
        return int(getattr(settings, name, default))
    except (TypeError, ValueError):
        return default


def calls_threshold() -> int:
    return _int("SECURITY_READ_CALLS_PER_MINUTE", 300)


def chars_threshold() -> int:
    return _int("SECURITY_READ_CHARS_PER_MINUTE", 3_000_000)


def user_multiplier() -> int:
    """A person's own limit is this many times a credential's: they may run several."""
    return max(1, _int("SECURITY_READ_USER_MULTIPLIER", 2))


# ── thresholds under the plan limits (MIP-2636) ─────────────────────────


def plan_numbers(user_id) -> tuple[str, int, int]:
    """(tier, calls a minute, calls a day) of the person's plan: the live `TIER_QUOTAS` number,
    else the approved one (a plan with no limit is judged by a comparable plan's)."""
    from origin.services import mcp_tier_limits as limits  # noqa: PLC0415

    tier = limits.plan_for(user_id, limits.ENFORCE).tier
    row = (settings.SEARCH_ENGINE.get("TIER_QUOTAS") or {}).get(tier) or {}
    proposed = limits.MCP_TIER_LIMITS_PROPOSED
    fallback = proposed.get(_NUMBERS_LIKE.get(tier, tier)) or proposed[limits.FALLBACK_TIER]

    def number(key: str) -> int:
        # A `TIER_QUOTAS_JSON` value that is no limit must not switch the detector off.
        value = row.get(key)
        return value if isinstance(value, int) and value > 0 else fallback[key]

    return tier, number(limits.PER_MINUTE), number(limits.PER_DAY)


def _smallest(*values: int) -> int:
    """The smallest of the thresholds that are on (0 or less is off); 0 when none is."""
    on = [v for v in values if v > 0]
    return min(on) if on else 0


def sustained_limits(window: str, plan: tuple[str, int, int], *, person: bool) -> tuple[int, int]:
    """(calls, chars) thresholds of one window; 0 = that one is off.

    A person's own thresholds are `user_multiplier` times a credential's, except the share of the
    daily plan limit, which is already per person. The minute window judges calls only: its
    character threshold is the older `SECURITY_READ_CHARS_PER_MINUTE`."""
    _tier, per_minute, per_day = plan
    factor = user_multiplier() if person else 1
    if window == "minute":
        pct = _int("SECURITY_READ_PLAN_PERCENT_MINUTE", 75)
        share = per_minute * pct // 100 * factor
        return _smallest(share, calls_threshold() * factor), 0
    upper = window.upper()
    share = per_day * _int(f"SECURITY_READ_PLAN_PERCENT_{upper}", 25 if window == "hour" else 60)
    fixed = _int(f"SECURITY_READ_CALLS_PER_{upper}", 5_000 if window == "hour" else 20_000)
    chars = _int(f"SECURITY_READ_CHARS_PER_{upper}", 20_000_000 if window == "hour" else 60_000_000)
    return _smallest(share // 100, fixed * factor), max(0, chars) * factor


# ── the sliding window ──────────────────────────────────────────────────


def _bump(cache, key: str, amount: int) -> None:
    if not cache.add(key, amount, WINDOW * 3):
        cache.incr(key, amount)


def window_total(subject: str, metric: str, *, now: float | None = None) -> int:
    """The estimate for the last minute: this bucket plus the share of the previous one that is
    still inside the window. Read only."""
    now = time.time() if now is None else now
    bucket = int(now // WINDOW)
    cache = throttles.throttle_cache()
    cur = int(cache.get(f"secread:{subject}:{metric}:{bucket}") or 0)
    prev = int(cache.get(f"secread:{subject}:{metric}:{bucket - 1}") or 0)
    carried = 1 - ((now % WINDOW) / WINDOW)
    return cur + int(prev * carried)


def record_read(
    subject: str, calls: int, chars: int, *, now: float | None = None
) -> tuple[int, int]:
    """Add one request to the subject's window and return (calls, chars) for the last minute."""
    now = time.time() if now is None else now
    bucket = int(now // WINDOW)
    cache = throttles.throttle_cache()
    _bump(cache, f"secread:{subject}:calls:{bucket}", calls)
    if chars:
        _bump(cache, f"secread:{subject}:chars:{bucket}", chars)
    return window_total(subject, "calls", now=now), window_total(subject, "chars", now=now)


def _long_key(subject: str, window: str, metric: str, bucket: int) -> str:
    # The minute window is the one above (`record_read`); only hours and days live here.
    return f"secread:{subject}:{window}:{metric}:{bucket}"


def _count(cache, key: str, amount: int, ttl: int) -> int:
    """Add `amount` and return the total. The key almost always exists, so that is one round trip."""
    try:
        return int(cache.incr(key, amount))
    except ValueError:
        if cache.add(key, amount, ttl):
            return amount
        return int(cache.incr(key, amount))


def _add_and_read(
    cache, adds: list[tuple[str, int, int]], reads: list[str]
) -> tuple[list[int], list[int]]:
    """Add each (key, amount, ttl) and return the new totals, and the values of `reads`. On Redis
    this is ONE round trip (a pipeline); another cache backend does it key by key. An amount of 0
    only reads."""
    client = getattr(cache, "client", None)
    if client is None or not hasattr(client, "get_client"):
        found = cache.get_many(reads)
        totals = [
            _count(cache, key, amount, ttl) if amount else int(cache.get(key) or 0)
            for key, amount, ttl in adds
        ]
        return totals, [int(found.get(key) or 0) for key in reads]
    pipe = client.get_client(write=True).pipeline(transaction=False)
    pipe.mget([client.make_key(key) for key in reads])
    for key, amount, ttl in adds:
        if amount:
            # Creates the key with its expiry only when it is new; the add keeps that expiry.
            pipe.set(client.make_key(key), 0, ex=ttl, nx=True)
            pipe.incrby(client.make_key(key), amount)
        else:
            pipe.get(client.make_key(key))
    results = iter(pipe.execute())
    found = [int(value or 0) for value in next(results)]
    totals = []
    for _key, amount, _ttl in adds:
        if amount:
            next(results)  # the SET
        totals.append(int(next(results) or 0))
    return totals, found


def record_windows(
    pairs: list[tuple[str, str]], calls: int, chars: int, *, now: float | None = None
) -> dict[tuple[str, str], tuple[int, int]]:
    """Add one request to each (subject, "hour"/"day") window and return its (calls, chars): the
    same sliding estimate as `window_total`, so a day does not reset at midnight with the plan
    limit. All of it is one round trip to Redis: this runs on every public API read."""
    now = time.time() if now is None else now
    cache = throttles.throttle_cache()
    adds, reads = [], []
    for subject, window in pairs:
        length = SUSTAINED[window][0]
        bucket = int(now // length)
        for metric, amount in (("calls", calls), ("chars", chars)):
            adds.append((_long_key(subject, window, metric, bucket), amount, length * 2 + WINDOW))
            reads.append(_long_key(subject, window, metric, bucket - 1))
    current, previous = _add_and_read(cache, adds, reads)
    totals = {}
    for i, (subject, window) in enumerate(pairs):
        length = SUSTAINED[window][0]
        carried = 1 - (now % length) / length
        calls_now, chars_now = (current[j] + int(previous[j] * carried) for j in (2 * i, 2 * i + 1))
        totals[subject, window] = (calls_now, chars_now)
    return totals


def _breach(subject: str, calls: int, chars: int, factor: int) -> dict | None:
    over_calls = calls >= calls_threshold() * factor
    over_chars = chars >= chars_threshold() * factor
    if not (over_calls or over_chars):
        return None
    return {
        "subject": subject,
        "calls": calls,
        "chars": chars,
        "calls_limit": calls_threshold() * factor,
        "chars_limit": chars_threshold() * factor,
        "window_seconds": WINDOW,
    }


def _once(key: str, seconds: int) -> bool:
    try:
        return bool(throttles.throttle_cache().add(key, 1, seconds))
    except Exception:
        return False


# ── the reaction ────────────────────────────────────────────────────────


def _suspendable(credential) -> bool:
    """A key or connected app that is live and not already paused."""
    if credential is None or not hasattr(credential, "audit_ref"):
        return False
    row = _row(credential)
    return row is not None and row.revoked_at is None and row.suspended_at is None


def _row(credential):
    """The model row behind a credential (an API key is its own row; an OAuth credential wraps a
    connection)."""
    return getattr(credential, "connection", credential)


def suspend(credential, reason: str, *, request=None, detail: dict | None = None) -> bool:
    """Pause the credential. True when it was paused now. Reversible: `resume`."""
    row = _row(credential)
    try:
        with transaction.atomic():
            updated = (
                type(row)
                .objects.filter(pk=row.pk, revoked_at__isnull=True, suspended_at__isnull=True)
                .update(suspended_at=timezone.now(), suspended_reason=reason)
            )
        if not updated:
            return False
        row.suspended_at = timezone.now()
        row.suspended_reason = reason
    except Exception:
        logger.exception("credential suspend failed")
        return False
    _write_event(
        SecurityAction.CREDENTIAL_SUSPENDED,
        credential,
        request,
        {"reason": reason, **(detail or {})},
    )
    logger.warning(
        "security.alert action=%s %s reason=%s",
        SecurityAction.CREDENTIAL_SUSPENDED,
        credential.audit_ref(),
        reason,
    )
    return True


def resume(row, *, request=None, actor=None) -> bool:
    """Re-enable a paused key or connection (the owner's action). True if it was paused."""
    updated = (
        type(row)
        .objects.filter(pk=row.pk, suspended_at__isnull=False)
        .update(suspended_at=None, suspended_reason="")
    )
    if not updated:
        return False
    row.suspended_at = None
    row.suspended_reason = ""
    _write_event(SecurityAction.CREDENTIAL_RESUMED, row, request, {}, actor=actor)
    # A fresh start: the window that tripped it must not trip it again at once.
    try:
        _clear_window(row)
    except Exception:
        pass
    return True


def _clear_window(row) -> None:
    ref = _ref(row)
    cache = throttles.throttle_cache()
    now = time.time()
    bucket = int(now // WINDOW)
    keys = [f"secread:{ref}:{m}:{b}" for m in ("calls", "chars") for b in (bucket, bucket - 1)]
    for window in ("hour", "day"):
        b = int(now // SUSTAINED[window][0])
        keys += [_long_key(ref, window, m, i) for m in ("calls", "chars") for i in (b, b - 1)]
    cache.delete_many(keys)


def _ref(row) -> str:
    if hasattr(row, "audit_ref"):
        return row.audit_ref()
    return f"oauth:{row.id}"


def _write_event(action, credential, request, metadata, *, actor=None) -> None:
    from origin.services.security_events import record_security_event  # noqa: PLC0415

    row = _row(credential)
    oauth = getattr(credential, "kind", "api_key") != "api_key" or not hasattr(row, "key_hash")
    team_id = getattr(row, "team_id", None) if not oauth else getattr(row, "default_team_id", None)
    label = getattr(credential, "label", "") or getattr(row, "name", "") or ""
    record_security_event(
        action,
        request=request,
        actor=actor or row.user,
        api_key=row if not oauth else None,
        team_id=team_id,
        target_type="mcp_connection" if oauth else "api_key",
        target_id=row.id,
        target_label=label[:254],
        metadata={"credential": "oauth" if oauth else "api_key", **metadata},
    )


def _alert_read_volume(
    credential_or_user_ref: str, breach: dict, request, would_suspend: bool
) -> None:
    from origin.services.security_events import record_security_event  # noqa: PLC0415

    logger.warning(
        "security.alert action=%s %s calls=%s chars=%s window_seconds=%s",
        SecurityAction.ALERT_READ_VOLUME,
        credential_or_user_ref,
        breach["calls"],
        breach["chars"],
        WINDOW,
    )
    record_security_event(
        SecurityAction.ALERT_READ_VOLUME,
        request=request,
        metadata={
            "caller": credential_or_user_ref,
            "calls": breach["calls"],
            "chars": breach["chars"],
            "calls_limit": breach["calls_limit"],
            "chars_limit": breach["chars_limit"],
            "window_seconds": WINDOW,
            "mode": mode(),
            "would_suspend": would_suspend,
            "path": getattr(request, "path", ""),
        },
    )


def _plan_alert(request, metadata: dict) -> None:
    """An alert under the plan limits (MIP-2636). In `shadow` the operator alone is told: no row in
    the member's security log. Either way nothing is paused."""
    from origin.services import security_events  # noqa: PLC0415

    to_member = plan_alerts_mode() == PLAN_ALERTS_MEMBER
    logger.warning(
        "%s action=%s %s %s",
        "security.alert" if to_member else "security.shadow",
        SecurityAction.ALERT_READ_VOLUME,
        metadata["caller"],
        " ".join(
            f"{k}={metadata[k]}"
            for k in ("window", "reason", "tier", "calls", "chars", "limit_refusals")
            if k in metadata
        ),
    )
    metadata = {
        **metadata,
        "mode": mode(),
        "would_suspend": False,
        "path": getattr(request, "path", ""),
    }
    tell = (
        security_events.record_security_event if to_member else security_events.page_operator_only
    )
    tell(SecurityAction.ALERT_READ_VOLUME, request=request, metadata=metadata)


# ── entry points ────────────────────────────────────────────────────────


def note_read(request, credential, chars: int) -> None:
    """Count one successful read by a key or connected app, for the credential and for its user.
    Alert on a breach; in `enforce` mode, pause the credential. Never raises."""
    try:
        subject = credential.audit_ref()
        calls, total = record_read(subject, 1, chars)
        breach = _breach(subject, calls, total, 1)
        user = getattr(credential, "user", None)
        user_breach = None
        if user is not None and getattr(user, "pk", None):
            u_subject = f"user:{user.pk}"
            u_calls, u_chars = record_read(u_subject, 1, chars)
            user_breach = _breach(u_subject, u_calls, u_chars, user_multiplier())
        if breach and _once(f"secreadalert:{subject}", WINDOW * 5):
            would = _suspendable(credential)
            _alert_read_volume(subject, breach, request, would and mode() != MODE_OFF)
            if would and mode() == MODE_ENFORCE:
                suspend(
                    credential,
                    REASON_READ_VOLUME,
                    request=request,
                    detail={
                        "calls": breach["calls"],
                        "chars": breach["chars"],
                    },
                )
        if user_breach and _once(f"secreadalert:{user_breach['subject']}", WINDOW * 5):
            _alert_read_volume(user_breach["subject"], user_breach, request, False)
        _note_sustained(
            request,
            subject,
            user,
            chars,
            minute_calls=calls,
            minute_user_calls=u_calls if user is not None else 0,
            minute_alerted=bool(breach or user_breach),
        )
    except Exception:
        logger.exception("security.read_volume count failed")


def _note_sustained(
    request,
    subject: str,
    user,
    chars: int,
    *,
    minute_calls: int,
    minute_user_calls: int,
    minute_alerted: bool,
) -> None:
    """Judge the minute, hour and day windows against the thresholds under the plan (MIP-2636).
    Alert only. One alert per subject and window until it is quiet again (an hour, or a day for
    the day window); the person's total is not repeated when one of their credentials already
    said the same."""
    user_id = getattr(user, "pk", None)
    if user_id is None:
        return
    plan = plan_numbers(user_id)
    subjects = [(subject, False), (f"user:{user_id}", True)]
    long = record_windows(
        [(who, window) for window in ("hour", "day") for who, _person in subjects], 1, chars
    )
    for window, (length, quiet) in SUSTAINED.items():
        said = False
        for who, person in subjects:
            if window == "minute":
                calls, total = (minute_user_calls if person else minute_calls), 0
            else:
                calls, total = long[who, window]
            calls_limit, chars_limit = sustained_limits(window, plan, person=person)
            over = (calls_limit and calls >= calls_limit) or (chars_limit and total >= chars_limit)
            if not over or not _once(f"secreadsus:{who}:{window}", quiet):
                continue
            if said or (window == "minute" and minute_alerted):
                continue  # the same reading, already alerted
            said = True
            _plan_alert(
                request,
                {
                    "caller": who,
                    "calls": calls,
                    "chars": total,
                    "calls_limit": calls_limit,
                    "chars_limit": chars_limit,
                    "window_seconds": length,
                    "window": window,
                    "tier": plan[0],
                },
            )


def note_limit_refusal(request, credential, category: str | None) -> None:
    """A key or app was answered 429. Hitting the daily plan limit alerts (once a day); so do
    `SECURITY_READ_REFUSALS_PER_HOUR` refusals within an hour (once an hour). A refused call is
    not run and not counted as a read, so nothing else notices a client that keeps hammering.
    Alert only. Never raises."""
    try:
        from origin.services import mcp_tier_limits as limits  # noqa: PLC0415

        subject = credential.audit_ref()
        if category == limits.CATEGORY[limits.PER_DAY]:
            if _once(f"secreadsus:{subject}:daily_limit", DAY):
                _alert_limit(request, subject, "daily_limit", 1, DAY)
            return
        threshold = _int("SECURITY_READ_REFUSALS_PER_HOUR", 30)
        counter = (f"{subject}:refused", "hour")
        refused, _chars = record_windows([counter], 1, 0)[counter]
        if threshold > 0 and refused >= threshold:
            if _once(f"secreadsus:{subject}:minute_limit", HOUR):
                _alert_limit(request, subject, "minute_limit", refused, HOUR)
    except Exception:
        logger.exception("security.limit_refusal count failed")


def _alert_limit(request, subject: str, reason: str, refused: int, window: int) -> None:
    _plan_alert(
        request,
        {"caller": subject, "reason": reason, "limit_refusals": refused, "window_seconds": window},
    )


def on_burst(credential, request, refused: int) -> None:
    """A credential reached the refused-request threshold: pause it when the switch is `enforce`.
    A burst is already alerted by the caller. Never raises."""
    try:
        if credential is None or mode() == MODE_OFF or not _suspendable(credential):
            return
        if mode() == MODE_SHADOW:
            logger.warning(
                "security.shadow would suspend %s reason=%s refused=%s",
                credential.audit_ref(),
                REASON_FORBIDDEN_BURST,
                refused,
            )
            return
        suspend(credential, REASON_FORBIDDEN_BURST, request=request, detail={"refused": refused})
    except Exception:
        logger.exception("security.burst suspend failed")


# ── middleware ──────────────────────────────────────────────────────────

_PUBLIC_PREFIX = "/api/public/"


def _refusal_category(response) -> str | None:
    """The plan limit a 429 names (`limit_gate.admit_response`), if it names one."""
    try:
        return response.data["error"]["data"]["category"]
    except Exception:  # noqa: BLE001 - a throttle's 429 has no category
        return None


def _size(response) -> int:
    if not getattr(response, "streaming", False):
        return len(response.content)
    length = response.get("Content-Length", "")
    return int(length) if length.isdecimal() else 0


class ReadVolumeMiddleware:
    """Counts what a key or connected app reads: every successful GET of the public API, and every
    MCP request. The size is the response body's length in characters' worth of bytes; a streamed
    response has none and counts as a call only. A 429 is not a read; it is counted apart
    (`note_limit_refusal`). Every other successful answer to a signed-in person is counted by
    `session_read_volume`."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        try:
            if request.path.startswith(_PUBLIC_PREFIX) and response.status_code == 429:
                from origin.views.public.credentials import credential_of  # noqa: PLC0415

                credential = credential_of(request)
                if credential is not None:
                    note_limit_refusal(request, credential, _refusal_category(response))
            elif request.path.startswith(_PUBLIC_PREFIX) and 200 <= response.status_code < 300:
                from origin.services.security_events import _on_mcp  # noqa: PLC0415
                from origin.views.public.credentials import credential_of  # noqa: PLC0415

                is_read = request.method in ("GET", "HEAD") or (
                    request.method == "POST" and _on_mcp(request.path.rstrip("/"))
                )
                credential = credential_of(request) if is_read else None
                if credential is not None:
                    size = 0 if getattr(response, "streaming", False) else len(response.content)
                    note_read(request, credential, size)
            elif 200 <= response.status_code < 300:
                from origin.services import session_read_volume  # noqa: PLC0415

                session_read_volume.note(request, _size(response))
        except Exception:
            logger.exception("security.read_volume middleware failed")
        return response
