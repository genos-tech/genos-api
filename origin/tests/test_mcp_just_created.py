"""MIP-4275: a second AI session is told about the task the first one filed minutes ago.

Two ways it finds out, both over the real MCP endpoint:

  * `search_workspace`: the index is filled by a job every 10 minutes, so the answer also lists
    the just-made tasks whose titles match, read from the database (`just_created`);
  * the `duplicate` hint of a plan or a new milestone, which now applies the rule for tasks made
    minutes ago, as `create_task` already did.

The search backend is a stub that finds nothing, as the index does for a task made just now.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.utils import timezone

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import search_kb
from origin.search_engine.agent.tools.base import ToolContext
from origin.services.milestone_service import create_milestone
from origin.tests.test_mcp_task_organize_suggestions import _Board
from origin.views.public.mcp import just_created

#: What the two sessions filed for one bug (found while filming, 2027-01-02).
FIRST = "Sign-up form refuses email addresses with a plus sign"
SECOND = "Fix the sign-up form refusing addresses with a plus sign"


class _JustMade(_Board):
    def setUp(self):
        super().setUp()
        self.n = 100  # clear of the numbers a new milestone takes

    def _search(self, query, hits=(), **arguments):
        results = {"results": list(hits)}
        with mock.patch.object(search_kb, "search", return_value=results):
            return self._result(self._call("search_workspace", {"query": query, **arguments}))

    def _listed(self, query, **arguments):
        out = self._search(query, **arguments)["structuredContent"]
        return [row["task_id"] for row in out.get("just_created", [])]

    def _made_ago(self, task, minutes):
        then = timezone.now() - timedelta(minutes=minutes)
        TaskMaster.objects.filter(task_id=task.task_id).update(ts_created_at=then)


class SearchListsJustCreatedTests(_JustMade):
    def test_a_task_the_index_does_not_hold_yet_is_listed(self):
        first = self._task(FIRST)

        result = self._search(FIRST)

        out = result["structuredContent"]
        self.assertEqual(out["matches"], [])
        [row] = out["just_created"]
        self.assertEqual(
            {k: row[k] for k in ("task_id", "display_id", "title", "status", "project_id")},
            {
                "task_id": first.task_id,
                "display_id": first.display_id,
                "title": FIRST,
                "status": "Open",
                "project_id": self.project.project_id,
            },
        )
        self.assertEqual(row["created"], "just now")
        self.assertIn("also match: see `just_created`", result["content"][0]["text"])

    def test_other_words_for_the_same_bug_find_it(self):
        first = self._task(FIRST)

        self.assertEqual(self._listed(SECOND), [first.task_id])
        self.assertEqual(self._listed("sign up bug plus sign"), [first.task_id])
        self.assertEqual(self._listed("apostrophe"), [])
        self.assertEqual(self._listed("shipping box quotes"), [])

    def test_one_shared_word_of_a_longer_query_is_not_enough(self):
        self._task(FIRST)

        self.assertEqual(self._listed("plus pricing table"), [])

    def test_a_japanese_title_is_found(self):
        task = self._task("招待メールが届かない不具合")

        self.assertEqual(self._listed("招待メールが届かない"), [task.task_id])

    def test_only_tasks_made_in_the_last_30_minutes(self):
        first = self._task(FIRST)
        self._made_ago(first, 29)
        self.assertEqual(self._listed(FIRST), [first.task_id])
        self._made_ago(first, 31)

        result = self._search(FIRST)

        self.assertNotIn("just_created", result["structuredContent"])
        self.assertNotIn("just_created", result["content"][0]["text"])

    def test_a_task_the_search_found_is_not_listed_twice(self):
        first = self._task(FIRST)
        hit = {
            "entity_type": "task",
            "entity_id": f"task:{first.task_id}",
            "task_id": str(first.task_id),
            "title": FIRST,
            "chunks": [],
        }

        out = self._search(FIRST, hits=[hit])["structuredContent"]

        self.assertEqual(len(out["matches"]), 1)
        self.assertNotIn("just_created", out)

    def test_deleted_and_unsubmitted_tasks_are_not_listed(self):
        gone = self._task(FIRST)
        draft = self._task(SECOND)
        TaskMaster.objects.filter(task_id=gone.task_id).update(is_deleted=True)
        TaskMaster.objects.filter(task_id=draft.task_id).update(is_init_task=True)

        self.assertEqual(self._listed(FIRST), [])

    def test_a_task_of_a_project_the_caller_is_not_on_is_not_listed(self):
        closed = ProjectMaster.objects.create(
            team=self.team,
            project_name="Closed",
            code="CLS",
            owner=self.user2,
            project_system_user=self.user2,
        )
        ProjectMembers.objects.create(team=self.team, project=closed, attendee=self.user2)
        hidden = TaskMaster.objects.create(
            team=self.team, project=closed, reporter=self.user2, title=FIRST, status="Open"
        )

        self.assertEqual(self._listed(FIRST), [])
        # Its assignee may open it, so they are told.
        TaskMaster.objects.filter(task_id=hidden.task_id).update(assignee=self.user)
        self.assertEqual(self._listed(FIRST), [hidden.task_id])

    def test_the_searchs_narrowing_arguments_apply(self):
        first = self._task(FIRST)
        project = self.project.project_id

        self.assertEqual(self._listed(FIRST, project_id=project), [first.task_id])
        self.assertEqual(self._listed(FIRST, project_id=self.other_project.project_id), [])
        self.assertEqual(self._listed(FIRST, entity_types=["task"]), [first.task_id])
        self.assertEqual(self._listed(FIRST, entity_types=["note", "chat"]), [])
        self.assertEqual(self._listed(FIRST, entity_types=["milestone"]), [])
        self.assertEqual(self._listed(FIRST, note_tags=["Decision"]), [])
        self.assertEqual(self._listed(FIRST, person_id=str(self.user.id)), [first.task_id])
        self.assertEqual(self._listed(FIRST, person_id=str(self.user2.id)), [])
        self.assertEqual(self._listed(FIRST, person_id="nobody"), [])
        self.assertEqual(self._listed(FIRST, updated_after="2000-01-01"), [first.task_id])
        self.assertEqual(self._listed(FIRST, updated_before="2000-01-01"), [])

    def test_a_milestone_scope_and_a_milestones_own_task(self):
        milestone = create_milestone(
            self.project, reporter_id=str(self.user.id), title="Spring launch"
        )
        inside = self._task(FIRST)
        TaskMaster.objects.filter(task_id=inside.task_id).update(milestone=milestone)
        self._task(SECOND)  # the same words, outside the milestone

        self.assertEqual(self._listed(FIRST, milestone_id=milestone.milestone_id), [inside.task_id])
        self.assertEqual(
            self._listed("Spring launch", entity_types=["milestone"]), [milestone.task_id]
        )
        self.assertEqual(self._listed("Spring launch", entity_types=["task"]), [])

    def test_the_five_best_matches(self):
        exact = self._task(FIRST)
        for n in range(7):
            self._task(f"Plus sign in the sign-up form, case {n}")

        listed = self._listed(FIRST)

        self.assertEqual(len(listed), just_created.MAX_ROWS)
        self.assertEqual(listed[0], exact.task_id)

    def test_one_query_however_many_tasks(self):
        for n in range(20):
            self._task(f"{FIRST} {n}")
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id), surface="mcp")
        with self.assertNumQueries(1):
            self.assertTrue(just_created._rows({"query": FIRST}, ctx, set()))

    def test_a_failed_lookup_leaves_the_search_answer(self):
        self._task(FIRST)

        with mock.patch.object(just_created, "_rows", side_effect=RuntimeError("boom")):
            out = self._search(FIRST)["structuredContent"]

        self.assertEqual(out, {"matches": []})


class MoreCasesFromFilmingTests(_JustMade):
    """Two more real pairs (2027-01-02): the second session searched the same words both times."""

    QUERY = "sign-up form refuses short name"

    def test_the_search_shows_what_the_first_session_filed(self):
        for title in (
            'Sign-up form refuses short names such as "Bo"',
            "Sign-up form refuses names shorter than three letters",
        ):
            with self.subTest(title=title):
                task = self._task(title)
                self.assertEqual(self._listed(self.QUERY), [task.task_id])
                task.delete()

    def test_a_plan_with_the_same_bug_is_told(self):
        first = self._create(title='Sign-up form refuses short names such as "Bo"')

        out = self._result(
            self._call(
                "create_task_plan",
                {
                    "project_id": self.project.project_id,
                    "tasks": [
                        {
                            "title": "Sign-up form refuses short names like Bo",
                            "content_markdown": "x.",
                        }
                    ],
                },
            )
        )["structuredContent"]

        [entry] = [s for s in out["suggestions"] if s["kind"] == "duplicate"]
        self.assertEqual([c["task_id"] for c in entry["candidates"]], [first["task_id"]])


class PlanAndMilestoneDuplicateTests(_JustMade):
    def _mcp(self, tool, **arguments):
        arguments.setdefault("project_id", self.project.project_id)
        return self._result(self._call(tool, arguments))["structuredContent"]

    @staticmethod
    def _named(out):
        return [
            c["task_id"]
            for s in out.get("suggestions", [])
            if s["kind"] == "duplicate"
            for c in s["candidates"]
        ]

    def _plan(self):
        """The second session: the same bug as one task of its plan."""
        return self._mcp(
            "create_task_plan",
            tasks=[
                {"title": "Announce to the waiting list", "content_markdown": "x."},
                {"title": SECOND, "content_markdown": "x."},
            ],
        )

    def test_the_first_session_files_one_task_and_the_second_a_plan(self):
        first = self._create(title=FIRST)

        out = self._plan()

        self.assertEqual(self._named(out), [first["task_id"]])

    def test_the_same_once_the_first_session_has_closed_it(self):
        first = self._create(title=FIRST)
        TaskMaster.objects.filter(task_id=first["task_id"]).update(status="Closed")

        self.assertEqual(self._named(self._plan()), [first["task_id"]])

    def test_not_after_30_minutes(self):
        # Alike enough for a task made minutes ago, not for an older one.
        reworded = "Sign-up form refuses plus sign email from invite links"
        first = self._create(title=FIRST)

        def plan():
            return self._mcp(
                "create_task_plan", tasks=[{"title": reworded, "content_markdown": "x."}]
            )

        self._made_ago(TaskMaster.objects.get(task_id=first["task_id"]), 31)
        self.assertEqual(self._named(plan()), [])
        TaskMaster.objects.exclude(task_id=first["task_id"]).filter(title=reworded).delete()
        self._made_ago(TaskMaster.objects.get(task_id=first["task_id"]), 5)
        self.assertEqual(self._named(plan()), [first["task_id"]])

    def test_a_new_milestone_worded_differently(self):
        older = create_milestone(self.project, reporter_id=str(self.user.id), title=FIRST)

        out = self._mcp("manage_milestone", action="create", title=SECOND)

        self.assertEqual(self._named(out), [older.task_id])
