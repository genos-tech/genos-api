"""`python manage.py backfill_demo_note_tags` — default note tags for existing demo teams (MIP-3307).

New v2 demo workspaces are seeded with the default note tags (MIP-3304); this gives the ones that
already exist the same tags. Only v2 demo teams are touched (v1 is the eval corpus): see
`origin/services/demo_note_tag_backfill.py` for how a v2 team is told apart.

DRY RUN IS THE DEFAULT: it counts per team and per tag and writes nothing. `--apply` writes the
tags, then refreshes the search index of the tagged notes (metadata only, no embedding of unchanged
text). Titles are never printed. Safe to run twice: a second run finds nothing to tag.

    python manage.py backfill_demo_note_tags             # counts only
    python manage.py backfill_demo_note_tags --ids       # counts and note ids
    python manage.py backfill_demo_note_tags --apply
    python manage.py backfill_demo_note_tags --team <uuid> --apply
"""

from django.core.management.base import BaseCommand, CommandError

from origin.services.demo_note_tag_backfill import NotV2DemoTeam, backfill_demo_note_tags
from origin.services.note_tag_reindex import NoteTagReindexError, reindex_tagged_notes
from origin.views.utils.request_validators import as_uuid


class Command(BaseCommand):
    help = "Give existing v2 demo teams their default note tags (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the tags.")
        parser.add_argument("--team", help="Only this demo team (its UUID).")
        parser.add_argument("--ids", action="store_true", help="List the note ids too.")
        parser.add_argument(
            "--no-reindex", action="store_true", help="Write the tags but skip the index refresh."
        )

    def handle(self, *args, **options):
        team_id = None
        if options["team"]:
            team_id = as_uuid(options["team"])
            if team_id is None:
                raise CommandError(f"--team must be a team UUID (got {options['team']!r}).")
        apply = options["apply"]

        try:
            report = backfill_demo_note_tags(apply=apply, team_id=team_id)
        except NotV2DemoTeam as exc:
            raise CommandError(str(exc))

        verb = "tagged" if apply else "would be tagged"
        for team in report.teams:
            self.stdout.write(f"team {team.team_id}: {team.total} note(s) {verb}")
            for family, keys in sorted(team.found.items()):
                for key, ids in sorted(keys.items()):
                    self.stdout.write(f"  {len(ids)} {family} note(s) {key}")
                    if options["ids"]:
                        self.stdout.write(f"    {', '.join(str(i) for i in sorted(ids))}")
            if team.already_tagged:
                self.stdout.write(f"  {team.already_tagged} note(s) already had the tag")
        self.stdout.write(
            f"{len(report.teams)} v2 demo team(s), {report.total} note(s) {verb}, "
            f"{report.already_tagged} already tagged; {report.skipped_not_v2} demo team(s) skipped "
            "(not v2)"
        )
        if not apply:
            if report.total:
                self.stdout.write("Dry run: nothing was written. Add --apply to write.")
            return
        if report.total and not options["no_reindex"]:
            for team in report.teams:
                if not team.total:
                    continue
                try:
                    done = reindex_tagged_notes(apply=True, team_id=team.team_id, sleep=0)
                except NoteTagReindexError as exc:
                    raise CommandError(f"Tags written; index refresh stopped: {exc}")
                self.stdout.write(
                    f"team {team.team_id}: index refreshed for {done.total} tagged note(s) "
                    f"(chunks: {done.metadata_only} metadata-only, {done.changed} changed, "
                    f"{done.unchanged} unchanged)"
                )
