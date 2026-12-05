"""MIP-2798: a guest sees no mention groups, so a save response must not name a group's members
back to them. The team member's response is unchanged."""

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.models.common.mention_group_models import MentionGroupMaster, MentionGroupMembers
from origin.models.common.user_models import CustomUser as User
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase


class GuestGroupMentionResponseTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Shared", owner=self.user, project_system_user=self.user
        )
        self.guest = User.objects.create_user(
            username="guest2798", email="g@2798.test", password="x"
        )
        self.named = User.objects.create_user(
            username="named2798", email="n@2798.test", password="x"
        )
        for member in (self.user, self.guest):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=member)
        group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.user
        )
        MentionGroupMembers.objects.create(group=group, user=self.user2)
        self.group_body = [
            {
                "type": "paragraph",
                "content": [
                    {"type": "mentionGroup", "props": {"groupId": str(group.group_id)}},
                    {"type": "mention", "props": {"userId": str(self.named.id)}},
                ],
            }
        ]
        # `named` is mentioned directly, so they have to be someone of the team.
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.named)
        self.everyone = {str(self.user2.id), str(self.named.id)}
        self.direct = {str(self.named.id)}
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="T", status="Open", reporter=self.user
        )

    # -- helpers -----------------------------------------------------------

    def _grant(self, note_type, note_id, user):
        NotePermissionMaster.objects.create(
            team=self.team, user=user, note_type=note_type, note_id=note_id, role_id=2
        )

    def _assert_names(self, data, expected, *, keys, report=True):
        for key in keys:
            self.assertEqual(set(data[key]), expected, key)
        if report and data.get("nonMemberMentions"):
            named = {u["userId"] for u in data["nonMemberMentions"]["users"]}
            self.assertLessEqual(named, expected)
        if expected == self.direct:
            self.assertNotIn(str(self.user2.id), str(data))
            self.assertNotIn(self.user2.username, str(data))

    def _check_note(self, url, note_type, make_note):
        keys = ("mentioned_user_ids", "newly_mentioned_user_ids", "all_mentioned_user_ids")
        for caller, expected in ((self.guest, self.direct), (self.user, self.everyone)):
            note = make_note()
            self._grant(note_type, note.note_id, caller)
            self.authenticate(caller)
            res = self.client.put(
                url,
                {"note_id": note.note_id, "title": "n", "body": self.group_body},
                format="json",
            )
            self.assertEqual(res.status_code, 200, res.data)
            self._assert_names(res.data, expected, keys=keys)

            # The stored set, which notifications are worked out from, is whole.
            note.refresh_from_db()
            self.assertEqual(set(note.mentioned_user_ids), self.everyone)

            res = self.client.put(
                url, {"note_id": note.note_id, "title": "n", "body": []}, format="json"
            )
            self.assertEqual(res.status_code, 200, res.data)
            self._assert_names(res.data, expected, keys=("removed_user_ids",))

    # -- one test per surface ---------------------------------------------

    def test_chat_note(self):
        channel = Channel.objects.filter(project=self.project, kind=ChannelKind.PM).first()
        channel = channel or Channel.objects.create(
            team=self.team, kind=ChannelKind.PM, project=self.project
        )
        self._check_note(
            "/api/v2/note/chat/",
            3,
            lambda: ChatNoteMaster.objects.create(
                team=self.team,
                owner=self.user,
                chat_type=1,
                channel=channel,
                is_thread=False,
                title="n",
                body=[],
            ),
        )

    def test_task_note(self):
        self._check_note(
            "/api/v2/note/task/",
            2,
            lambda: TaskNoteMaster.objects.create(
                team=self.team,
                project=self.project,
                task=self.task,
                owner=self.user,
                title="n",
                body=[],
            ),
        )

    def test_personal_note(self):
        def make_note():
            note = PersonalNoteMaster.objects.create(
                team=self.team, owner=self.user, title="n", body=[]
            )
            # An unfiled note names only the people it is shared with.
            for reader in (self.user2, self.named):
                self._grant(1, note.note_id, reader)
            return note

        self._check_note("/api/v2/note/personal/", 1, make_note)

    def test_task_create_and_save(self):
        keys = ("newly_mentioned_user_ids", "all_mentioned_user_ids")
        for caller, expected in ((self.guest, self.direct), (self.user, self.everyone)):
            self.authenticate(caller)
            res = self.client.post(
                "/api/v2/task/",
                {
                    "team": str(self.team.team_id),
                    "project": self.project.project_id,
                    "title": "new",
                    "status": "Open",
                    "reporter": str(caller.id),
                    "assignee": str(caller.id),
                    "priority": "Normal",
                    "effort_level": "Low",
                    "due_date": None,
                    "links": [],
                    "tags": [],
                    "is_init_task": False,
                    "content": self.group_body,
                },
                format="json",
            )
            self.assertEqual(res.status_code, 201, res.data)
            self._assert_names(res.data, expected, keys=keys)
            self.assertEqual(set(res.data["task"]["mentioned_user_ids"]), expected)
            task_id = res.data["task"]["task_id"]
            self.assertEqual(
                set(TaskMaster.objects.get(task_id=task_id).mentioned_user_ids), self.everyone
            )

            # A save that does not touch the body still carries the stored set.
            res = self.client.put(
                "/api/v2/task/", {"task_id": task_id, "title": "renamed"}, format="json"
            )
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(set(res.data["task"]["mentioned_user_ids"]), expected)

            res = self.client.put(
                "/api/v2/task/", {"task_id": task_id, "content": []}, format="json"
            )
            self.assertEqual(res.status_code, 200, res.data)
            self._assert_names(res.data, expected, keys=("removed_user_ids",))

    def test_milestone_save(self):
        for caller, expected in ((self.guest, self.direct), (self.user, self.everyone)):
            self.authenticate(caller)
            res = self.client.post(
                "/api/v2/milestone/",
                {"project_id": self.project.project_id, "title": "M"},
                format="json",
            )
            self.assertEqual(res.status_code, 201, res.data)
            milestone = MilestoneMaster.objects.order_by("-milestone_id").first()
            url = f"/api/v2/milestone/{milestone.milestone_id}/"

            res = self.client.patch(url, {"description": self.group_body}, format="json")
            self.assertEqual(res.status_code, 200, res.data)
            self._assert_names(
                res.data, expected, keys=("newly_mentioned_user_ids", "all_mentioned_user_ids")
            )

            res = self.client.patch(url, {"description": []}, format="json")
            self.assertEqual(res.status_code, 200, res.data)
            self._assert_names(res.data, expected, keys=("removed_user_ids",))

    def test_task_comment(self):
        # `user2` is not on the project, so the report to the commenter would name them.
        for caller, expected in ((self.guest, set()), (self.user, {str(self.user2.id)})):
            self.authenticate(caller)
            res = self.client.post(
                "/api/v2/task/comment/",
                {
                    "team_id": str(self.team.team_id),
                    "task_id": self.task.task_id,
                    "sender": str(caller.id),
                    "comment_body": self.group_body,
                },
                format="json",
            )
            self.assertEqual(res.status_code, 201, res.data)
            report = res.data["nonMemberMentions"]
            self.assertEqual({u["userId"] for u in (report or {}).get("users", [])}, expected)

    def test_a_save_does_not_say_who_is_already_in_a_named_group(self):
        # The group is already in the body; a guest adds, then removes, a direct mention of
        # one of its members. Both changes are reported like anyone else's.
        note = TaskNoteMaster.objects.create(
            team=self.team,
            project=self.project,
            task=self.task,
            owner=self.user,
            title="n",
            body=self.group_body,
            mentioned_user_ids=list(self.everyone),
        )
        self._grant(2, note.note_id, self.guest)
        self.authenticate(self.guest)
        chip = {"type": "mention", "props": {"userId": str(self.user2.id)}}
        with_member = self.group_body + [{"type": "paragraph", "content": [chip]}]
        for body, key in (
            (with_member, "newly_mentioned_user_ids"),
            (self.group_body, "removed_user_ids"),
        ):
            res = self.client.put(
                "/api/v2/note/task/",
                {"note_id": note.note_id, "title": "n", "body": body},
                format="json",
            )
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data[key], [str(self.user2.id)], key)
