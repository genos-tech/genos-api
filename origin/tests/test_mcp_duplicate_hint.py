"""MIP-4096: after an AI app creates a task or milestone, the reply names a likely duplicate.

Pinned here: with or without a parent, for plans and new milestones, against open work and work
closed in the last 30 days; the write always happens; only strong matches; the in-app agent's reply
is unchanged; the matcher's answers on the made-up titles in `task_duplicate_titles.py`.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone

from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import create_task as create_task_tool
from origin.search_engine.agent.tools.base import ToolContext
from origin.services import task_duplicates as duplicates
from origin.services import task_organize_suggestions as organize
from origin.services.milestone_service import create_milestone
from origin.tests import task_duplicate_titles as titles
from origin.tests.test_mcp_task_organize_suggestions import _Board


class _Dupes(_Board):
    def setUp(self):
        super().setUp()
        self.older = self._task("Export the invoice list as CSV")

    def _mcp(self, tool, **arguments):
        arguments.setdefault("project_id", self.project.project_id)
        return self._result(self._call(tool, arguments))["structuredContent"]

    @staticmethod
    def _entry(out, kind="duplicate"):
        return next((s for s in out.get("suggestions", []) if s["kind"] == kind), None)

    def _named(self, out):
        entry = self._entry(out)
        return [c["task_id"] for c in entry["candidates"]] if entry else []

    def _age(self, task, days, **activity):
        """Make `task` as if it was made and last touched `days` ago."""
        then = timezone.now() - timedelta(days=days)
        TaskMaster.objects.filter(task_id=task.task_id).update(
            ts_created_at=then, ts_updated_at=timezone.now()
        )
        TaskActivity.objects.filter(task_id=task.task_id).delete()
        if activity:
            row = TaskActivity.objects.create(
                task_id=task.task_id,
                team=self.team,
                project=self.project,
                actor=self.user,
                action_type="status_changed",
                new_value="Closed",
            )
            TaskActivity.objects.filter(pk=row.pk).update(
                ts_created_at=timezone.now() - timedelta(days=activity["closed_days_ago"])
            )


class DuplicateHintTests(_Dupes):
    def test_a_duplicate_is_named_and_the_task_is_still_created(self):
        out = self._create(title="CSV export for the invoice list")

        self.assertTrue(TaskMaster.objects.filter(task_id=out["task_id"]).exists())
        self.assertEqual(out["suggestions"][0]["kind"], "duplicate")
        entry = self._entry(out)
        self.assertEqual(list(entry), ["kind", "message", "candidates"])
        self.assertEqual(
            entry["candidates"],
            [
                {
                    "task_id": self.older.task_id,
                    "display_id": self.older.display_id,
                    "title": self.older.title,
                }
            ],
        )
        self.assertIn(
            f"{out['display_id']} looks like {self.older.display_id} (Open)", entry["message"]
        )
        self.assertIn("Rejected", entry["message"])
        # Named once: not offered again as a parent or a blocker.
        for other in out["suggestions"][1:]:
            self.assertNotIn(self.older.task_id, [c["task_id"] for c in other["candidates"]])

    def test_a_task_with_a_parent_is_told_too(self):
        out = self._create(
            title="CSV export for the invoice list", parent_task_id=self.epic.task_id
        )

        self.assertEqual([s["kind"] for s in out["suggestions"]], ["duplicate"])
        self.assertEqual(self._named(out), [self.older.task_id])

    def test_its_own_parent_is_not_a_duplicate(self):
        out = self._create(
            title="Export the invoice list as CSV", parent_task_id=self.older.task_id
        )

        self.assertNotIn("suggestions", out)

    def test_nothing_above_the_new_task_is_named(self):
        middle = self._task("Zebra quokka telemetry")
        milestone = create_milestone(
            self.project, reporter_id=str(self.user.id), title="Invoice number check"
        )
        TaskMaster.objects.filter(task_id=middle.task_id).update(
            parent_task_id=milestone.task_id, milestone=milestone
        )
        middle.refresh_from_db()

        out = self._create(title="Invoice number check", parent_task_id=middle.task_id)

        self.assertIsNone(self._entry(out))

    def test_an_unsubmitted_form_is_never_named(self):
        TaskMaster.objects.filter(task_id=self.older.task_id).update(is_init_task=True)

        out = self._create(title="CSV export for the invoice list")

        self.assertEqual(self._named(out), [])
        offered = [c["task_id"] for s in out["suggestions"] for c in s["candidates"]]
        self.assertNotIn(self.older.task_id, offered)

    def test_a_copy_of_the_milestone_and_of_a_task_gets_both_advices(self):
        create_milestone(self.project, reporter_id=str(self.user.id), title="Q4 launch plan")

        out = self._mcp(
            "create_task_plan",
            milestone={"title": "Q4 launch plan"},
            tasks=[{"title": "CSV export for the invoice list", "content_markdown": "x."}],
        )

        message = self._entry(out)["message"]
        self.assertIn(organize.DUPLICATE_TASK_ADVICE, message)
        self.assertIn(organize.DUPLICATE_MILESTONE_ADVICE, message)

    def test_a_busy_day_asks_for_a_place_only_when_the_new_task_has_none(self):
        for i in range(organize.MANY_LOOSE_TODAY):
            self._task(f"Zebra quokka number{i} telemetry{i}")

        placed = self._create(title="Heron", parent_task_id=self.epic.task_id)
        loose = self._create(title="Walrus")
        milestone = self._mcp("manage_milestone", action="create", title="Otter")

        self.assertNotIn("Give yours a place", self._entry(placed, "today_in_project")["message"])
        self.assertIn("Give yours a place", self._entry(loose, "today_in_project")["message"])
        self.assertIsNone(self._entry(milestone, "today_in_project"))

    def test_work_closed_lately_is_named_and_older_closed_work_is_not(self):
        TaskMaster.objects.filter(task_id=self.older.task_id).update(status="Closed")
        self._age(self.older, 90, closed_days_ago=10)
        self.assertEqual(
            self._named(self._create(title="CSV export for the invoice list")),
            [self.older.task_id],
        )
        TaskMaster.objects.filter(title="CSV export for the invoice list").delete()

        # Closed long ago, though the row was touched today.
        self._age(self.older, 90, closed_days_ago=45)
        self.assertEqual(self._named(self._create(title="CSV export for the invoice list")), [])

    def test_rejected_deleted_and_foreign_tasks_are_never_named(self):
        TaskMaster.objects.filter(task_id=self.older.task_id).update(status="Rejected")
        gone = self._task("Export the invoice list as CSV")
        TaskMaster.objects.filter(task_id=gone.task_id).update(is_deleted=True)
        TaskMaster.objects.filter(task_id=self.foreign.task_id).update(
            title="Export the invoice list as CSV"
        )

        out = self._create(title="CSV export for the invoice list")

        self.assertEqual(self._named(out), [])

    def test_a_merely_similar_title_is_not_named(self):
        out = self._create(title="Import the invoice list from CSV")

        self.assertIsNone(self._entry(out))

    def test_japanese_and_full_width_titles(self):
        older = self._task("請求書一覧をＣＳＶでエクスポートする")

        out = self._create(title="CSVで請求書一覧をエクスポート")

        self.assertEqual(self._named(out), [older.task_id])

    def test_a_plan_names_each_new_task_that_repeats_one(self):
        out = self._mcp(
            "create_task_plan",
            parent_task_id=self.epic.task_id,
            tasks=[
                {"title": "CSV export for the invoice list", "content_markdown": "Export."},
                {"title": "Zebra quokka telemetry", "content_markdown": "Other."},
            ],
        )

        entry = self._entry(out)
        self.assertEqual(self._named(out), [self.older.task_id])
        self.assertIn(f"{out['tasks'][0]['display_id']} looks like", entry["message"])
        self.assertNotIn(out["tasks"][1]["display_id"], entry["message"])

    def test_a_plan_with_more_than_three_says_how_many_more(self):
        names = ["Avatar upload", "Calendar sync", "Invoice numbering", "Search filters"]
        for name in names:
            self._task(f"{name} for mobile users")

        out = self._mcp(
            "create_task_plan",
            parent_task_id=self.epic.task_id,
            tasks=[{"title": f"{n} for mobile users", "content_markdown": "x."} for n in names],
        )

        self.assertEqual(len(self._named(out)), 3)
        self.assertIn("and 1 more of the new tasks", self._entry(out)["message"])

    def test_a_new_milestone_in_a_plan_is_compared_with_older_milestones(self):
        older = create_milestone(
            self.project, reporter_id=str(self.user.id), title="Q4 launch plan"
        )

        out = self._mcp(
            "create_task_plan",
            milestone={"title": "Q4 launch plan"},
            tasks=[{"title": "Zebra quokka telemetry", "content_markdown": "Step."}],
        )

        self.assertEqual(self._named(out), [older.task_id])
        self.assertIn("the new milestone looks like", self._entry(out)["message"])
        self.assertIn("manage_milestone", self._entry(out)["message"])

    def test_manage_milestone_create_names_a_duplicate(self):
        older = create_milestone(
            self.project, reporter_id=str(self.user.id), title="Q4 launch plan"
        )

        out = self._mcp("manage_milestone", action="create", title="Launch plan for Q4")

        self.assertEqual(self._named(out), [older.task_id])
        self.assertTrue(TaskMaster.objects.filter(task_id=out["task_id"]).exists())

    def test_many_tasks_today_with_no_place_are_counted(self):
        for i in range(organize.MANY_LOOSE_TODAY):
            out = self._create(title=f"Zebra quokka number{i} telemetry{i}")

        entry = self._entry(out, "today_in_project")
        self.assertEqual(entry["candidates"], [])
        made = TaskMaster.objects.filter(project=self.project, is_milestone=False).count()
        self.assertIn(f"{made} tasks were created in this project today", entry["message"])

    def test_a_quiet_day_says_nothing_about_today(self):
        TaskMaster.objects.filter(project=self.project).update(
            ts_created_at=timezone.now() - timedelta(days=3)
        )

        self.assertIsNone(self._entry(self._create(title="Zebra"), "today_in_project"))

    def test_the_in_app_agents_reply_is_unchanged(self):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))

        result = create_task_tool._run(
            {"title": "CSV export for the invoice list", "project_id": self.project.project_id},
            ctx,
        )

        self.assertNotIn("suggestions", result)

    def test_a_failure_never_turns_the_create_into_an_error(self):
        with mock.patch.object(create_task_tool, "tidy_hints", side_effect=RuntimeError("boom")):
            out = self._create(title="CSV export for the invoice list")

        self.assertTrue(TaskMaster.objects.filter(task_id=out["task_id"]).exists())
        self.assertIsNotNone(self._entry(out, "parent_task"))

    def test_finding_duplicates_is_one_query_however_many_titles(self):
        with self.assertNumQueries(1):
            found = duplicates.find_same_work(
                project_id=self.project.project_id,
                team_id=str(self.team.team_id),
                titles=["CSV export for the invoice list"] + ["Zebra quokka telemetry"] * 19,
            )

        self.assertEqual([len(f) for f in found], [1] + [0] * 19)


class MadeUpTitleTests(_Dupes):
    """The rule's answers on every pair. A change of rule that moves one shows it here."""

    def _wrong(self, group, expected):
        return [
            (a, b)
            for half in (titles.HELD_OUT, titles.TUNING)
            for _language, a, b in half.get(group, [])
            if bool(duplicates.same_work(duplicates.title_key(a), duplicates.title_key(b)))
            is not expected
        ]

    def test_the_same_words_again_are_found(self):
        self.assertEqual(self._wrong("SAME_WORDS", True), [])

    def test_different_jobs_are_not(self):
        self.assertEqual(self._wrong("DIFFERENT", False), [])

    def test_the_same_job_in_other_words_is_missed(self):
        # The known limit of a word rule, pinned so that a change shows.
        self.assertEqual(self._wrong("OTHER_WORDS", False), [])

    def test_the_search_drops_no_pair_the_rule_accepts(self):
        # The database filter and the cheap bound must never hide a match.
        for half in (titles.HELD_OUT, titles.TUNING):
            for _language, older, new in half["SAME_WORDS"]:
                task = self._task(older)
                found = duplicates.find_same_work(
                    project_id=self.project.project_id,
                    team_id=str(self.team.team_id),
                    titles=[new],
                    per_title=50,
                )[0]
                self.assertIn(task.task_id, [f["task_id"] for f in found], (older, new))
                task.delete()


class VerbFormTests(SimpleTestCase):
    """A verb ending in "e" reads as one word with and without its ending (MIP-4291)."""

    def _score(self, a, b):
        return duplicates.same_work(duplicates.title_key(a), duplicates.title_key(b))

    def test_the_forms_of_one_verb_meet(self):
        for one, other in (
            ("refuses", "refusing"),
            ("closes", "closing"),
            ("removes", "removing"),
            ("creates", "creating"),
            ("caches", "caching"),
        ):
            with self.subTest(one):
                self.assertEqual(duplicates._stem(one), duplicates._stem(other))

    def test_the_pair_that_was_missed(self):
        self.assertGreater(
            self._score(
                "Sign-up form refuses email addresses with a plus sign",
                "Fix the sign-up form refusing addresses with a plus sign",
            ),
            0,
        )

    def test_adding_and_removing_stay_two_jobs(self):
        self.assertEqual(
            self._score("Adding the archive button", "Removing the archive button"), 0.0
        )

    def test_short_words_and_theme_keep_their_letters(self):
        self.assertEqual(set(duplicates.title_key("note theme").weights), {"note", "theme"})
        self.assertFalse(duplicates.title_key("note").negated)
