"""A project note may belong to no task (the `create_note` tool makes such notes), and the app can
add a note beside it or under it."""

from django.contrib.auth import get_user_model
from django.utils import timezone

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()
URL = "/api/v2/note/task/"


class ProjectNoteNoTaskCreateTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = self._project(self.team, "NTA")
        self.client.force_authenticate(user=self.user)

    def _project(self, team, code, **kwargs):
        project = ProjectMaster.objects.create(
            team=team,
            project_name=code,
            code=code,
            owner=self.user,
            project_system_user=self.user,
            **kwargs,
        )
        ProjectMembers.objects.create(team=team, project=project, attendee=self.user)
        return project

    def _post(self, **over):
        body = {
            "team_id": str(self.team.team_id),
            "user_id": str(self.client.handler._force_user.id),
            "project_id": self.project.project_id,
            "title": "Note",
            "body": [{"type": "paragraph", "content": []}],
        }
        body.update(over)
        return self.client.post(URL, body, format="json")

    def test_a_note_and_a_sub_note_with_no_task(self):
        root = self._post()
        self.assertEqual(root.status_code, 201, root.content)
        self.assertIsNone(root.json()["taskId"])
        self.assertEqual(root.json()["projectName"], "NTA")

        child = self._post(parent_note_id=root.json()["noteId"])
        self.assertEqual(child.status_code, 201, child.content)
        note = TaskNoteMaster.objects.get(note_id=child.json()["noteId"])
        self.assertEqual(note.parent_note_id, root.json()["noteId"])
        self.assertIsNone(note.task_id)
        self.assertEqual(note.project_id, self.project.project_id)

    def test_a_parent_of_another_project_is_refused(self):
        other = self._project(self.team, "NTB")
        root = self._post(project_id=other.project_id)
        self.assertEqual(self._post(parent_note_id=root.json()["noteId"]).status_code, 400)

    def test_someone_off_the_project_is_refused(self):
        outsider = User.objects.create_user(
            username="outsider", email="outsider@example.com", password="x"
        )
        TeamMembers.objects.create(team=self.team, attendee=outsider)
        self.client.force_authenticate(user=outsider)
        self.assertEqual(self._post().status_code, 404)
        self.assertFalse(TaskNoteMaster.objects.exists())

    def test_the_note_is_filed_under_the_projects_own_team(self):
        other_team = TeamMaster.objects.create(
            team_name="Other", team_email="other@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=other_team, attendee=self.user)
        foreign = self._project(other_team, "NTC")
        res = self._post(project_id=foreign.project_id)
        self.assertEqual(res.status_code, 201, res.content)
        note = TaskNoteMaster.objects.get(note_id=res.json()["noteId"])
        self.assertEqual(note.team_id, other_team.team_id)

    def test_a_deleted_or_archived_project_takes_no_note(self):
        gone = self._project(self.team, "NTD", is_deleted=True)
        self.assertEqual(self._post(project_id=gone.project_id).status_code, 404)
        archived = self._project(self.team, "NTE", archived_at=timezone.now())
        self.assertEqual(self._post(project_id=archived.project_id).status_code, 409)

    def test_a_project_id_that_is_no_number_is_not_found(self):
        self.assertEqual(self._post(project_id="abc").status_code, 404)
