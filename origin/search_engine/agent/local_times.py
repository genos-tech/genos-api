"""Times in the person's own time zone, for the in-app model (`AGENT_LOCAL_TIMES`, default off).

The tools return each time with its offset (mostly UTC), and the model repeats what it reads. With
the flag on, the model's COPY of a tool result carries the same instants in the zone of the person
who asks (`user_time.reported_zone`), offset included. The result the tool returned, which the
source chips, the stored step and MCP read, is not touched.

Only a string that is wholly one ISO 8601 date-time WITH an offset is converted. A date, a time
without a zone, and text a person wrote (which reaches this point inside a fence) stay as they are.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings

from origin.services.user_time import reported_zone

log = logging.getLogger(__name__)

_DATE_TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})", re.ASCII
)


def zone_for_model(user_id) -> ZoneInfo | None:
    """The zone to write times in for this person, or None to leave them: the flag is off, or
    neither their browser nor their profile has named a zone."""
    if not settings.SEARCH_ENGINE.get("AGENT_LOCAL_TIMES") or not user_id:
        return None
    try:
        from origin.models.common.user_models import CustomUser  # noqa: PLC0415

        user = CustomUser.objects.filter(pk=user_id).only("timezone", "current_location").first()
        name = reported_zone(user) if user else None
        return ZoneInfo(name) if name else None
    except Exception:  # noqa: BLE001 - a zone that cannot be read never fails an answer
        log.warning("local-times: zone lookup failed", exc_info=True)
        return None


def localize(value: Any, zone: ZoneInfo | None) -> Any:
    """`value` with every date-time string (see the module docstring) in `zone`, at any depth.
    A copy when `zone` is set; `value` itself when it is None."""
    if zone is None:
        return value
    if isinstance(value, str):
        if not _DATE_TIME.fullmatch(value):
            return value
        try:
            return datetime.fromisoformat(value).astimezone(zone).isoformat()
        except (ValueError, OverflowError):
            return value
    if isinstance(value, dict):
        return {k: localize(v, zone) for k, v in value.items()}
    if isinstance(value, list):
        return [localize(v, zone) for v in value]
    return value
