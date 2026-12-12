"""A project's working days (MIP-3182): Monday to Friday unless its owner or an editor says
otherwise, at least one day, read back by the app's project reads and by `list_projects`."""

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.project.workspace_change_models import WorkspaceChange
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.list_projects import LIST_PROJECTS
from origin.tests.test_base import BaseAPITestCase
from origin.views.public.mcp.list_paging import run_list_projects

PROJECT = "/api/v2/project/"


class ProjectWorkingDaysTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Weekend Shop",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.member_row = ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=self.user2
        )
        self.authenticate(self.user)

    def _put(self, days):
        body = {"project_id": self.project.project_id, "working_days": days}
        return self.client.put(PROJECT, body, format="json")

    def _stored(self):
        return ProjectMaster.objects.get(project_id=self.project.project_id).working_days

    def _list_row(self):
        res = self.client.get(f"/api/v2/project/projects/?team_id={self.team.team_id}")
        return next(r for r in res.data if r["projectId"] == self.project.project_id)

    def test_a_project_works_monday_to_friday_by_default(self):
        self.assertEqual(self._stored(), [1, 2, 3, 4, 5])
        self.assertEqual(self._list_row()["workingDays"], [1, 2, 3, 4, 5])

    def test_the_owner_sets_any_days_and_the_reads_follow(self):
        self.assertEqual(self._list_row()["workingDays"], [1, 2, 3, 4, 5])  # now cached

        res = self._put([7, 6, 6])

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["working_days"], [6, 7])
        self.assertEqual(self._stored(), [6, 7])
        self.assertEqual(self._list_row()["workingDays"], [6, 7])
        profile = self.client.get(
            f"/api/v2/project/?team_id={self.team.team_id}&project_id={self.project.project_id}"
        )
        self.assertEqual(profile.data["workingDays"], [6, 7])

    def test_all_seven_days_is_allowed(self):
        self.assertEqual(self._put([1, 2, 3, 4, 5, 6, 7]).status_code, 200)
        self.assertEqual(self._stored(), [1, 2, 3, 4, 5, 6, 7])

    def test_the_change_is_recorded(self):
        self._put([1, 2, 3, 4, 5, 6])
        row = WorkspaceChange.objects.filter(
            entity_kind="project", entity_id=str(self.project.project_id)
        ).latest("pk")
        self.assertEqual(row.fields, ["working_days"])

    def test_bad_values_are_refused(self):
        for days in ([], [0], [8], [1.5], ["1"], [True], "12345", 5, {"1": True}):
            with self.subTest(days=days):
                res = self._put(days)
                self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(self._stored(), [1, 2, 3, 4, 5])

    def test_an_editor_may_and_a_viewer_may_not(self):
        self.authenticate(self.user2)
        self.assertEqual(self._put([1]).status_code, 403)
        self.assertEqual(self._stored(), [1, 2, 3, 4, 5])

        self.member_row.member_role = "editor"
        self.member_row.save()
        self.assertEqual(self._put([1]).status_code, 200)
        self.assertEqual(self._stored(), [1])

    def test_an_archived_project_is_read_only(self):
        ProjectMaster.objects.filter(project_id=self.project.project_id).update(
            archived_at="2026-01-01T00:00:00Z"
        )
        self.assertGreaterEqual(self._put([1]).status_code, 400)
        self.assertEqual(self._stored(), [1, 2, 3, 4, 5])

    def test_a_create_cannot_set_them(self):
        res = self.client.post(
            PROJECT,
            {"team": str(self.team.team_id), "project_name": "Other", "working_days": [6]},
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)

    def test_list_projects_names_the_days_when_they_are_not_monday_to_friday(self):
        ctx = ToolContext(user_id=str(self.user.id), team_id=str(self.team.team_id))
        for run in (LIST_PROJECTS.run, run_list_projects):
            with self.subTest(run=run.__name__):
                self._put([1, 2, 3, 4, 5])
                self.assertNotIn("working_days", run({}, ctx)["projects"][0])
                self._put([6, 7])
                self.assertEqual(run({}, ctx)["projects"][0]["working_days"], ["Sat", "Sun"])
