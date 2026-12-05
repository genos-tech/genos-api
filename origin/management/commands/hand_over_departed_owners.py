"""`python manage.py hand_over_departed_owners` - give what owners who already left their team
still own to a live owner (MIP-2829).

A departure now hands over the person's projects (to the team owner), Team Notes folders (a
co-owner, else the team owner) and group chats (the longest-standing member on the team, else
ownerless) by itself (`remove_team_member`). People who left BEFORE that kept those owner FKs.
This finds them and applies the same rules (`services/departed_owners.py`).

    python manage.py hand_over_departed_owners            # DRY RUN: counts only
    python manage.py hand_over_departed_owners --apply    # hand them over

Output is COUNTS ONLY: no name, e-mail, title or id. Safe to re-run; one-off, not a cron.
"""

from __future__ import annotations

import logging

from origin.management.cron_command import CronCommand
from origin.services import departed_owners as service

log = logging.getLogger("origin.mcp")


class Command(CronCommand):
    help = (
        "Find (dry run, the default) or hand over (--apply) the projects, Team Notes folders and "
        "group chats whose owner is no longer on the team. Prints counts only."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Hand them over. Without it nothing is written.",
        )

    def handle(self, *args, **opts):
        apply = bool(opts["apply"])
        self.stdout.write("hand_over_departed_owners: " + ("APPLY" if apply else "DRY RUN"))
        r = service.prune(apply=apply)
        if not apply:
            self.stdout.write(
                f"would hand over {r.projects} project(s) held by {r.project_owners} departed "
                f"owner(s), {r.folders} Team Notes folder(s) and {r.groups} group chat(s)"
            )
            if r.projects or r.folders or r.groups:
                self.stdout.write("re-run with --apply to hand them over")
            return
        self.stdout.write(
            f"handed {r.projects_transferred} project(s) to the team owner ({r.seats_added} new "
            f"project seat(s)), left {r.projects_left} unchanged (no live team owner); "
            f"{r.folders_transferred} of {r.folders} folder(s) got a live owner; "
            f"{r.groups} group chat(s) handed over or left ownerless"
        )
        log.info(
            "hand_over_departed_owners: projects=%d seats=%d left=%d folders=%d/%d groups=%d",
            r.projects_transferred,
            r.seats_added,
            r.projects_left,
            r.folders_transferred,
            r.folders,
            r.groups,
        )
