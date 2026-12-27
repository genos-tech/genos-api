"""Rate limits, and what a limit does when it can't count (MIP-724).

Three things the stock DRF throttles got wrong here:

**They failed open, invisibly.** The default cache is django-redis with
`IGNORE_EXCEPTIONS`, so with Redis down `cache.get` returned the default —
an empty history — and every request was allowed. For most limits that is
the right trade (a cache outage shouldn't take the whole app down with
it), but for sign-in and password reset it meant guessing was unlimited
for exactly as long as Redis was down. Every throttle here reads the
`throttle` cache alias instead: the same Redis *without*
`IGNORE_EXCEPTIONS`, so the error reaches the throttle, which decides —
`fail_closed = True` (the auth throttles) refuses with a 429, anything
else allows and logs that it did. With no `throttle` alias configured
(the test settings) they read `default`, as before.

**A 429 was silent.** DRF returns it and logs nothing, so a scrape being
held off and a real user being wrongly limited looked the same. Every
denial here logs one `throttle.denied` line and bumps a per-scope,
per-hour counter (`denied_count`, `manage.py throttle_denials`).

**A sliding window costs O(limit).** `SimpleRateThrottle` keeps every
request's timestamp in one cached list and rewrites the whole list on
each request. That is fine at sign-in's 20/min; at a per-user default of
thousands an hour it is ~100 KB to and from Redis on every API call. The
per-user limits (`WindowRateThrottle`) count in fixed windows instead —
one `INCR` per request — at the cost of allowing up to twice the rate
across a window boundary, which for a backstop limit is fine.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import time

from django.core.cache import InvalidCacheBackendError, caches
from django.core.exceptions import ImproperlyConfigured
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError
from rest_framework.settings import api_settings
from rest_framework.throttling import AnonRateThrottle, BaseThrottle

from apis.log_redaction import ip_marker

logger = logging.getLogger(__name__)

THROTTLE_CACHE = "throttle"

# What a cache that can't be reached raises. With IGNORE_EXCEPTIONS off (the
# `throttle` alias) django-redis re-raises the redis-py error itself
# (ConnectionError, TimeoutError: both RedisError, neither an OSError), not its
# own ConnectionInterrupted wrapper, which only some of its paths let through.
# A bare socket error is an OSError. `CacheDown` (below) is the breaker.
CACHE_ERRORS: tuple[type[Exception], ...] = (RedisError, ConnectionInterrupted, OSError)

# Every scope a throttle here has been declared with, for the
# `throttle_denials` command to list.
SCOPES: set[str] = set()

# Denial counts are kept two days, so yesterday is there to compare with.
_COUNT_TTL = 2 * 24 * 3600

# After a cache error, this process stops asking the cache for this long
# and goes straight to the fail-open/closed answer. Every request passes
# two throttles, so without it a Redis that hangs rather than refuses
# would add two connect timeouts to every request in the app.
_BREAKER_SECONDS = 5.0
_down_until = 0.0


class CacheDown(Exception):
    """The breaker is open: don't try the cache."""


CACHE_ERRORS += (CacheDown,)


def throttle_cache(*, breaker: bool = True):
    """The cache throttles count in. `breaker=False` for the fail-closed
    ones: they guard low-traffic endpoints, so they can afford to try
    every time, and one blip elsewhere must not lock everyone out of
    sign-in for the breaker's whole window."""
    if breaker and time.monotonic() < _down_until:
        raise CacheDown
    try:
        return caches[THROTTLE_CACHE]
    except InvalidCacheBackendError:
        return caches["default"]


def _trip_breaker() -> None:
    global _down_until
    _down_until = time.monotonic() + _BREAKER_SECONDS


def _count_key(scope: str, hour: int) -> str:
    return f"throttle_denied:{scope}:{hour}"


