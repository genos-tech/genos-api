"""Which task a member's message may name (`metadata.taskId`): one its sender can open, of the
chat's own team, and in a project chat of that project. With any other the message is stored all
the same, with no task and without `taskId`, `displayId` and `taskStatus`."""

from origin.models.chat.unified_models import ChannelKind, Message
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_chat_message_writes import ALL_KINDS, ChatWritesCase

TASK_KEYS = ("taskId", "displayId", "taskStatus")


class MessageTaskLinkTests(ChatWritesCase):
    def setUp(self):
        super().setUp()
        self.mine = self.task(self.project, "Mine")

    def task(self, project, title, **fields) -> TaskMaster:
        return TaskMaster.objects.create(
            team=project.team, project=project, title=title, status="WIP", **fields
        )

    def closed_project_task(self) -> TaskMaster:
        """A task of the chat's team in a project `user2` is not on."""
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Closed", code="CLS", owner=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return self.task(project, "Theirs")

    def other_team_task(self, *members) -> TaskMaster:
        team = TeamMaster.objects.create(team_name="Other", owner=self.outsider)
        TeamMembers.objects.create(team=team, attendee=self.outsider)
        project = ProjectMaster.objects.create(
            team=team, project_name="Elsewhere", code="ELS", owner=self.outsider
        )
        for user in (self.outsider, *members):
            ProjectMembers.objects.create(team=team, project=project, attendee=user)
        return self.task(project, "Elsewhere")

    def naming(self, channel, task_id, **data):
        """`user2` sends what the web client sends about a task."""
        metadata = {"taskId": task_id, "displayId": "ABC-1", "taskStatus": "Open", "note": "kept"}
        res = self.send(channel, self.user2, metadata=metadata, **data)
        self.assertEqual(res.status_code, 201, res.data)
        return res.data, Message.objects.get(id=res.data["id"])

    def assert_no_task(self, data, message):
        self.assertIsNone(message.task_id)
        self.assertEqual(message.metadata, {"note": "kept"})
        self.assertEqual(data["metadata"], {"note": "kept"})
        for key in TASK_KEYS:
            self.assertIsNone(data[key], key)

    def test_another_teams_task_is_not_linked(self):
        task = self.other_team_task()
        for kind in ALL_KINDS:
            with self.subTest(kind=kind):
                channel = self.chat(kind)
                root = self.sent(channel)
                self.assert_no_task(*self.naming(channel, task.task_id))
                self.assert_no_task(*self.naming(channel, task.task_id, parent_id=str(root.id)))

    def test_another_teams_task_is_not_linked_even_for_someone_who_can_open_it(self):
        task = self.other_team_task(self.user2)
        self.assert_no_task(*self.naming(self.chat(), task.task_id))

    def test_a_task_the_sender_cannot_open_is_not_linked(self):
        task = self.closed_project_task()
        for kind in ALL_KINDS:
            with self.subTest(kind=kind):
                channel = self.chat(kind)
                root = self.sent(channel)
                self.assert_no_task(*self.naming(channel, task.task_id))
                self.assert_no_task(*self.naming(channel, task.task_id, parent_id=str(root.id)))

    def test_a_task_the_sender_can_open_is_linked(self):
        for kind in (ChannelKind.DM, ChannelKind.GM, ChannelKind.MDM):
            with self.subTest(kind=kind):
                channel = self.chat(kind)
                root = self.sent(channel)
                data, message = self.naming(channel, self.mine.task_id, parent_id=str(root.id))
                self.assertEqual(message.task_id, self.mine.task_id)
                self.assertEqual(
                    message.metadata,
                    {
                        "taskId": self.mine.task_id,
                        "displayId": "ABC-1",
                        "taskStatus": "Open",
                        "note": "kept",
                    },
                )
                self.assertEqual(data["taskId"], self.mine.task_id)
                self.assertEqual(data["displayId"], self.mine.display_id)
                self.assertEqual(data["taskStatus"], "WIP")

    def test_a_project_chat_links_a_task_of_its_own_project_only(self):
        other = ProjectMaster.objects.create(
            team=self.team, project_name="Borealis", code="BOR", owner=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=other, attendee=self.user2)
        task = self.task(other, "Next door")
        channel = self.chat(ChannelKind.PM)
        root = self.sent(channel)
        self.assert_no_task(*self.naming(channel, task.task_id))
        self.assert_no_task(*self.naming(channel, task.task_id, parent_id=str(root.id)))
        for parent in (str(root.id), None):
            with self.subTest(parent=parent):
                data, message = self.naming(channel, self.mine.task_id, parent_id=parent)
                self.assertEqual(message.task_id, self.mine.task_id)
                self.assertEqual(data["displayId"], self.mine.display_id)
        _, elsewhere = self.naming(self.chat(ChannelKind.GM), task.task_id)
        self.assertEqual(elsewhere.task_id, task.task_id)

    def test_the_stored_task_id_is_the_number_that_was_checked(self):
        channel = self.chat()
        for sent in (str(self.mine.task_id), self.mine.task_id + 0.9):
            with self.subTest(sent=sent):
                data, linked = self.naming(channel, sent)
                self.assertEqual(linked.task_id, self.mine.task_id)
                self.assertEqual(linked.metadata["taskId"], self.mine.task_id)
                self.assertEqual(data["metadata"]["taskId"], self.mine.task_id)
        self.assert_no_task(*self.naming(channel, str(self.closed_project_task().task_id)))

    def test_an_id_that_names_no_live_task_is_dropped(self):
        gone = self.task(self.project, "Gone", is_deleted=True)
        channel = self.chat(ChannelKind.PM)
        for task_id in (999_999_999, gone.task_id, 10**30, "abc", None, [1], {}):
            with self.subTest(task_id=task_id):
                self.assert_no_task(*self.naming(channel, task_id))

    def test_task_fields_without_a_task_id_are_dropped(self):
        res = self.send(
            self.chat(), metadata={"displayId": "ABC-1", "taskStatus": "Open", "note": "kept"}
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["metadata"], {"note": "kept"})

    def test_a_refused_task_id_does_not_answer_with_that_tasks_card(self):
        channel = self.chat(ChannelKind.PM)
        task = self.closed_project_task()
        card = Message.objects.create(
            channel=channel, sender=self.user, seq=1, body=[], task=task, metadata={}
        )
        data, message = self.naming(channel, task.task_id)
        self.assertNotEqual(message.id, card.id)
        self.assert_no_task(data, message)
