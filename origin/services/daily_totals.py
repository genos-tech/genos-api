"""How often a day a stranger may start something that costs us, all callers together.

A limit per address does not bound a caller with many addresses. A total does, whoever asks. It is
far above a busy day, so reaching it means something is wrong: the operator is told once, and the
caller gets the usual "try again later" until the day (UTC) turns.
"""

from __future__ import annotations

from rest_framework.exceptions import Throttled

from origin.models.common.ops_models import OpsAlertKind
from origin.services import ops_alerts
from origin.services.throttles import count_use


def spend(scope: str, per_day: int, what: str) -> None:
    """Count one `scope` for today, or raise `Throttled`. Call it after the view's own checks, so
    that a refused request does not use up the total. 0 switches the total off."""
    if per_day <= 0:
        return
    over = count_use(scope, "all", f"{per_day}/day")
    if over == 1:
        ops_alerts.raise_alert(
            OpsAlertKind.SECURITY,
            f"daily_total:{scope}",
            f"{what}: the total of {per_day} a day is used up, new ones are refused until 00:00 UTC",
            {"scope": scope, "per_day": per_day},
        )
    if over > 0:
        raise Throttled(wait=3600)
