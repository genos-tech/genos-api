"""`python manage.py mark_internal_account` — mark a team-internal or test account (MIP-2653).

A marked account is left out of usage and funnel reports, shown on its own line in AI cost
reports, and the web client sends no analytics for it. Nothing it can do changes.

Usage (a dry run unless `--apply`):
    python manage.py mark_internal_account <user_id> --reason "<why>" [--apply]
    python manage.py mark_internal_account <user_id> --reason "<why>" --unmark [--apply]

The web app learns the mark from the next sign-in or page load of that account.
Idempotent: nothing is written when the account already is as asked.
**No audit row, no change.** The change and its `SecurityEvent` commit together.
Prints ids only.
"""

from __future__ import annotations

import getpass
import uuid

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from origin.models.common.security_event_models import SecurityAction, SecuritySource
from origin.services.security_events import record_security_event

User = get_user_model()
_REASON_MAX = 1000


class Command(BaseCommand):
    help = "Mark (or --unmark) an internal or test account; dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("user_id", help="The user's id (UUID).")
        parser.add_argument("--reason", required=True, help="Why. Recorded in the audit row.")
        parser.add_argument("--unmark", action="store_true", help="Take the mark off.")
        parser.add_argument("--apply", action="store_true", help="Write (default: dry run).")

    def handle(self, *args, **opts):
        reason = (opts["reason"] or "").strip()[:_REASON_MAX]
        if not reason:
            raise CommandError("--reason must not be blank.")
        if "@" in reason:
            # Free text typed at a shell lands in the audit row as written: no address in it.
            raise CommandError("--reason must not contain an email address.")
        try:
            user_id = uuid.UUID(str(opts["user_id"]).strip())
        except ValueError:
            raise CommandError("user_id must be a UUID.") from None
        user = User._default_manager.filter(pk=user_id).first()
        if user is None:
            raise CommandError(f"No user with id {user_id}.")
        wanted = not opts["unmark"]
        verb = "mark as internal" if wanted else "take the internal mark off"
        if user.is_internal == wanted:
            state = "already marked" if wanted else "not marked"
            self.stdout.write(f"user {user_id}: {state}; nothing to do.")
            return
        if not opts["apply"]:
            self.stdout.write(f"[dry-run] user {user_id}: {verb}. Add --apply to write.")
            return
        operator = getpass.getuser()
        with transaction.atomic():
            # `update`, not `save`: `ts_updated_at` and the other `auto_now` columns are about
            # the person's own activity.
            User._default_manager.filter(pk=user_id).update(is_internal=wanted)
            event = record_security_event(
                SecurityAction.OPERATOR_INTERNAL_MARK,
                actor_label=f"operator:{operator}",
                force_source=SecuritySource.OPERATOR,
                target_type="user",
                target_id=user_id,
                metadata={"reason": reason, "operator": operator, "is_internal": wanted},
            )
            if event is None:
                raise CommandError(
                    "The audit row could not be written, so nothing was changed. "
                    "Check the logs for 'security.event write failed' and run it again."
                )
        self.stdout.write(f"user {user_id}: {verb}: done.")
        self.stdout.write(f"  recorded as security event {event.event_id}.")
