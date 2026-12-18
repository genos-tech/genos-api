"""MIP-3307: `backfill_demo_note_tags` gives existing v2 demo teams their default note tags."""

from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from origin.models.common.team_models import TeamMaster
from origin.models.note.common_note_models import NoteTagLink
from origin.models.note.task_note_models import TaskNoteMaster
from origin.services.demo_seeder import create_demo_environment

User = get_user_model()
INGEST = "origin.search_engine.chunkers.note_chunker.ingest_notes"


def _user(name):
    return User.objects.create_user(
        username=name, email=f"{name}@example.com", password="x", is_demo=True
    )


def _links(team_id):
    return NoteTagLink.objects.filter(tag__team_id=team_id)


def _run(*args):
    out = StringIO()
    with mock.patch(INGEST):
        call_command("backfill_demo_note_tags", *args, stdout=out)
    return out.getvalue()


class DemoNoteTagBackfillTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Built through the real seeder, then stripped of their tags: what a team seeded before
        # MIP-3304 looks like.
        cls.en = create_demo_environment(_user("bf_en"), short="bfen", lang="en", version="v2")
        cls.ja = create_demo_environment(_user("bf_ja"), short="bfja", lang="ja", version="v2")
        cls.v1 = create_demo_environment(_user("bf_v1"), short="bfv1", lang="en")
        cls.expected = {}
        for key in ("en", "ja"):
            team_id = getattr(cls, key)["team_id"]
            cls.expected[key] = _links(team_id).count()
            _links(team_id).delete()
        # A real (non-demo) team that happens to hold a "Decision:" note.
        owner = User.objects.create_user(username="real", email="real@example.com", password="x")
        cls.real = TeamMaster.objects.create(
            team_name="Real Co", team_email="r@example.com", owner=owner
        )
        TaskNoteMaster.objects.create(team=cls.real, owner=owner, title="Decision: x", body="")

    def test_untagged_seed_titles_carry_no_quarter(self):
        # The backfill matches the raw titles: a quarter in one would move with the seeding date.
        from origin.services import demo_seeder

        for lang in demo_seeder.DEMO_LANGUAGES:
            titles = demo_seeder._content(lang).NOTE_TITLES
            for key in ("task_synthesis", "weekly_priorities"):
                self.assertNotRegex(titles[key], r"\bQ[1-4]\b")

    def test_dry_run_creates_no_tag_rows(self):
        from origin.models.note.common_note_models import NoteTag

        NoteTag.objects.filter(team_id__in=[self.en["team_id"], self.ja["team_id"]]).delete()
        out = _run()
        self.assertFalse(NoteTag.objects.filter(team_id=self.en["team_id"]).exists())
        self.assertNotIn("0 note(s) would be tagged", out)

    def test_a_demo_team_with_a_launch_project_but_a_v1_name_is_skipped(self):
        from origin.models.project.prj_models import ProjectMaster

        ProjectMaster.objects.create(
            team_id=self.v1["team_id"], project_name="Launch plan", code="LPX"
        )
        _run("--apply")
        self.assertFalse(_links(self.v1["team_id"]).exists())

    def test_the_seeded_tags_are_what_a_backfill_must_restore(self):
        self.assertGreaterEqual(self.expected["en"], 3)
        self.assertGreaterEqual(self.expected["ja"], 3)

    def test_dry_run_counts_and_writes_nothing(self):
        out = _run()
        self.assertIn("2 v2 demo team(s)", out)
        self.assertIn("Dry run", out)
        self.assertEqual(_links(self.en["team_id"]).count(), 0)
        self.assertEqual(_links(self.ja["team_id"]).count(), 0)

    def test_apply_restores_exactly_the_seeded_tags_in_both_languages(self):
        _run("--apply")
        for key in ("en", "ja"):
            team_id = getattr(self, key)["team_id"]
            self.assertEqual(_links(team_id).count(), self.expected[key], key)
            keys = set(_links(team_id).values_list("tag__default_key", flat=True))
            self.assertEqual(keys, {"decision", "findings", "plan"}, key)

    def test_v1_and_a_real_team_are_untouched(self):
        _run("--apply")
        self.assertFalse(_links(self.v1["team_id"]).exists())
        self.assertFalse(NoteTagLink.objects.filter(tag__team_id=self.real.team_id).exists())
        self.assertIn("(not v2)", _run())

    def test_a_second_run_changes_nothing(self):
        _run("--apply")
        before = set(NoteTagLink.objects.values_list("pk", flat=True))
        with mock.patch(INGEST) as ingest:
            out = StringIO()
            call_command("backfill_demo_note_tags", "--apply", stdout=out)
        self.assertEqual(set(NoteTagLink.objects.values_list("pk", flat=True)), before)
        self.assertIn("0 note(s) tagged", out.getvalue())
        ingest.assert_not_called()

    def test_apply_refreshes_the_index_of_the_tagged_notes(self):
        with mock.patch(INGEST) as ingest:
            call_command("backfill_demo_note_tags", "--apply", stdout=StringIO())
        self.assertTrue(ingest.called)

    def test_a_note_a_person_tagged_is_kept(self):
        _run("--apply")
        before = _links(self.en["team_id"]).count()
        link = _links(self.en["team_id"]).first()
        link.delete()
        _run("--apply")
        self.assertEqual(_links(self.en["team_id"]).count(), before)

    def test_output_never_carries_a_title(self):
        out = _run("--ids") + _run("--apply", "--ids")
        for note in TaskNoteMaster.objects.filter(team_id=self.en["team_id"]):
            self.assertNotIn(note.title, out)

    def test_team_option_limits_the_run(self):
        _run("--apply", "--team", str(self.en["team_id"]))
        self.assertEqual(_links(self.en["team_id"]).count(), self.expected["en"])
        self.assertEqual(_links(self.ja["team_id"]).count(), 0)

    def test_team_option_refuses_v1_real_and_unknown_teams(self):
        for team_id in (
            self.v1["team_id"],
            self.real.team_id,
            "11111111-1111-4111-8111-111111111111",
        ):
            with self.assertRaises(CommandError):
                _run("--apply", "--team", str(team_id))
        with self.assertRaises(CommandError):
            _run("--team", "not-a-uuid")
        self.assertFalse(_links(self.v1["team_id"]).exists())
