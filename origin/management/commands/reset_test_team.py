"""`python manage.py reset_test_team` — empty a TEST team, keeping it and its people (MIP-2699).

Usage (a dry run unless `--apply`):
    python manage.py reset_test_team <team_id> --reason "<why>" [--apply]

Refuses unless every person tied to the team is marked internal (`mark_internal_account`), and
for a team that shares with another team. **No audit row, no delete**: the `SecurityEvent` is
written first. What goes and what stays: `origin/services/team_reset.py`. Prints ids and counts
only.
"""

from __future__ import annotations

import getpass
import uuid

from django.core.management.base import BaseCommand, CommandError

from origin.models.common.security_event_models import SecurityAction, SecuritySource
from origin.services import team_reset
from origin.services.security_events import record_security_event

_REASON_MAX = 1000


class Command(BaseCommand):
    help = "Empty a test team whose people are all internal accounts; dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("team_id", help="The team's id (UUID).")
        parser.add_argument("--reason", required=True, help="Why. Recorded in the audit row.")
        parser.add_argument("--apply", action="store_true", help="Delete (default: dry run).")

    def handle(self, *args, **opts):
        reason = (opts["reason"] or "").strip()[:_REASON_MAX]
        if not reason:
            raise CommandError("--reason must not be blank.")
        if "@" in reason:
            raise CommandError("--reason must not contain an email address.")
        try:
            team_id = uuid.UUID(str(opts["team_id"]).strip())
        except ValueError:
            raise CommandError("team_id must be a UUID.") from None
        refused = team_reset.refusal(team_id)
        if refused:
            raise CommandError(f"Refused: {refused}.")
        counts = team_reset.survey(team_id)
        for kind, number in counts.items():
            self.stdout.write(f"  {kind}: {number}")
        if not opts["apply"]:
            self.stdout.write(f"[dry-run] team {team_id}: nothing was changed. Add --apply.")
            return
        operator = getpass.getuser()
        event = record_security_event(
            SecurityAction.OPERATOR_TEAM_RESET,
            actor_label=f"operator:{operator}",
            force_source=SecuritySource.OPERATOR,
            team_id=team_id,
            target_type="team",
            target_id=team_id,
            metadata={"reason": reason, "operator": operator, "found": counts},
        )
        if event is None:
            raise CommandError("The audit row could not be written, so nothing was changed.")
        try:
            failed = team_reset.reset(team_id)
        except team_reset.ResetRefused as exc:
            raise CommandError(f"Refused: {exc}.") from None
        self.stdout.write(f"  recorded as security event {event.event_id}.")
        if failed:
            raise CommandError(f"Not everything went (run it again): {failed}")
        self.stdout.write(f"team {team_id}: reset done.")
