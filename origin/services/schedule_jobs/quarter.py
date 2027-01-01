"""Calendar quarters for a dashboard (MIP-661): Jan to Mar, Apr to Jun, Jul to Sep, Oct to Dec, in
the time zone of the schedule's owner. The old period `quarter` is not one: it is the last 91 days.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

PERIODS = ("this_quarter", "last_quarter")


def _first_day(year: int, number: int) -> date:
    return date(year, 3 * number - 2, 1)


def _step(year: int, number: int, by: int) -> tuple[int, int]:
    index = year * 4 + number - 1 + by
    return index // 4, index % 4 + 1


@dataclass(frozen=True)
class Quarter:
    year: int
    number: int
    first: date
    last: date
    # What is counted: `since` up to, not including, `until`.
    since: datetime
    until: datetime
    # The quarter before it, and what of it is compared: all of it, or for a quarter that is
    # still running only as many days as have passed (part of a quarter against a whole one
    # would always look like a drop).
    before: tuple[int, int]
    before_since: datetime
    before_until: datetime
    running: bool

    @property
    def days(self) -> int:
        """How many days of it are counted."""
        end = self.until - timedelta(microseconds=1)
        return (end.date() - self.first).days + 1

    @property
    def due_until(self) -> date:
        """The last day whose due dates have passed: what is due later in a running quarter, or
        today, is not late yet."""
        return self.until.date() - timedelta(days=1) if self.running else self.last

    def as_data(self) -> dict[str, Any]:
        """What the page needs to name it."""
        return {
            "year": self.year,
            "number": self.number,
            "first": self.first.isoformat(),
            "last": self.last.isoformat(),
            "before": list(self.before),
            "running": self.running,
        }


def quarter_of(period: str, now: datetime, zone: ZoneInfo) -> Quarter:
    """The quarter `period` names at the moment `now`, in `zone`."""

    def midnight(day: date) -> datetime:
        return datetime(day.year, day.month, day.day, tzinfo=zone)

    here = now.astimezone(zone)
    year, number = here.year, (here.month + 2) // 3
    running = period == "this_quarter"
    if not running:
        year, number = _step(year, number, -1)
    first, following = _first_day(year, number), _first_day(*_step(year, number, 1))
    before = _step(year, number, -1)
    since, before_since = midnight(first), midnight(_first_day(*before))
    until, before_until = midnight(following), since
    if running:
        until = here
        # Wall-clock days, so the comparison ends at the same hour whatever the clocks did.
        before_until = min(before_since + (here - since), since)
    return Quarter(
        year=year,
        number=number,
        first=first,
        last=following - timedelta(days=1),
        since=since,
        until=until,
        before=before,
        before_since=before_since,
        before_until=before_until,
        running=running,
    )
