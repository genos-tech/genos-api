"""A date the app's task save sets on a milestone's row reaches the milestone (MIP-3187).

A milestone's dates live on `MilestoneMaster`; its backing task only mirrors them. `PUT /task/`
wrote the row alone, so the milestone kept its old date and its next edit put it back on the row.
"""

from datetime import date

from django.urls import reverse

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.tests.test_base import BaseAPITestCase


class TaskPutMilestoneDatesTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Dates",
            code="DAT",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.authenticate()
        res = self.client.post(
            reverse("milestone_create"),
            {
                "project_id": self.project.project_id,
                "title": "M1",
                "start_date": "2027-01-04",
                "due_date": "2027-01-15",
            },
            format="json",
        )
        self.milestone_id = res.data["milestone"]["milestoneId"]
        self.backing = self.milestone().task

    def milestone(self):
        return MilestoneMaster.objects.get(milestone_id=self.milestone_id)

    def put(self, **body):
        return self.client.put(
            reverse("task_create"), {"task_id": self.backing.task_id, **body}, format="json"
        )

    def assert_dates(self, start, due):
        milestone = self.milestone()
        self.backing.refresh_from_db()
        self.assertEqual((milestone.start_date, milestone.due_date), (start, due))
        self.assertEqual((self.backing.start_date, self.backing.due_date), (start, due))

    def test_both_dates_reach_the_milestone(self):
        res = self.put(start_date="2027-01-06", due_date="2027-01-20")
        self.assertEqual(res.status_code, 200, res.data)
        self.assert_dates(date(2027, 1, 6), date(2027, 1, 20))

    def test_clearing_reaches_the_milestone(self):
        res = self.put(start_date=None, due_date=None)
        self.assertEqual(res.status_code, 200, res.data)
        self.assert_dates(None, None)

    def test_a_date_save_keeps_the_rest_of_the_same_save(self):
        res = self.put(title="Renamed on the row", due_date="2027-01-20")
        self.assertEqual(res.status_code, 200, res.data)
        self.backing.refresh_from_db()
        self.assertEqual(self.backing.title, "Renamed on the row")
        self.assertEqual(self.milestone().due_date, date(2027, 1, 20))

    def test_restating_the_row_date_leaves_the_milestone_alone(self):
        # A row that had already drifted: a full save echoing it is not a change.
        MilestoneMaster.objects.filter(milestone_id=self.milestone_id).update(
            due_date=date(2027, 2, 1)
        )
        res = self.put(title="M1", start_date="2027-01-04", due_date="2027-01-15")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.milestone().due_date, date(2027, 2, 1))

    def test_someone_outside_the_project_cannot_change_the_milestone_dates(self):
        # A teammate who is not on the project can open the row once it is theirs.
        self.backing.assignee = self.user2
        self.backing.save(update_fields=["assignee", "ts_updated_at"])
        self.client.force_authenticate(user=self.user2)
        res = self.put(due_date="2027-01-20")
        self.assertEqual(res.status_code, 403, res.data)
        self.assert_dates(date(2027, 1, 4), date(2027, 1, 15))
