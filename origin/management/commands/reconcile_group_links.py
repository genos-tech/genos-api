"""Repair mention group links (MIP-2939): desired vs actual access, per link.

Dry-run by default: prints COUNTS only (links checked, people missing, orphan holds), never names.
`--apply` brings missing people in and drops orphan holds. Only teams with the links switch on are
touched (the global switch, or `MENTION_GROUP_LINKS_TEAMS`).
"""

from django.core.management.base import BaseCommand

from origin.models.common.mention_group_models import MentionGroupLink
from origin.services import group_links
from origin.services.mention_group_access import links_enabled


class Command(BaseCommand):
    help = "Report (or --apply) the difference between linked groups and the places' members."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the repairs.")
        parser.add_argument("--team", default=None, help="Optional team_id to scope the run.")

    def handle(self, *args, **options):
        apply_changes = options["apply"]
        links = MentionGroupLink.objects.select_related("group").filter(group__is_deleted=False)
        if options["team"]:
            links = links.filter(team_id=options["team"])
        checked = missing = orphans = broken = suspended = 0
        for link in links.iterator():
            if not links_enabled(link.team_id):
                continue
            result = group_links.reconcile_link(link, apply=apply_changes)
            checked += 1
            missing += result["missing"]
            orphans += result["orphans"]
            broken += 0 if result["place_ok"] else 1
            suspended += 1 if result.get("newly_suspended") else 0
        verb = "repaired" if apply_changes else "found"
        self.stdout.write(
            f"  {checked} link(s) checked; {missing} missing, {orphans} orphan hold(s) {verb}; "
            f"{broken} link(s) whose place is gone or archived; "
            f"{suspended} link(s) {'suspended' if apply_changes else 'to suspend'} "
            "(creator lost the right)"
        )
        if not apply_changes:
            self.stdout.write("  (dry run: pass --apply to write)")
