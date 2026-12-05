"""The note and My Notes folder create routes answer for the caller's own scope (MIP-2873)."""

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.cross_team_fixtures import CrossTeamTestCase

PERSONAL_URL = "/api/v2/note/personal/"
FOLDER_URL = "/api/v2/note/personal/folder/"
TASK_URL = "/api/v2/note/task/"
CHAT_URL = "/api/v2/note/chat/"


class NoteCreateScopeTests(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.task = TaskMaster.objects.create(
            team=self.team_a, project=self.project, reporter=self.a_owner, title="host task"
        )

    def _post(self, url, user, team_id, **extra):
        self.authenticate(user)
        body = {"team_id": str(team_id), "user_id": str(user.id), "title": "t", "body": []}
        return self.client.post(url, {**body, **extra}, format="json")

    def _guest(self):
        guest = self._user("guest")
        ProjectMembers.objects.create(team=self.team_a, project=self.project, attendee=guest)
        return guest

    def test_a_top_level_note_takes_a_team_of_the_caller(self):
        before = PersonalNoteMaster.objects.count()
        res = self._post(PERSONAL_URL, self.c_owner, self.team_a.team_id)
        unknown = self._post(PERSONAL_URL, self.c_owner, "00000000-0000-0000-0000-000000000000")
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual((unknown.status_code, unknown.data), (res.status_code, res.data))
        self.assertEqual(PersonalNoteMaster.objects.count(), before)

    def test_members_and_guests_create_top_level_notes(self):
        for user in (self.a_owner, self.a_viewer, self._guest()):
            res = self._post(PERSONAL_URL, user, self.team_a.team_id)
            self.assertEqual(res.status_code, 201, res.data)

    def test_a_my_notes_folder_takes_a_team_of_the_caller(self):
        before = PersonalNoteFolder.objects.count()
        res = self._post(FOLDER_URL, self.c_owner, self.team_a.team_id, name="f")
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(PersonalNoteFolder.objects.count(), before)
        res = self._post(FOLDER_URL, self._guest(), self.team_a.team_id, name="f")
        self.assertEqual(res.status_code, 201, res.data)

    def _task_post(self, user, project_id=None):
        return self._post(
            TASK_URL,
            user,
            self.team_a.team_id,
            project_id=project_id or self.project.project_id,
            task_id=self.task.task_id,
        )

    def test_a_task_note_takes_a_task_the_caller_can_open(self):
        res = self._task_post(self.c_owner)
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(TaskNoteMaster.objects.count(), 0)

    def test_a_task_note_names_the_tasks_own_project(self):
        res = self._task_post(self.a_owner, project_id=self.foreign_project.project_id)
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(TaskNoteMaster.objects.count(), 0)

    def test_readers_of_the_task_create_task_notes(self):
        for user in (self.a_owner, self._guest()):
            res = self._task_post(user)
            self.assertEqual(res.status_code, 201, res.data)

    def test_a_chat_note_takes_a_team_of_the_caller(self):
        dm = Channel.objects.create(team=self.team_a, kind=ChannelKind.DM, owner=self.a_owner)
        ChannelMember.objects.create(channel=dm, user=self.a_owner, role="owner")
        res = self._post(
            CHAT_URL, self.a_owner, self.team_c.team_id, chat_id=str(dm.id), is_thread=False
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(ChatNoteMaster.objects.count(), 0)
        res = self._post(
            CHAT_URL, self.a_owner, self.team_a.team_id, chat_id=str(dm.id), is_thread=False
        )
        self.assertEqual(res.status_code, 201, res.data)

    def test_a_task_sub_note_stays_on_its_parents_task(self):
        other = TaskMaster.objects.create(
            team=self.team_a, project=self.project, reporter=self.a_owner, title="other"
        )
        parent = self._task_post(self.a_owner).data["noteId"]
        for task, parent_id, expected in (
            (self.task, parent, 201),
            (other, parent, 400),
            (self.task, 999999, 400),
            (self.task, "abc", 400),
        ):
            res = self._post(
                TASK_URL,
                self.a_owner,
                self.team_a.team_id,
                project_id=self.project.project_id,
                task_id=task.task_id,
                parent_note_id=parent_id,
            )
            self.assertEqual(res.status_code, expected, res.data)

    def test_a_chat_sub_note_stays_in_its_parents_chat(self):
        chats = []
        for _ in range(2):
            gm = Channel.objects.create(
                team=self.team_a, kind=ChannelKind.GM, title="g", owner=self.a_owner
            )
            ChannelMember.objects.create(channel=gm, user=self.a_owner, role="owner")
            chats.append(str(gm.id))

        def post(chat, **extra):
            return self._post(
                CHAT_URL,
                self.a_owner,
                self.team_a.team_id,
                chat_id=chat,
                is_thread=False,
                **extra,
            )

        parent = post(chats[0]).data["noteId"]
        self.assertEqual(post(chats[0], parent_note_id=parent).status_code, 201)
        self.assertEqual(post(chats[1], parent_note_id=parent).status_code, 400)

    def test_a_sub_note_under_an_own_note_needs_the_team_still(self):
        guest = self._guest()
        parent = self._post(PERSONAL_URL, guest, self.team_a.team_id).data["noteId"]
        ProjectMembers.objects.filter(attendee=guest).delete()
        res = self._post(PERSONAL_URL, guest, self.team_a.team_id, parent_note_id=parent)
        self.assertEqual(res.status_code, 404, res.data)
