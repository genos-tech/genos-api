"""`getMyAssignedTasks`: the first screen of the phone app's Tasks tab.

`statuses` narrows it to what is still to do, by the status a task READS as: one under a
finished parent or milestone is finished, as in the web app's lists. The answer without
`statuses` keeps every task and its own status.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v2/task/getMyAssignedTasks/"
ACTIVE = "Open,WIP,Blocked,Pending"


class MyAssignedTasksTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Kiosk", code="KSK", owner=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.authenticate(self.user)

    def task(self, title, status="Open", **over):
        fields = {
            "team": self.team,
            "project": self.project,
            "reporter": self.user,
            "assignee": self.user,
            **over,
        }
        return TaskMaster.objects.create(title=title, status=status, **fields)

    def rows(self, statuses=None):
        query = {"team_id": str(self.team.team_id)}
        if statuses is not None:
            query["statuses"] = statuses
        res = self.client.get(URL, query)
        self.assertEqual(res.status_code, 200, res.content)
        return {row["title"]: row for row in res.json()}

    def test_only_the_statuses_that_were_asked_for(self):
        for status in ("Open", "WIP", "Blocked", "Pending", "Closed", "Rejected"):
            self.task(status, status)
        self.task("someone else's", assignee=self.user2)
        self.assertEqual(set(self.rows(ACTIVE)), {"Open", "WIP", "Blocked", "Pending"})
        self.assertEqual(set(self.rows("Closed,Rejected")), {"Closed", "Rejected"})

    def test_a_task_under_a_finished_parent_or_milestone_is_finished(self):
        parent = self.task("parent", "Closed", assignee=self.user2)
        middle = self.task("middle", assignee=self.user2, parent_task_id=parent.task_id)
        self.task("deep", parent_task_id=middle.task_id)
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="m", status="Rejected"
        )
        self.task(
            "milestone", "Rejected", assignee=self.user2, is_milestone=True, milestone=milestone
        )
        self.task("in the milestone", milestone=milestone)
        self.task("free")
        self.assertEqual(set(self.rows(ACTIVE)), {"free"})
        finished = self.rows("Closed,Rejected")
        self.assertEqual(set(finished), {"deep", "in the milestone"})
        # The row still says the task's own status.
        self.assertEqual(finished["deep"]["status"], "Open")

    def test_deleted_tasks_stay_out(self):
        self.task("gone", "Deleted", is_deleted=True)
        # Deleted without its status being changed.
        self.task("gone too", is_deleted=True)
        self.assertEqual(self.rows(ACTIVE), {})

    def test_a_task_whose_project_was_deleted_is_listed(self):
        """It answered 500."""
        self.task("orphan", project=None)
        for statuses in (None, ACTIVE):
            row = self.rows(statuses)["orphan"]
            self.assertEqual((row["projectId"], row["projectName"]), (None, None))

    def test_what_a_list_needs_to_draw_a_row(self):
        task = self.task("Order paper")
        row = self.rows(ACTIVE)["Order paper"]
        self.assertEqual(row["id"], task.task_id)
        self.assertEqual(row["projectId"], self.project.project_id)
        self.assertEqual(row["projectName"], "Kiosk")
        self.assertIs(row["isMilestone"], False)
        self.assertIsNone(row["milestoneId"])

    def test_without_statuses_nothing_is_left_out(self):
        parent = self.task("parent", "Closed")
        self.task("child", parent_task_id=parent.task_id)
        self.assertEqual(
            {t: r["status"] for t, r in self.rows().items()}, {"parent": "Closed", "child": "Open"}
        )

    def test_an_unknown_status_is_an_error(self):
        for statuses in ("Doing", ""):
            res = self.client.get(URL, {"team_id": str(self.team.team_id), "statuses": statuses})
            self.assertEqual(res.status_code, 400)

    def test_the_query_count_does_not_grow(self):
        def queries():
            with CaptureQueriesContext(connection) as ctx:
                self.rows(ACTIVE)
            return len(ctx)

        self.task("first")
        self.rows(ACTIVE)
        few = queries()
        for n in range(12):
            self.task(f"task {n}")
        self.assertEqual(queries(), few)
