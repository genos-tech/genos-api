"""MIP-2758: a task list reads each distinct assignee and project once, not once per row."""

from __future__ import annotations

from django.db import connection
from django.db.models import Q
from django.test.utils import CaptureQueriesContext

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase
from origin.views.task.task_views import _team_task_rows


class SharedRowRelations(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="P",
            code="SH",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        for number, assignee in enumerate((self.user, self.user, self.user2, None), start=1):
            TaskMaster.objects.create(
                team=self.team,
                project=self.project,
                title=f"t{number}",
                status="Open",
                assignee=assignee,
                project_task_number=number,
            )

    def test_rows_of_one_person_and_one_project_share_the_objects(self):
        with CaptureQueriesContext(connection) as ctx:
            rows = list(_team_task_rows(Q(project=self.project)))
            names = [(t.display_id, t.assignee and t.assignee.username) for t in rows]
        self.assertEqual(len(ctx.captured_queries), 3)  # tasks, assignees, projects
        self.assertEqual(len(names), 4)
        self.assertEqual(len({id(t.project) for t in rows}), 1)
        self.assertEqual(len({id(t.assignee) for t in rows if t.assignee}), 2)

    def test_an_assignee_who_was_deactivated_is_still_named(self):
        type(self.user2).objects.filter(pk=self.user2.pk).update(is_active=False)
        res = self.client.get(
            "/api/v2/task/getProjectTasks/",
            {"team_id": str(self.team.team_id), "project_id": self.project.project_id},
        )
        by_title = {row["title"]: row for row in res.json()["data"]["tasks"]}
        self.assertEqual(by_title["t3"]["assigneeName"], self.user2.username)
        self.assertEqual(by_title["t3"]["displayId"], "SH-3")
        self.assertIsNone(by_title["t4"]["assigneeId"])
