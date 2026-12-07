"""`python manage.py backfill_api_key_expiry --days N` — give legacy never-expiring keys an expiry (MIP-795).

Keys minted before MIP-718 have `expires_at = NULL` and work forever. This sets `expires_at` to now
+ N days on every live (not revoked) key that has none. DRY RUN BY DEFAULT: prints a count only;
`--apply` writes. Run by hand once, after the owner has chosen N. The expiry notice
(`notify_expiring_api_keys`) then warns each owner before the new date. Counts only.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

log = logging.getLogger(__name__)

MAX_DAYS = 365


class Command(BaseCommand):
    help = "Set an expiry on live API keys that have none (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, required=True, help=f"1 to {MAX_DAYS}.")
        parser.add_argument("--apply", action="store_true", help="Write. Without it: count only.")

    def handle(self, *args, **opts):
        from origin.models.common.api_key_models import ApiKey  # noqa: PLC0415

        days = opts["days"]
        if not 1 <= days <= MAX_DAYS:
            raise CommandError(f"--days must be between 1 and {MAX_DAYS}.")
        qs = ApiKey.objects.filter(expires_at__isnull=True, revoked_at__isnull=True)
        if not opts["apply"]:
            self.stdout.write(f"[dry-run] would set {qs.count()}")
            return
        updated = qs.update(expires_at=timezone.now() + timedelta(days=days))
        log.info("backfill_api_key_expiry: set=%d days=%d", updated, days)
        self.stdout.write(f"set {updated}")
