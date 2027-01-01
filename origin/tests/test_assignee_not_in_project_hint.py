"""MIP-4177: an AI app that assigns somebody outside the project is told, and told they can be
added. The write is never refused, and nothing changes for the in-app agent."""

from dataclasses import replace

from origin.models.common.team_models import TeamMembers
from origin.models.common.user_models import CustomUser
from origin.search_engine.agent.tools.assign_task import ASSIGN_TASK
from origin.search_engine.agent.tools.create_task import CREATE_TASK
from origin.search_engine.agent.tools.create_task_plan import CREATE_TASK_PLAN
from origin.search_engine.agent.tools.update_tasks_bulk import UPDATE_TASKS_BULK
from origin.tests.test_milestone_assignment_notice import MilestoneNoticeBase


class AssigneeNotInProjectHintTests(MilestoneNoticeBase):
    def setUp(self):
        super().setUp()
        self.mcp = replace(self.ctx, surface="mcp")
        self.teammate = CustomUser.objects.create_user(
            email="mate@example.com", username="teammate", password="x"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.teammate)

    def create(self, user, ctx=None):
        return CREATE_TASK.run(
            {
                "project_id": self.project.project_id,
                "title": "A task",
                "assignee_id": str(user.id),
            },
            ctx or self.mcp,
        )

    def hints(self, result):
        return [s for s in result.get("suggestions", []) if s["kind"] == "not_in_project"]

    def test_create_assigns_and_says_they_can_be_added(self):
        out = self.create(self.teammate)

        self.assertEqual(out["assignee_id"], str(self.teammate.id))
        (hint,) = self.hints(out)
        self.assertEqual(hint["user_ids"], [str(self.teammate.id)])
        self.assertEqual(hint["project_id"], self.project.project_id)
        self.assertIn("manage_project_members", hint["message"])
        self.assertNotIn("teammate", hint["message"])

    def test_a_member_gets_no_hint(self):
        self.assertEqual(self.hints(self.create(self.user3)), [])

    def test_the_in_app_agents_reply_is_unchanged(self):
        self.assertEqual(self.hints(self.create(self.teammate, self.ctx)), [])

    def test_assign_task_a_task_and_a_milestone(self):
        task_id = self.create(self.user3)["task_id"]
        for target in (task_id, self.milestone.task_id):
            out = ASSIGN_TASK.run(
                {"task_id": target, "assignee_id": str(self.teammate.id)}, self.mcp
            )
            self.assertEqual(out["assignee_id"], str(self.teammate.id))
            self.assertEqual(len(self.hints(out)), 1)

    def test_one_hint_for_a_whole_plan(self):
        out = CREATE_TASK_PLAN.run(
            {
                "project_id": self.project.project_id,
                "tasks": [
                    {"title": "One", "assignee_id": str(self.teammate.id)},
                    {"title": "Two", "assignee_id": str(self.teammate.id)},
                    {"title": "Three", "assignee_id": str(self.user3.id)},
                ],
            },
            self.mcp,
        )
        (hint,) = self.hints(out)
        self.assertEqual(hint["user_ids"], [str(self.teammate.id)])

    def test_bulk_reassign(self):
        task_id = self.create(self.user3)["task_id"]
        out = UPDATE_TASKS_BULK.run(
            {
                "updates": [
                    {"task_id": task_id, "assignee_id": str(self.teammate.id), "rationale": "x"}
                ]
            },
            self.mcp,
        )
        self.assertEqual(len(self.hints(out)), 1)
