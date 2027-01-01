"""A task that has just been created has no history but its creation (MIP-4271).

A tool passes dates to `create()` as the strings the caller sent. A later save of the same
instance compared them with the stored dates, and wrote a "due date changed" row from a date
to the same date. Agent work then counted that row as work on a task nobody had started.
"""

from django.utils import timezone

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.create_task import CREATE_TASK

from .test_base import BaseAPITestCase


class CreationHistory(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Launch",
            code="LAU",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))

    def actions(self, task_id):
        return list(
            TaskActivity.objects.filter(task_id=task_id).values_list("action_type", flat=True)
        )

    def test_a_task_created_with_dates_has_only_its_creation(self):
        today = timezone.now().date().isoformat()
        out = CREATE_TASK.run(
            {
                "title": "Ship it",
                "project_id": self.project.project_id,
                "assignee_id": str(self.user.id),
                "due_date": today,
                "start_date": today,
            },
            self.ctx,
        )

        self.assertEqual(self.actions(out["task_id"]), ["created"])

    def test_saving_a_date_given_as_text_again_is_no_change(self):
        task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user,
            title="Ship it",
            due_date="2027-1-5",
        )
        task.save()

        self.assertEqual(self.actions(task.task_id), ["created"])

    def test_a_real_change_of_a_date_given_as_text_is_still_recorded(self):
        task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user,
            title="Ship it",
            due_date="2027-01-05",
        )
        task.due_date = "2027-01-06"
        task.save()

        row = TaskActivity.objects.get(task=task, action_type="due_date_changed")
        self.assertEqual((row.old_value, row.new_value), ("2027-01-05", "2027-01-06"))