def denied_count(scope: str, hour: int | None = None) -> int:
    """429s served for `scope` in epoch-hour `hour` (default: this hour).
    Best effort — read from the default cache, so 0 with Redis down."""
    hour = int(time.time() // 3600) if hour is None else hour
    try:
        return int(caches["default"].get(_count_key(scope, hour)) or 0)
    except Exception:
        return 0


def _record_denial(scope: str, request, who: str) -> None:
    logger.warning(
        "throttle.denied scope=%s %s method=%s path=%s",
        scope,
        who,
        request.method,
        request.path,
    )
    key = _count_key(scope, int(time.time() // 3600))
    try:
        cache = caches["default"]
        if not cache.add(key, 1, _COUNT_TTL):
            cache.incr(key)
    except Exception:
        # The count is a convenience; the line above is the record.
        pass


def _who(throttle, request) -> str:
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated:
        return f"user={user.pk}"
    # A keyed marker, not the address: Railway keeps this line and the address
    # is personal data (MIP-1788). It still tells one caller from another.
    return f"client={ip_marker(throttle.get_ident(request))}"


def _cache_down(throttle, request, exc) -> bool:
    if not isinstance(exc, CacheDown):
        _trip_breaker()
    throttle._cache_was_down = True
    if throttle.fail_closed:
        logger.error(
            "throttle.cache_unavailable scope=%s action=refuse %s path=%s",
            throttle.scope,
            _who(throttle, request),
            request.path,
            exc_info=not isinstance(exc, CacheDown),
        )
        return False
    logger.warning(
        "throttle.cache_unavailable scope=%s action=allow path=%s",
        throttle.scope,
        request.path,
        exc_info=not isinstance(exc, CacheDown),
    )
    return True


# ── Sliding window, for the small per-IP limits ───────────────────────────


def address_bucket(address: str | None) -> str:
    """The key an address counts under in a per-address limit. IPv6 counts by its /64: one
    subscriber holds a whole /64 and could otherwise start a fresh count for every request."""
    try:
        parsed = ipaddress.ip_address((address or "").strip())
    except ValueError:
        return "unknown"
    if parsed.version == 6 and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    if parsed.version == 6:
        return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
    return str(parsed)


def address_key(throttle, request) -> str:
    """The key of a per-address limit, also for a caller who is signed in: DRF's own does not count
    those, and any account at all, a demo's too, would switch the limit off."""
    return throttle.cache_format % {"scope": throttle.scope, "ident": throttle.get_ident(request)}


class RecordedThrottleMixin:
    """For a `SimpleRateThrottle`: read the `throttle` cache, record each
    denial, and on a cache error refuse if `fail_closed` else allow.
    List it before the DRF base."""

    fail_closed = False

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if getattr(cls, "scope", None):
            SCOPES.add(cls.scope)

    @property
    def cache(self):
        return throttle_cache(breaker=not self.fail_closed)

    def get_ident(self, request):
        return address_bucket(super().get_ident(request))

    def allow_request(self, request, view):
        self._cache_was_down = False
        try:
            allowed = super().allow_request(request, view)
        except CACHE_ERRORS as exc:
            return self.on_cache_down(request, exc)
        if not allowed:
            _record_denial(self.scope, request, _who(self, request))
        return allowed

    def on_cache_down(self, request, exc) -> bool:
        """The answer when the counter store is unreachable: `fail_closed` refuses, else allows.
        A subclass may count somewhere else instead (the public API counts in this process)."""
        return _cache_down(self, request, exc)

    def wait(self):
        # Nothing was read, so there is no history to compute a wait from.
        if self._cache_was_down:
            return 60
        return super().wait()


class AuthThrottle(RecordedThrottleMixin, AnonRateThrottle):
    """Per-IP limit on a sign-in, sign-up or reset endpoint. A security
    control, so with the cache down it refuses rather than allows: a few
    minutes of "try again shortly" on sign-in beats unlimited guessing."""

    fail_closed = True

    def get_cache_key(self, request, view):
        return address_key(self, request)


# ── Fixed window, for the per-user limits ─────────────────────────────────


_PERIODS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_rate(rate: str) -> tuple[int, int]:
    """`"600/min"` → `(600, 60)`. Spelled as DRF spells rates: only the
    period's first letter counts."""
    num, period = rate.split("/")
    return int(num), _PERIODS[period.strip()[0]]


def _count(cache, key: str, cost: int, duration: int) -> int:
    """Add `cost` to the window `key` and return its count."""
    # The key almost always exists (every request but the first of a window), so ask for the INCR
    # first: one Redis round trip, not the add-then-incr pair this used to cost on every request
    # (MIP-2727: two throttles on every request, two trips each).
    try:
        return cache.incr(key, cost)
    except ValueError:
        pass  # no such key: the first request of this window
    # A second past the window so a request at its last instant
    # can't find the key gone before its own INCR lands.
    if cache.add(key, cost, duration + 1):
        return cost
    try:
        return cache.incr(key, cost)
    except ValueError:
        # Expired between the add and the incr: this is the first
        # request of what's left of the window.
        cache.set(key, cost, duration + 1)
        return cost


def count_use(scope: str, who: str, rate: str) -> int:
    """How many times over `rate` this use of `scope` by `who` is: 0 or less is within it. For a
    limit that a view checks itself, after its throttles have let the request in. Counts as spent
    while the cache is down, like the other limits on what a stranger can start."""
    allowed, duration = parse_rate(rate)
    try:
        key = f"throttle:{scope}:{who}:{int(time.time() // duration)}"
        return _count(throttle_cache(breaker=False), key, 1, duration) - allowed
    except CACHE_ERRORS:
        logger.warning("throttle.cache_unavailable scope=%s action=refuse", scope)
        return 2


class WindowRateThrottle(BaseThrottle):
    """Per-user count in fixed windows; anonymous requests pass (they are
    the per-IP throttles' job). Fail open unless `fail_closed`.

    `rate` on the class wins; otherwise `DEFAULT_THROTTLE_RATES[scope]`,
    so a rate can be tuned in production with a variable, not a deploy.
    `methods`, when set, limits which requests count — an endpoint polled
    with GET while a POST starts the expensive work throttles the POST.
    `cost(request)` is how much of the budget a request uses; override it
    where one request can do a variable amount of the expensive thing. A
    refused request still spends its cost, so a script that keeps trying
    stays refused until the window turns over.
    """

    scope: str = ""
    rate: str | None = None
    methods: frozenset[str] | None = None
    fail_closed = False

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if cls.scope:
            SCOPES.add(cls.scope)

    def __init__(self):
        rate = self.rate or api_settings.DEFAULT_THROTTLE_RATES.get(self.scope)
        if not rate:
            raise ImproperlyConfigured(f"No throttle rate for scope {self.scope!r}")
        self.num_requests, self.duration = parse_rate(rate)
        self._wait = None
        self._cache_was_down = False

    @property
    def cache(self):
        return throttle_cache(breaker=not self.fail_closed)

    def allow_request(self, request, view):
        if self.methods is not None and request.method not in self.methods:
            return True
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return True
        now = time.time()
        window = int(now // self.duration)
        key = self._key(user, window)
        self._cache_was_down = False
        # Already counted by `count_ahead`: use that count, once, instead of counting again.
        counted = getattr(request, _COUNTED_AHEAD, None)
        count = counted.pop(key, None) if isinstance(counted, dict) else None
        if count is None:
            try:
                count = self._hit(key, max(1, self.cost(request)))
            except CACHE_ERRORS as exc:
                return _cache_down(self, request, exc)
        if count <= self.num_requests:
            return True
        self._wait = (window + 1) * self.duration - now
        _record_denial(self.scope, request, f"user={user.pk}")
        return False

    def cost(self, request) -> int:
        return 1

    def _key(self, user, window: int) -> str:
        return f"throttle:{self.scope}:{user.pk}:{window}"

    def _hit(self, key, cost: int) -> int:
        return _count(self.cache, key, cost, self.duration)

    def wait(self):
        if self._cache_was_down:
            return 60
        return self._wait


# ── Several GETs counted at once (the bootstrap) ──────────────────────────


_COUNTED_AHEAD = "_throttle_counted_ahead"


def count_ahead(user, requests_and_throttles) -> None:
    """Count several GETs of one user in one cache call per limit, not one per GET.

    Takes `(request, throttles)` pairs, in the order the requests will run, and leaves on each
    request the count it would have read had they been counted one by one, so the same ones are
    refused. `WindowRateThrottle.allow_request` uses it. Whatever is not counted here (another
    kind of throttle, a request cost of its own, the cache down, a window that turns over before
    the request runs) is counted by the request itself, as always.
    """
    now = time.time()
    waiting: dict[str, tuple[WindowRateThrottle, list]] = {}
    for request, throttles in requests_and_throttles:
        for throttle in throttles:
            if not isinstance(throttle, WindowRateThrottle):
                continue
            kind = type(throttle)
            if (
                kind.allow_request is not WindowRateThrottle.allow_request
                or kind.cost is not WindowRateThrottle.cost
                or throttle.fail_closed
                or (throttle.methods is not None and "GET" not in throttle.methods)
            ):
                continue
            key = throttle._key(user, int(now // throttle.duration))
            waiting.setdefault(key, (throttle, []))[1].append(request)
    for key, (throttle, requests) in waiting.items():
        try:
            last = throttle._hit(key, len(requests))
        except CACHE_ERRORS as exc:
            if not isinstance(exc, CacheDown):
                _trip_breaker()
            return
        for count, request in enumerate(requests, start=last - len(requests) + 1):
            request.__dict__.setdefault(_COUNTED_AHEAD, {})[key] = count


# ── The default for every view ────────────────────────────────────────────
#
# REST_FRAMEWORK["DEFAULT_THROTTLE_CLASSES"], so these apply to every view
# that doesn't name its own `throttle_classes`. Generous on purpose: what
# they stop is a script, never a person. One page boot is ~30 calls; a
# sockets reconnect replays missed messages with two calls per channel
# for up to 200 channels, all on the user's own token; the collab server
# re-checks every open note once a minute on it too. The burst limit sits
# well above two reconnects in a minute.


class UserBurstThrottle(WindowRateThrottle):
    scope = "user_burst"


class UserSustainedThrottle(WindowRateThrottle):
    scope = "user_sustained"


DEFAULTS = [UserBurstThrottle, UserSustainedThrottle]


def with_defaults(*extra):
    """`throttle_classes` for a view with its own scope. Naming
    `throttle_classes` replaces the defaults, so this puts them back."""
    return [*extra, *DEFAULTS]


# ── Tighter scopes for the expensive endpoints ────────────────────────────


class SearchThrottle(WindowRateThrottle):
    """An OpenSearch query (and an embedding) per call."""

    scope = "search"


class AgentThrottle(WindowRateThrottle):
    """An LLM call — or a whole agent run — per request. The monthly
    quota caps spend; this caps the rate, which a quota can't see."""

    scope = "agent"
    methods = frozenset({"POST"})


class AgentUndoThrottle(WindowRateThrottle):
    """A person's click on Undo (`POST .../runs/<run>/steps/<step>/undo/`): a few
    writes to the workspace and no LLM call. Its own scope, so it neither spends
    the `agent` budget (which is for model calls) nor waits on it, while still
    bounding a script that presses it in a loop."""

    scope = "agent_undo"


class SummaryThrottle(WindowRateThrottle):
    """The thread/note summary panels. An LLM call on a cache miss, and
    each open panel re-asks every 30 s to spot a changed fingerprint —
    hence its own scope, so a few open panels can't use up `agent`."""

    scope = "agent_summary"


class ExportThrottle(WindowRateThrottle):
    """A full account export: every row the user can see, serialised."""

    scope = "export"


class TaskExportThrottle(WindowRateThrottle):
    """A project's tasks as CSV (MIP-2743). Its own budget: exporting a few projects
    must not use up the account export's."""

    scope = "task_export"


class AutomationDryRunThrottle(WindowRateThrottle):
    """One call reads up to a couple of thousand tasks of a project (MIP-2498)."""

    scope = "automation_dry_run"


class InviteThrottle(WindowRateThrottle):
    """Each address in an invite is an email sent to someone the caller
    chose, so the budget is in addresses, not requests — 30 requests an
    hour would still have been 30 × however many addresses fit in one."""

    scope = "invite"
    methods = frozenset({"POST"})

    def cost(self, request) -> int:
        emails = request.data.get("emails") if hasattr(request.data, "get") else None
        if not isinstance(emails, list):
            return 1
        return len({str(e).strip().lower() for e in emails if e})


class BatchReadThrottle(WindowRateThrottle):
    """Endpoints that take a list of ids and answer for every one."""

    scope = "batch_read"


class TitleHintThrottle(WindowRateThrottle):
    """`POST /api/v2/task/titleHint/`: one call each time somebody stops typing in the title of a
    new task (MIP-4098). A title takes a few; over the limit the hint just does not come. The rate
    is here for the reason `ClientPerfThrottle` gives."""

    scope = "title_hint"
    rate = "60/min"


class ChangeFeedThrottle(WindowRateThrottle):
    """`GET /api/v2/changes/`, the "what changed?" poll (MIP-970).

    One call per open tab every 30-60 s, plus a burst when a window regains
    focus, so a person with five tabs is well under 20 a minute. It costs a few
    indexed reads and no joins, which is why the ceiling can sit this high
    without being the thing that lets a script hurt the database.

    The rate sits on the class, still tunable with `THROTTLE_CHANGE_FEED`,
    rather than in `DEFAULT_THROTTLE_RATES`: any edit to `apis/settings.py`
    starts the Vertex-billed agent evals on a PR (`agent-evals.yml`)."""

    scope = "change_feed"
    rate = os.environ.get("THROTTLE_CHANGE_FEED", "120/min")


class HuddleJoinThrottle(WindowRateThrottle):
    """`POST /channels/{id}/huddle/join/`: each one is a call to LiveKit. A person joins once and
    again after a lost connection. Tunable with `THROTTLE_HUDDLE_JOIN`."""

    scope = "huddle_join"
    rate = os.environ.get("THROTTLE_HUDDLE_JOIN", "20/min")
    methods = frozenset({"POST"})


class HuddleRingThrottle(WindowRateThrottle):
    """`POST /huddles/{id}/ring/`: each one can ring somebody's devices. Tunable with
    `THROTTLE_HUDDLE_RING`."""

    scope = "huddle_ring"
    rate = os.environ.get("THROTTLE_HUDDLE_RING", "20/min")
    methods = frozenset({"POST"})


class ClientPerfThrottle(WindowRateThrottle):
    """The browser's interaction timings (`POST /api/v2/client-perf/`).
    Each batch is a few log lines, so this caps what a script can write
    into the logs under a real user's name, not what a person does.

    The rate sits on the class (as the page-title and auth throttles' do),
    still tunable with `THROTTLE_CLIENT_PERF`, rather than in
    `DEFAULT_THROTTLE_RATES`: any edit to `apis/settings.py` starts the
    Vertex-billed agent evals on a PR (`agent-evals.yml`), and this rate
    cannot move them."""

    scope = "client_perf"
    rate = os.environ.get("THROTTLE_CLIENT_PERF", "30/min")
