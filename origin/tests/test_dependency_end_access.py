"""MIP-3941: `get_task_blockers` and `get_my_blockers` name the other end of an edge only when the
caller may open that task. An end in a project follows project membership; an end with no project is
open to its assignee and its reporter (`LabelAccess.task_readable`)."""

from __future__ import annotations

import json

from origin.models.common.team_models import TeamMaster
from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.search_engine.agent.tools import REGISTRY
from origin.tests.test_task_ancestry import AncestryBase

TITLE = "Standalone end"


class ProjectlessEndTests(AncestryBase):
    def setUp(self):
        super().setUp()
        self.mine = self.make("mine")

    def standalone(self, *, assignee=None, reporter=None, team=None):
        return TaskMaster.objects.create(
            team=team or self.team,
            title=TITLE,
            status="Open",
            assignee=assignee or self.user2,
            reporter=reporter or self.user2,
        )

    def link(self, blocker, blocked):
        TaskDependency.objects.create(blocker_task=blocker, blocked_task=blocked, team=self.team)

    def run_tool(self, name):
        args = {"task_id": self.mine.task_id} if name == "get_task_blockers" else {}
        return REGISTRY[name].run(args, self.ctx)

    def ends(self, name):
        """The task ids named as blockers of `mine` and as blocked by it."""
        result = self.run_tool(name)
        if name == "get_task_blockers":
            blockers, blocked = result["blocked_by"], result["blocking"]
        else:
            blockers = [e for r in result["blocked_on_me"] for e in r["blocked_by"]]
            blocked = [e for r in result["blocking_others"] for e in r["blocking"]]
        return {e["task_id"] for e in blockers}, {e["task_id"] for e in blocked}, result

    def assert_both_ends(self, *, listed, **standalone):
        blocker, blocked = self.standalone(**standalone), self.standalone(**standalone)
        self.link(blocker, self.mine)
        self.link(self.mine, blocked)
        for name in ("get_task_blockers", "get_my_blockers"):
            with self.subTest(tool=name):
                blockers, waiting, result = self.ends(name)
                if listed:
                    self.assertEqual((blockers, waiting), ({blocker.task_id}, {blocked.task_id}))
                    self.assertEqual(result["redacted_count"], 0)
                else:
                    self.assertEqual((blockers, waiting), (set(), set()))
                    self.assertEqual(result["redacted_count"], 2)
                    self.assertNotIn(TITLE, json.dumps(result, default=str))

    def test_another_persons_task_with_no_project_is_counted_not_named(self):
        self.assert_both_ends(listed=False)

    def test_the_assignee_of_a_task_with_no_project_reads_it(self):
        self.assert_both_ends(listed=True, assignee=self.user)

    def test_the_reporter_of_a_task_with_no_project_reads_it(self):
        self.assert_both_ends(listed=True, reporter=self.user)

    def test_a_task_with_no_project_of_another_team_is_counted_not_named(self):
        other = TeamMaster.objects.create(team_name="Elsewhere", owner=self.user2)
        self.assert_both_ends(listed=False, team=other, assignee=self.user)
