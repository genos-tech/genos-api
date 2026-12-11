"""`python manage.py reset_test_team` — empty a TEST team, keeping it and its people (MIP-2699).

Usage (a dry run unless `--apply`):
    python manage.py reset_test_team <team_id> --reason "<why>" [--apply]
        [--project "<name>" [--tag <tag> ...]]

`--project` leaves the emptied team with that one new project, owned by the team's owner.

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
        parser.add_argument("--project", help="Then create this one empty project.")
        parser.add_argument(
            "--tag", action="append", default=[], help="A tag of that project (repeatable)."
        )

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
        project = (opts["project"] or "").strip()
        tags = [t.strip() for t in opts["tag"]]
        # Checked before anything is deleted.
        problem = team_reset.seed_problem(opts["project"], tags)
        if problem:
            raise CommandError(f"{problem}.")
        refused = team_reset.refusal(team_id)
        if refused:
            raise CommandError(f"Refused: {refused}.")
        counts = team_reset.survey(team_id)
        for kind, number in counts.items():
            self.stdout.write(f"  {kind}: {number}")
        if project:
            self.stdout.write(f"  then one new project with {len(tags)} tag(s)")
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
        if project:
            made = team_reset.seed_project(team_id, project, tags)
            self.stdout.write(f"  created project {made.project_id}.")
        self.stdout.write(f"team {team_id}: reset done.")
