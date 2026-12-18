"""`python manage.py refresh_note_tag_index` — put existing note tags into the search index (MIP-3297).

Re-indexes only the notes that carry at least one tag, through the metadata-only lane (no
embedding while the text is unchanged). Safe for production: small batches with a pause, a hard
`--max-notes`, stops on the first error, safe to run twice, counts only in its output (no titles).

DRY RUN IS THE DEFAULT: it counts per note family and per team and writes nothing. `--apply` writes.

    python manage.py refresh_note_tag_index                 # counts only
    python manage.py refresh_note_tag_index --apply
    python manage.py refresh_note_tag_index --apply --team <uuid> --batch-size 10 --sleep 2
"""

from django.core.management.base import BaseCommand, CommandError

from origin.services.note_tag_reindex import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_NOTES,
    NoteTagReindexError,
    reindex_tagged_notes,
)
from origin.views.utils.request_validators import as_uuid


class Command(BaseCommand):
    help = "Re-index the notes that carry a tag so search can filter by it (dry run by default)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write to the index.")
        parser.add_argument("--team", help="Only this team (its UUID).")
        parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
        parser.add_argument("--sleep", type=float, default=1.0, help="Seconds between batches.")
        parser.add_argument(
            "--max-notes",
            type=int,
            default=DEFAULT_MAX_NOTES,
            help="Refuse to run when more notes than this would be re-indexed.",
        )

    def handle(self, *args, **options):
        team_id = None
        if options["team"]:
            team_id = as_uuid(options["team"])
            if team_id is None:
                raise CommandError(f"--team must be a team UUID (got {options['team']!r}).")
        apply = options["apply"]
        try:
            report = reindex_tagged_notes(
                apply=apply,
                team_id=team_id,
                batch_size=options["batch_size"],
                sleep=options["sleep"],
                max_notes=options["max_notes"],
                progress=self.stdout.write,
            )
        except NoteTagReindexError as exc:
            raise CommandError(str(exc))

        verb = "re-indexed" if apply else "would be re-indexed"
        for family, teams in sorted(report.counts.items()):
            self.stdout.write(f"  {sum(teams.values())} {family} note(s) {verb}")
            for team, n in sorted(teams.items()):
                self.stdout.write(f"    team {team}: {n}")
        if not report.total:
            self.stdout.write("  no tagged notes")
        elif not apply:
            note = "Dry run: nothing was written. Add --apply to write."
            if report.total > options["max_notes"]:
                note += (
                    f" --apply would refuse: {report.total} is more than --max-notes "
                    f"({options['max_notes']})."
                )
            self.stdout.write(note)
        else:
            self.stdout.write(f"Done: {report.total} note(s).")
