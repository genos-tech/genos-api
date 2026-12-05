"""A rename does not send the note's text (MIP-2819).

The app sent its own copy of the body with every title save. That copy can be older
than an agent's write, which the save then replaced. A PUT with no `body` key keeps
the stored body.
"""

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase

STORED = [{"type": "paragraph", "content": [{"type": "text", "text": "what the agent wrote"}]}]


class NoteRenameKeepsTheBodyTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="P",
            owner=self.user,
            project_system_user=self.user,
            code="PP",
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="T", status="Open"
        )

    def _notes(self):
        channel = Channel.objects.create(team=self.team, kind=ChannelKind.DM, title="g")
        ChannelMember.objects.create(channel=channel, user=self.user)
        common = {"team": self.team, "owner": self.user, "title": "n", "body": STORED}
        return [
            (1, "/api/v2/note/personal/", PersonalNoteMaster.objects.create(**common)),
            (
                2,
                "/api/v2/note/task/",
                TaskNoteMaster.objects.create(project=self.project, task=self.task, **common),
            ),
            (
                3,
                "/api/v2/note/chat/",
                ChatNoteMaster.objects.create(
                    channel=channel, chat_type=1, is_thread=False, **common
                ),
            ),
        ]

    def test_a_put_with_no_body_renames_and_keeps_the_text(self):
        self.authenticate(self.user)
        for note_type, url, note in self._notes():
            with self.subTest(url=url):
                NotePermissionMaster.objects.create(
                    team=self.team,
                    user=self.user,
                    note_id=note.note_id,
                    note_type=note_type,
                    role_id=1,
                )
                res = self.client.put(
                    url, {"note_id": note.note_id, "title": "renamed"}, format="json"
                )

                self.assertEqual(res.status_code, 200, res.data)
                self.assertEqual(res.data["body"], STORED)
                note.refresh_from_db()
                self.assertEqual((note.title, note.body), ("renamed", STORED))
                version = NoteVersionMaster.objects.get(note_type=note_type, note_id=note.note_id)
                self.assertEqual((version.title, version.body), ("renamed", STORED))

    def test_a_null_body_is_still_refused(self):
        self.authenticate(self.user)
        for _, url, note in self._notes():
            with self.subTest(url=url):
                res = self.client.put(
                    url, {"note_id": note.note_id, "title": "x", "body": None}, format="json"
                )

                self.assertEqual(res.status_code, 400)
