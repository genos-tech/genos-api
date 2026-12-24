"""How often the check before sending refused something, by day (`services/content_filter`).

    python manage.py content_filter_counts              # the last 7 days
    python manage.py content_filter_counts --days 30    # as far back as kept

Three numbers a day, for links, files and words. Nothing else is kept: not the text, nor who or
which team. The counts are in the cache and best effort: a restart of it loses them.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from django.core.management.base import BaseCommand

from origin.services import content_filter


class Command(BaseCommand):
    help = "Print how many texts and files were refused before sending, per day."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=7)

    def handle(self, *args, days, **options):
        today = int(time.time() // 86400)
        for day in range(today - min(days, content_filter.COUNT_DAYS) + 1, today + 1):
            counts = [
                f"{kind}={content_filter.refused_count(kind, day)}" for kind in content_filter.KINDS
            ]
            stamp = datetime.fromtimestamp(day * 86400, tz=timezone.utc)
            self.stdout.write(f"{stamp:%Y-%m-%d}  {'  '.join(counts)}")
