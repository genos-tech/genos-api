"""`GET /api/v2/task/getProjectTasks/`: a constant number of queries (MIP-1416).

The task table, the board, the dashboard and the task diagram all load a project's tasks
through this view, and the diagram does it on every open. Each row's `displayId`
(`MIP-123`) reads `task.project.code`, and the queryset joined only the assignee, so every
row cost one more query: 3,004 queries for a 3,000-task project, measured locally. In
production each of them is a round trip to the database, which is what made the first
open of a big project's diagram take about 7 seconds (Ken, 2026-11-12: MIP-682, in a
project of 1,302 tasks). Later opens were fast only because the response is cached per
project for 5 minutes, until the next task write in that project.

The test counts the queries of a cache MISS for N tasks and for 2N tasks: they must be
equal. It also pins `displayId`, so the join cannot change what the client receives.
"""

from datetime import date, timedelta

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v2/task/getProjectTasks/"


class ProjectTasksQueryCountTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Website Redesign",
            code="WRD",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.client.force_authenticate(user=self.user)
        self._number = 0

    def add_tasks(self, n):
        rows = []
        for _ in range(n):
            self._number += 1
            rows.append(
                TaskMaster(
                    team=self.team,
                    project=self.project,
                    reporter=self.user,
                    assignee=self.user2 if self._number % 2 else self.user,
                    title=f"Task {self._number}",
                    status="Open",
                    project_task_number=self._number,
                )
            )
        TaskMaster.objects.bulk_create(rows)

    def cold_get(self):
        """One request on a cache miss: the path that is paid after every task write."""
        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                URL, {"team_id": str(self.team.team_id), "project_id": self.project.project_id}
            )
        self.assertEqual(response.status_code, 200, response.content)
        return len(ctx), response.json()["data"]["tasks"]

    def test_the_query_count_does_not_grow_with_the_number_of_tasks(self):
        self.add_tasks(10)
        few, rows_few = self.cold_get()
        self.add_tasks(10)
        many, rows_many = self.cold_get()
        self.assertEqual(len(rows_few), 10)
        self.assertEqual(len(rows_many), 20)
        self.assertEqual(few, many, "a query per task is back (see the module docstring)")

    def test_every_row_still_carries_its_display_id(self):
        self.add_tasks(3)
        _, rows = self.cold_get()
        self.assertEqual(sorted(r["displayId"] for r in rows), ["WRD-1", "WRD-2", "WRD-3"])

    def test_the_row_is_exactly_what_it_was_before_only_limited_the_columns(self):
        """MIP-2728: the view loads only the columns its row reads. The row itself must not move:
        every key, an assignee and an unassigned task, tags, a due date, custom fields."""
        TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user,
            assignee=self.user2,
            title="Full",
            status="Open",
            priority="High",
            effort_level="Low",
            project_task_number=7,
            due_date=date.today() + timedelta(days=3),
            start_date=date.today(),
            tags=[{"tagName": "api"}, {"tagName": "perf"}],
            custom_field_values={"7": "x"},
        )
        TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user,
            title="Bare",
            status="Open",
            project_task_number=8,
        )
        _, rows = self.cold_get()
        by_title = {r["title"]: r for r in rows}
        full, bare = by_title["Full"], by_title["Bare"]

        keys = {
            "id", "displayId", "title", "priority", "effortLevel", "createdDate", "updatedAt",
            "lastProgressAt", "dueDate", "startDate", "daysLeft", "status", "customStatusId",
            "assigneeId", "assigneeEmail", "assigneeName", "assigneeImgPath", "parentTaskId",
            "rootTaskId", "threadId", "tags", "concatTags", "teamId", "projectId", "isMilestone",
            "milestoneId", "sprintId", "customFieldValues", "isDeleted",
        }  # fmt: skip
        self.assertEqual(set(full), keys)
        self.assertEqual(set(bare), keys)

        self.assertEqual(full["displayId"], "WRD-7")
        self.assertEqual((full["priority"], full["effortLevel"]), ("High", "Low"))
        self.assertEqual(full["dueDate"], str(date.today() + timedelta(days=3)))
        self.assertEqual(full["daysLeft"], 3)
        self.assertEqual(str(full["assigneeId"]), str(self.user2.id))
        self.assertEqual(full["assigneeEmail"], self.user2.email)
        self.assertEqual(full["assigneeName"], self.user2.username)
        self.assertEqual(full["tags"], [{"tagName": "api"}, {"tagName": "perf"}])
        self.assertEqual(full["concatTags"], "/api/perf/")
        self.assertEqual(full["customFieldValues"], {"7": "x"})
        self.assertEqual(full["projectId"], self.project.project_id)
        self.assertEqual(full["teamId"], str(self.team.team_id))
        self.assertIs(full["isDeleted"], False)

        self.assertEqual(bare["displayId"], "WRD-8")
        self.assertIsNone(bare["assigneeId"])
        self.assertIsNone(bare["assigneeEmail"])
        self.assertIsNone(bare["assigneeName"])
        self.assertIsNone(bare["dueDate"])
        self.assertIsNone(bare["daysLeft"])
        self.assertEqual(bare["tags"], [])
        self.assertEqual(bare["concatTags"], "//")
        self.assertEqual(bare["customFieldValues"], {})

    def test_a_delta_is_also_a_constant_number_of_queries_and_carries_tombstones(self):
        self.add_tasks(5)
        TaskMaster.objects.filter(title="Task 2").update(is_deleted=True)

        def delta():
            cache.clear()
            since = (timezone.now() - timedelta(days=1)).isoformat()
            with CaptureQueriesContext(connection) as ctx:
                response = self.client.get(
                    URL,
                    {
                        "team_id": str(self.team.team_id),
                        "project_id": self.project.project_id,
                        "since": since,
                    },
                )
            self.assertEqual(response.status_code, 200, response.content)
            return len(ctx), response.json()["data"]

        few, data_few = delta()
        self.add_tasks(10)
        many, data_many = delta()
        self.assertEqual(few, many, "a query per task is back on the delta path")
        self.assertEqual(len(data_few["tasks"]), 5)
        self.assertEqual(len(data_many["tasks"]), 15)
        deleted = [r for r in data_few["tasks"] if r["isDeleted"]]
        self.assertEqual([r["title"] for r in deleted], ["Task 2"])
        self.assertEqual(data_few["totalCount"], 4)
