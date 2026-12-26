"""Per-user date-boundary math.

`settings.TIME_ZONE` is UTC and stays UTC — that is correct for *storage*.
What was wrong is that every "today" in the codebase was also UTC, so for a
user in Tokyo (UTC+9) the server's idea of today was a day behind for nine
hours out of every twenty-four. Ask Spotlight "what's due today" at 9am JST
and it answered for yesterday.

This module is the one place that decides which calendar day a moment falls
in for a given user. Call `user_today(user)` instead of
`timezone.now().date()` / `timezone.localdate()` / `date.today()` anywhere the
answer is scoped to one person.

WHEN NOT TO USE IT — the distinction is whose day it is:

  * **Personal scope** — "my tasks due today", "my todo groups", a digest
    addressed to one person. The viewer's day. Use this module.
  * **Shared scope** — a sprint's day count, a team velocity bucket, served
    from a REST endpoint. Two users in different zones must not get
    different bytes for the same team resource, and if the response is
    cached under a user-agnostic key the second reader gets the first
    reader's day. Leave those on server time.
  * **Agent tools are personal scope even when the DATA is team-wide.** A
    tool result is composed into one person's answer to one question and is
    never cached across users, so "today" there is always the asking user's
    today — `get_team_task_summary` included. The shared-scope caution above
    is about serialized shared RESOURCES, not about whose data is being
    summarised.
  * **Quota / billing windows** (`search_engine/quota.py`) — MUST stay on a
    fixed zone. A per-user daily window is resettable by changing your
    timezone, i.e. free quota on demand.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones

from django.conf import settings
from django.utils import timezone

from origin.services import read_scope

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _known_zones() -> frozenset[str]:
    """The IANA names this Python/tzdata knows, read once per process.

    `available_timezones()` walks the tzdata directory tree and opens every file in it, about
    30 ms locally and more on a container's overlay disk, and allocates ~600 strings each time.
    A briefing resolves the member's zone five times, so `get_my_briefing` spent about a
    quarter of its CPU here (MIP-2092). The installed tzdata does not change under a running
    process."""
    return frozenset(available_timezones())


def is_valid_timezone(name: str | None) -> bool:
    """Is `name` an IANA zone this Python/tzdata knows about?"""
    if not name or not isinstance(name, str):
        return False
    return name in _known_zones()


def resolve_zone(name: str | None) -> ZoneInfo:
    """A `ZoneInfo` for `name`, falling back to `settings.TIME_ZONE`.

    Never raises. An unknown or missing name is normal — most rows are NULL
    until the client reports one — so this is a fallback, not an error path.
    """
    if is_valid_timezone(name):
        try:
            return ZoneInfo(name)  # type: ignore[arg-type]
        except Exception:  # pragma: no cover - defensive; validated above
            logger.warning("[user_time] ZoneInfo(%r) failed; falling back", name)
    return ZoneInfo(settings.TIME_ZONE)


def reported_zone(user) -> str | None:
    """The zone to write a time in, in a text the server composes for `user`: the one their browser
    reported (`timezone`), which is what stamps their messages, else the one they picked in their
    profile. None when neither is known."""
    return next((z for z in (user.timezone, user.current_location) if is_valid_timezone(z)), None)


def stamp_for(user, moment: datetime) -> tuple[str, str]:
    """`(YYYY-MM-DD HH:MM, zone)` of `moment` in `reported_zone(user)`, else in UTC."""
    zone = reported_zone(user) or "UTC"
    return moment.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M"), zone


def user_zone(user) -> ZoneInfo:
    """The zone to interpret dates in for `user`.

    Accepts anything with a `.timezone` attribute, plus `None` (anonymous /
    system paths), so callers don't need their own guard.
    """
    return resolve_zone(getattr(user, "timezone", None))


def zone_for_user_id(user_id) -> ZoneInfo:
    """Like `user_zone`, but from a user id rather than a loaded row.

    For callers that only hold an id — the agent tools receive
    `ToolContext.user_id`, never a `CustomUser`. One narrow indexed lookup
    of a single column, which is nothing next to the LLM round-trip that
    invoked the tool, and deliberately NOT cached per process: a user who
    fixes their timezone should see it apply to their next question.
    """
    if not user_id:
        return resolve_zone(None)
    # Imported here, not at module scope: `origin.services` is imported by
    # model modules, and a top-level model import would be circular.
    from origin.models.common.user_models import CustomUser

    name = read_scope.once(
        ("timezone", str(user_id)),
        lambda: CustomUser.objects.filter(pk=user_id).values_list("timezone", flat=True).first(),
    )
    return resolve_zone(name)


def today_for_user_id(user_id) -> date:
    """The calendar date it currently is for the user with this id."""
    return timezone.now().astimezone(zone_for_user_id(user_id)).date()


def user_now(user) -> datetime:
    """`timezone.now()` expressed in the user's zone.

    Same instant, different wall clock — use this when you need the user's
    hour, not just their date.
    """
    return timezone.now().astimezone(user_zone(user))


def user_today(user) -> date:
    """The calendar date it currently is *for this user*.

    The replacement for `timezone.now().date()` in personal-scope code. With
    a NULL `user.timezone` this is byte-identical to the old behaviour, which
    is what makes adopting it safe one call site at a time.
    """
    return user_now(user).date()
