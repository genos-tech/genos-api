"""What the app's task save changes on a milestone's row reaches the milestone (MIP-3193).

A milestone's values live on `MilestoneMaster`; its backing task only mirrors them, so a value
written to the row alone was put back by the next milestone edit. Dates are covered by
`test_task_put_milestone_dates` (MIP-3187).
"""

from unittest.mock import patch

from django.urls import reverse

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_models import TaskMaster
from origin.services.milestone_manage import row_save_changes
from origin.services.milestone_service import create_milestone, sync_backing_task
from origin.services.project_statuses import ensure_project_statuses
from origin.tests.test_base import BaseAPITestCase

BODY = [{"id": "a", "type": "paragraph", "content": [{"type": "text", "text": "Plan"}]}]


class TaskPutMilestoneFieldsTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = self.make_project("Fields", "FLD")
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)
        self.authenticate()
        self.milestone_id = create_milestone(
            self.project, reporter_id=self.user.id, title="M1", priority="Low"
        ).milestone_id
        self.backing = self.milestone().task

    def make_project(self, name, code):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name=name,
            code=code,
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return project

    def milestone(self):
        return MilestoneMaster.objects.get(milestone_id=self.milestone_id)

    def row(self):
        return TaskMaster.objects.get(task_id=self.backing.task_id)

    def put(self, **body):
        return self.client.put(
            reverse("task_create"), {"task_id": self.backing.task_id, **body}, format="json"
        )

    def assignee_ids(self):
        rows = MilestoneAssignees.objects.filter(milestone_id=self.milestone_id)
        return {str(u) for u in rows.values_list("user_id", flat=True)}

    def assert_survives_a_milestone_edit(self, field, value, row_field=None):
        self.assertEqual(getattr(self.milestone(), field), value)
        sync_backing_task(self.milestone())
        self.assertEqual(getattr(self.row(), row_field or field), value)

    def test_each_plain_value_reaches_the_milestone(self):
        link = [{"id": "1", "url": "https://example.com/a", "title": "Doc"}]
        tags = [{"tagName": "one"}]
        sent = {
            "title": "Renamed",
            "status": "WIP",
            "priority": "High",
            "effort_level": "Moderate",
            "status_code": 2,
            "priority_code": 3,
            "effort_level_code": 4,
            "tags": tags,
            "links": link,
        }
        res = self.put(**sent)
        self.assertEqual(res.status_code, 200, res.data)
        for field, value in sent.items():
            self.assert_survives_a_milestone_edit(field, value)

    def test_the_description_reaches_the_milestone(self):
        res = self.put(content=BODY)
        self.assertEqual(res.status_code, 200, res.data)
        self.assert_survives_a_milestone_edit("description", BODY, row_field="content")

    def test_the_reporter_reaches_the_milestone(self):
        res = self.put(reporter=str(self.user2.id))
        self.assertEqual(res.status_code, 200, res.data)
        self.assert_survives_a_milestone_edit("reporter_id", self.user2.id)

    def test_an_assignee_replaces_the_milestone_assignees(self):
        res = self.put(assignee=str(self.user2.id))
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.assignee_ids(), {str(self.user2.id)})
        self.assertEqual(self.row().assignee_id, self.user2.id)
        self.assertEqual(str(res.data["task"]["assignee"]), str(self.user2.id))

        res = self.put(assignee="")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.assignee_ids(), set())
        # With nobody assigned the row shows the reporter, as after a milestone edit.
        self.assertEqual(self.row().assignee_id, self.user.id)

    def test_closing_closes_the_milestone(self):
        res = self.put(status="Closed")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.milestone().status, "Closed")
        self.assertEqual(res.data["task"]["status"], "Closed")

    def test_the_project_status_reaches_the_milestone(self):
        ensure_project_statuses(self.project)
        review = self.project.project_statuses.get(builtin_key="WIP")
        res = self.put(custom_status=review.pk)
        self.assertEqual(res.status_code, 200, res.data)
        milestone = self.milestone()
        self.assertEqual((milestone.status, milestone.custom_status_id), ("WIP", review.pk))
        self.assertEqual(self.row().custom_status_id, review.pk)

    def test_a_sprint_reaches_the_milestone_and_its_tasks(self):
        sprint = Sprint.objects.create(
            team=self.team,
            project=self.project,
            name="S1",
            sequence_number=1,
            start_date="2027-01-04",
            end_date="2027-01-15",
        )
        child = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="child",
            status="Open",
            milestone_id=self.milestone_id,
            parent_task_id=self.backing.task_id,
        )
        res = self.put(sprint=sprint.pk)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.milestone().sprint_id, sprint.pk)
        child.refresh_from_db()
        self.assertEqual(child.sprint_id, sprint.pk)

    def test_a_sprint_of_another_project_is_refused(self):
        other = self.make_project("Other", "OTH")
        sprint = Sprint.objects.create(
            team=self.team,
            project=other,
            name="S1",
            sequence_number=1,
            start_date="2027-01-04",
            end_date="2027-01-15",
        )
        res = self.put(sprint=sprint.pk)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIsNone(self.row().sprint_id)
        self.assertIsNone(self.milestone().sprint_id)

    def test_restating_the_row_writes_nothing_to_the_milestone(self):
        # A row that had already drifted: a full save echoing it is not a change.
        MilestoneMaster.objects.filter(milestone_id=self.milestone_id).update(
            title="Newer", status="WIP", priority="High"
        )
        stamp = self.milestone().ts_updated_at
        res = self.put(
            title="M1",
            status="Open",
            priority="Low",
            assignee=str(self.user.id),
            reporter=str(self.user.id),
            project=self.project.project_id,
            milestone=self.milestone_id,
            parent_task_id=None,
            tags=[],
            links=[],
        )
        self.assertEqual(res.status_code, 200, res.data)
        milestone = self.milestone()
        self.assertEqual(
            (milestone.title, milestone.status, milestone.priority), ("Newer", "WIP", "High")
        )
        self.assertEqual(milestone.ts_updated_at, stamp)
        self.assertEqual(self.assignee_ids(), set())

    def test_a_null_milestone_keeps_the_row_linked(self):
        res = self.put(milestone=None)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.row().milestone_id, self.milestone_id)

    def test_what_the_task_save_cannot_set_is_refused(self):
        other_project = self.make_project("Other", "OTH")
        other = create_milestone(self.project, reporter_id=self.user.id, title="M2")
        for body in (
            {"project": other_project.project_id},
            {"milestone": other.milestone_id},
            {"parent_task_id": other.task_id},
        ):
            with self.subTest(body=body):
                res = self.put(title="Not saved", **body)
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["code"], "milestone_place")
                row = self.row()
                self.assertEqual(
                    (row.title, row.project_id, row.milestone_id, row.parent_task_id),
                    ("M1", self.project.project_id, self.milestone_id, None),
                )

    def test_someone_outside_the_project_cannot_change_the_milestone(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).delete()
        # A teammate who is not on the project can open the row once it is theirs.
        TaskMaster.objects.filter(task_id=self.backing.task_id).update(assignee=self.user2)
        self.client.force_authenticate(user=self.user2)
        res = self.put(title="Theirs")
        self.assertEqual(res.status_code, 403, res.data)
        self.assertEqual((self.milestone().title, self.row().title), ("M1", "M1"))

    def test_a_milestone_moved_during_the_save_takes_nothing(self):
        other = self.make_project("Other", "OTH")

        def move_then_compare(task, sent):
            MilestoneMaster.objects.filter(milestone_id=self.milestone_id).update(project=other)
            return row_save_changes(task, sent)

        with patch("origin.views.task.task_views.row_save_changes", move_then_compare):
            res = self.put(title="Too late")
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual((self.milestone().title, self.row().title), ("M1", "M1"))
