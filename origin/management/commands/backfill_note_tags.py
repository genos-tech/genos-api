"""`python manage.py backfill_note_tags` — tag notes titled "Decision: ...", "Findings: ...", "Plan: ..." (MIP-3276).

Adds the team's default tag that a note's title names, and nothing else: see
`origin/services/note_tag_backfill.py` for exactly what matches. It only ever ADDS a tag, so it is
safe to run twice and never undoes a person's own tagging.

DRY RUN IS THE DEFAULT: it counts, writes nothing. `--apply` writes. `--team <uuid>` limits the run
to one team; `--ids` also lists the note ids (never titles).

    python manage.py backfill_note_tags              # counts only
    python manage.py backfill_note_tags --ids        # counts and note ids
    python manage.py backfill_note_tags --apply
"""

from django.core.management.base import BaseCommand, CommandError

from origin.services.note_tag_backfill import backfill_title_tags
from origin.views.utils.request_validators import as_uuid


class Command(BaseCommand):
    help = "Tag notes whose title starts with Decision:, Findings: or Plan: (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the tags.")
        parser.add_argument("--team", help="Only this team (its UUID).")
        parser.add_argument("--ids", action="store_true", help="List the note ids too.")

    def handle(self, *args, **options):
        team_id = None
        if options["team"]:
            team_id = as_uuid(options["team"])
            if team_id is None:
                raise CommandError(f"--team must be a team UUID (got {options['team']!r}).")

        report = backfill_title_tags(apply=options["apply"], team_id=team_id)

        verb = "tagged" if options["apply"] else "would be tagged"
        for family, keys in sorted(report.found.items()):
            for key, ids in sorted(keys.items()):
                self.stdout.write(f"  {len(ids)} {family} note(s) {verb} {key}")
                if options["ids"]:
                    self.stdout.write(f"    {', '.join(str(i) for i in sorted(ids))}")
        if report.already_tagged:
            self.stdout.write(f"  {report.already_tagged} note(s) already had the tag")
        if not report.total:
            self.stdout.write("  nothing to tag")
        if not options["apply"] and report.total:
            self.stdout.write("Dry run: nothing was written. Add --apply to write.")
