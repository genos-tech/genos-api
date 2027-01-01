"""`python manage.py send_service_notice` — mail one notice to every account (MIP-4062).

Usage:
    python manage.py send_service_notice <notice>            # dry run: counts only
    python manage.py send_service_notice <notice> --apply    # send

**Dry run is the default.** Running `--apply` again mails only the people not mailed yet: new
accounts, and the ones the provider refused. The texts and who is left out are in
`origin/services/service_notice.py`. Run it from an interactive shell on the server
(`railway ssh`), which has the mail settings. Prints counts and user ids, never an address.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from origin.services import service_notice

_MAX_PER_SECOND = 8.0  # the provider's default limit is 10 requests a second, shared by all mail
_NO_SEND_BACKENDS = {"console", "dummy", "filebased", "locmem"}


class Command(BaseCommand):
    help = "Mail a service notice to every real account; dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("notice", help="A key of `service_notice.NOTICES`.")
        parser.add_argument("--apply", action="store_true", help="Send (default: dry run).")
        parser.add_argument(
            "--per-second", type=float, default=2.0, help="Mails a second (default 2)."
        )

    def handle(self, *args, **opts):
        if opts["notice"] not in service_notice.NOTICES:
            known = ", ".join(sorted(service_notice.NOTICES)) or "none"
            raise CommandError(f"No such notice. Notices that can be sent: {known}.")
        per_second = opts["per_second"]
        if not 0 < per_second <= _MAX_PER_SECOND:
            raise CommandError(f"--per-second must be above 0 and at most {_MAX_PER_SECOND:g}.")
        apply = opts["apply"]
        # A console or in-memory backend "sends" nothing, and the record would say it had.
        backend = settings.EMAIL_BACKEND.rsplit(".", 2)[-2]
        if apply and backend in _NO_SEND_BACKENDS:
            raise CommandError("This shell has no real mail backend (EMAIL_BACKEND): not sending.")
        result = service_notice.run(opts["notice"], apply=apply, per_second=per_second)
        write = self.stdout.write
        if apply:
            write(f"sent: {result.sent}")
            write(f"failed (run again to retry): {result.failed}")
            write(f"no answer, may have gone out (not retried): {result.unknown}")
        else:
            write(f"DRY RUN: nothing was sent. Would send: {result.recipients}")
            if result.failed:
                write(f"accounts that could not be checked: {result.failed}")
        for reason, count in sorted(result.skipped.items()):
            write(f"left out, {reason}: {count}")
        for label, ids in (("failed", result.failed_ids), ("no answer", result.unknown_ids)):
            if ids:
                write(f"{label}, user ids: {', '.join(ids)}")
        if result.stopped:
            write(
                "STOPPED EARLY: several mails in a row failed for a reason that is not one "
                "address (provider, key, quota or network). Fix it, then run again."
            )
        if apply and (result.failed or result.unknown):
            raise CommandError("Not everyone was mailed: see the counts above.")
