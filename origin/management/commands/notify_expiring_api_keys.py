"""`python manage.py notify_expiring_api_keys` — email owners whose API key expires soon (MIP-795).

DRY RUN BY DEFAULT: prints a count and sends nothing. `--apply` sends one email per key, once.
Counts only: never a name, address or key. See `origin/services/api_key_expiry_notice.py`.
"""

from __future__ import annotations

import logging

from django.utils import timezone

from origin.management.cron_command import CronCommand
from origin.services import api_key_expiry_notice as notice

log = logging.getLogger(__name__)


class Command(CronCommand):
    help = "Count (default) or email owners of API keys that expire within the warning window."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Send. Without it: count only.")

    def handle(self, *args, **opts):
        now = timezone.now()
        if not opts["apply"]:
            self.stdout.write(f"[dry-run] would notify {notice.count_due(now)}")
            return
        sent, failed = notice.send_due(now)
        log.info("notify_expiring_api_keys: sent=%d failed=%d", sent, failed)
        self.stdout.write(f"sent {sent}, failed {failed}")
