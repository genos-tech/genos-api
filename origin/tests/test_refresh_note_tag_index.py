"""The command that puts existing note tags into the search index (MIP-3297).

What is pinned:

- a dry run reports counts per family and team, and indexes nothing;
- `--apply` indexes only tagged notes, in batches of `--batch-size`, pausing between batches only;
- notes without a team, of a skill, or whose link has no note behind it are left out;
- `--team` limits the run; `--max-notes` refuses before anything is written;
- the first error, thrown or recorded, stops the run, and its message carries no title;
- a second run asks for the same notes again and changes nothing else;
- `refresh_notes`, the best-effort path of a tag change, still swallows errors.
"""

from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError

from origin.models.common.team_models import TeamMaster
from origin.models.note.common_note_models import NoteTagLink
from origin.models.note.personal_note_models import PersonalNoteFolder
from origin.search_engine.chunkers import note_chunker
from origin.tests.test_note_tags import Base
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK

INGEST = "origin.search_engine.chunkers.note_chunker.ingest_notes"
SLEEP = "origin.services.note_tag_reindex.time.sleep"


class ReindexTests(Base):
    def setUp(self):
        super().setUp()
        self.tag = self.default("decision")

    def tagged(self, n=1, **kw):
        notes = [self.personal_note(title=f"Secret title {i}", **kw) for i in range(n)]
        for note in notes:
            NoteTagLink.objects.create(
                tag=self.tag, note_type=NOTE_TYPE_PERSONAL, note_id=note.note_id
            )
        return notes

    def run_command(self, *args):
        out = StringIO()
        call_command("refresh_note_tag_index", *args, stdout=out)
        return out.getvalue()

    def test_a_dry_run_counts_and_indexes_nothing(self):
        self.tagged(3)
        self.personal_note(title="untagged")
        with mock.patch(INGEST) as ingest:
            out = self.run_command()
        ingest.assert_not_called()
        self.assertIn("3 personal note(s) would be re-indexed", out)
        self.assertIn(f"team {self.team.team_id}: 3", out)
        self.assertIn("Dry run", out)
        self.assertNotIn("Secret title", out)

    def test_apply_indexes_only_tagged_notes_in_batches(self):
        notes = self.tagged(5)
        self.personal_note(title="untagged")
        with mock.patch(INGEST) as ingest, mock.patch(SLEEP) as sleep:
            out = self.run_command("--apply", "--batch-size", "2", "--sleep", "3")
        calls = [(c.args[0], c.args[1]) for c in ingest.call_args_list]
        ids = sorted(n.note_id for n in notes)
        self.assertEqual(
            calls,
            [
                (NOTE_TYPE_PERSONAL, ids[0:2]),
                (NOTE_TYPE_PERSONAL, ids[2:4]),
                (NOTE_TYPE_PERSONAL, ids[4:5]),
            ],
        )
        self.assertEqual(sleep.call_count, 2)
        sleep.assert_called_with(3.0)
        self.assertIn("personal: 5/5 notes", out)
        self.assertNotIn("Secret title", out)

    def test_task_notes_are_included(self):
        _, note = self.project_with_task_note()
        NoteTagLink.objects.create(tag=self.tag, note_type=NOTE_TYPE_TASK, note_id=note.note_id)
        with mock.patch(INGEST) as ingest:
            self.run_command("--apply", "--sleep", "0")
        ingest.assert_called_once()
        self.assertEqual(ingest.call_args.args[:2], (NOTE_TYPE_TASK, [note.note_id]))

    def test_notes_that_are_not_indexed_are_left_out(self):
        (kept,) = self.tagged(1)
        skill_folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user,
            name="skills",
            scope=PersonalNoteFolder.SCOPE_SKILL,
        )
        skill_note = self.personal_note(title="skill", folder_id=skill_folder.folder_id)
        NoteTagLink.objects.create(
            tag=self.tag, note_type=NOTE_TYPE_PERSONAL, note_id=skill_note.note_id
        )
        # A link with no note behind it.
        NoteTagLink.objects.create(tag=self.tag, note_type=NOTE_TYPE_PERSONAL, note_id=987654)
        with mock.patch(INGEST) as ingest:
            self.run_command("--apply", "--sleep", "0")
        self.assertEqual(ingest.call_args_list[0].args[:2], (NOTE_TYPE_PERSONAL, [kept.note_id]))
        self.assertEqual(ingest.call_count, 1)

    def test_team_limits_the_run(self):
        self.tagged(2)
        other = TeamMaster.objects.create(team_name="Other")
        (theirs,) = self.tagged(1, team=other)
        with mock.patch(INGEST) as ingest:
            out = self.run_command("--apply", "--sleep", "0", "--team", str(other.team_id))
        ingest.assert_called_once()
        self.assertEqual(ingest.call_args.args[1], [theirs.note_id])
        self.assertIn("1 personal note(s) re-indexed", out)

    def test_a_bad_team_is_refused(self):
        with self.assertRaises(CommandError):
            self.run_command("--team", "nope")

    def test_max_notes_refuses_before_writing(self):
        self.tagged(3)
        with mock.patch(INGEST) as ingest:
            with self.assertRaisesMessage(CommandError, "more than --max-notes (2)"):
                self.run_command("--apply", "--max-notes", "2")
            ingest.assert_not_called()
            out = self.run_command("--max-notes", "2")
        self.assertIn("--apply would refuse", out)

    def test_an_exception_stops_the_run_without_a_title(self):
        self.tagged(4)
        with mock.patch(INGEST, side_effect=RuntimeError("Secret title 0 broke")) as ingest:
            with self.assertRaises(CommandError) as ctx:
                self.run_command("--apply", "--batch-size", "1", "--sleep", "0")
        self.assertEqual(ingest.call_count, 1)
        self.assertIn("personal batch 1", str(ctx.exception))
        self.assertNotIn("Secret title", str(ctx.exception))

    def test_a_recorded_error_stops_the_run(self):
        self.tagged(4)

        def fail(note_type, ids, stats, **kw):
            stats.errors.append("note/personal:1: bulk write failed")

        with mock.patch(INGEST, side_effect=fail) as ingest:
            with self.assertRaises(CommandError) as ctx:
                self.run_command("--apply", "--batch-size", "1", "--sleep", "0")
        self.assertEqual(ingest.call_count, 1)
        self.assertIn("bulk write failed", str(ctx.exception))

    def test_a_second_run_asks_for_the_same_notes(self):
        self.tagged(3)
        with mock.patch(INGEST) as ingest:
            self.run_command("--apply", "--sleep", "0")
            self.run_command("--apply", "--sleep", "0")
        first, second = ingest.call_args_list[0], ingest.call_args_list[1]
        self.assertEqual(first.args[:2], second.args[:2])
        self.assertFalse(NoteTagLink.objects.filter(note_id=-1).exists())

    def test_no_tagged_notes(self):
        self.personal_note()
        self.assertIn("no tagged notes", self.run_command())


class RefreshNotesTests(Base):
    def test_refresh_notes_still_swallows_errors(self):
        with mock.patch.object(note_chunker, "ingest_notes", side_effect=RuntimeError("x")):
            note_chunker.refresh_notes(NOTE_TYPE_PERSONAL, [1])

    def test_ingest_notes_raises_on_an_unknown_family(self):
        with self.assertRaises(ValueError):
            note_chunker.ingest_notes(99, [1], mock.Mock())
