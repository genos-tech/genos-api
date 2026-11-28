"""`python manage.py read_alert_counts` — how often the read alerts under the plan limits fired
(MIP-2636).

    python manage.py read_alert_counts            # the last 7 days
    python manage.py read_alert_counts --days 14

Read it before moving `SECURITY_READ_PLAN_ALERTS` from `shadow` to `member`, or changing a
threshold: it is what members would have seen in their security logs. One count is one alert: a
check says nothing again for the same caller for an hour (a day, for the day window and the daily
limit).

**Counts only**: no caller, user, key, address or path is printed. It changes nothing. The counts
live on the `OpsAlert` incidents, which are kept 90 days after they resolve.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from django.core.management.base import BaseCommand, CommandError

from origin.models.common.ops_models import OpsAlert
from origin.services import credential_guard, ops_alerts


class Command(BaseCommand):
    help = "Counts of the read alerts under the plan limits, per check and day."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=7, help="UTC days, today included.")

    def handle(self, *args, **opts):
        days = opts["days"]
        if days < 1:
            raise CommandError("--days must be at least 1.")
        today = datetime.now(UTC).date()
        first = (today - timedelta(days=days - 1)).isoformat()
        totals: Counter = Counter()
        callers: dict[tuple[str, str], set[str]] = defaultdict(set)
        by_day: dict[str, Counter] = defaultdict(Counter)
        everyone: set[str] = set()
        incidents = 0
        rows = OpsAlert.objects.filter(key__startswith=ops_alerts.PLAN_READ_KEY_PREFIX)
        for key, detail in rows.values_list("key", "detail").iterator():
            counted = False
            for day, checks in ((detail or {}).get(ops_alerts.PLAN_READ_COUNTS) or {}).items():
                if day < first:
                    continue
                for name, count in checks.items():
                    check, _, tier = name.partition(":")
                    totals[check, tier or "-"] += count
                    callers[check, tier or "-"].add(key)
                    by_day[day][check] += count
                    everyone.add(key)
                    counted = True
            incidents += counted

        say = self.stdout.write
        say(f"read alerts under the plan limits, {first} to {today.isoformat()} (UTC)")
        say(f"mode: {credential_guard.plan_alerts_mode()}")
        if not totals:
            say("none")
            return
        say(f"alerts: {sum(totals.values())}  incidents: {incidents}  callers: {len(everyone)}")
        say(f"\n{'check':<14}{'plan':<12}{'alerts':>7}{'callers':>9}")
        for check, tier in sorted(totals):
            say(f"{check:<14}{tier:<12}{totals[check, tier]:>7}{len(callers[check, tier]):>9}")
        say("\nby day")
        for day, checks in sorted(by_day.items()):
            say(f"  {day}  " + "  ".join(f"{check}={n}" for check, n in sorted(checks.items())))
