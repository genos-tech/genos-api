"""A task comment's copy in the project chat is changed on the task (MIP-3776)."""

from unittest import mock

from django.urls import reverse

from origin.models.chat.unified_models import Channel, ChannelKind, Message
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services.chat_messages import COMMENT_COPY_REFUSAL
from origin.services.unified_writer import task_comment_message_uuid
from origin.tests.test_base import BaseAPITestCase

COMMENT_URL = "/api/v2/task/comment/"


def paragraph(text):
    return [{"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}]}]


class ChatCopyOfACommentTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Site",
            code="SIT",
            owner=self.user,
            project_system_user=self.user,
        )
        for member in (self.user, self.user2):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=member)
        self.channel = Channel.objects.get(kind=ChannelKind.PM, legacy_chat_id=self.project.pk)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="Pump", assignee=self.user
        )
        patcher = mock.patch("origin.services.task_comment_manage.purge_task_comment")
        patcher.start()
        self.addCleanup(patcher.stop)

    def comment(self, author):
        """A comment written on the task, and the copy the project chat shows."""
        self.authenticate(author)
        res = self.client.post(
            COMMENT_URL,
            {
                "task_id": self.task.task_id,
                "user_id": str(author.id),
                "comment_body": paragraph("turbopump leaks"),
            },
            format="json",
        )
        self.assertLess(res.status_code, 300, res.content)
        row = TaskComments.objects.get(task=self.task)
        copy = Message.objects.get(pk=task_comment_message_uuid(self.task.task_id, row.comment_id))
        return row, copy

    def assert_unchanged(self, row, copy):
        row.refresh_from_db()
        copy.refresh_from_db()
        for body in (row.comment_body, copy.body):
            self.assertIn("turbopump leaks", str(body))
        self.assertEqual((row.is_deleted, copy.deleted_at), (False, None))

    def edit_in_chat(self, copy):
        return self.client.patch(
            reverse("v3_message_detail", args=[copy.id]),
            {"body": paragraph("gimbal leaks"), "body_text": "gimbal leaks"},
            format="json",
        )

    def delete_in_chat(self, copy):
        return self.client.delete(reverse("v3_message_detail", args=[copy.id]))

    def assert_refused(self, res, status=409):
        self.assertEqual(res.status_code, status, res.content)

    def test_the_writer_cannot_edit_the_copy_in_the_chat(self):
        row, copy = self.comment(self.user2)
        res = self.edit_in_chat(copy)
        self.assert_refused(res)
        self.assertEqual(res.data["error"], COMMENT_COPY_REFUSAL)
        self.assert_unchanged(row, copy)

    def test_the_writer_cannot_delete_the_copy_in_the_chat(self):
        row, copy = self.comment(self.user2)
        res = self.delete_in_chat(copy)
        self.assert_refused(res)
        self.assertEqual(res.data["error"], COMMENT_COPY_REFUSAL)
        self.assert_unchanged(row, copy)

    def test_the_chat_owner_cannot_delete_the_copy_in_the_chat(self):
        row, copy = self.comment(self.user2)
        self.authenticate(self.user)
        self.assert_refused(self.delete_in_chat(copy))
        self.assert_unchanged(row, copy)

    def test_somebody_else_is_told_what_they_are_told_for_any_message(self):
        row, copy = self.comment(self.user)
        self.authenticate(self.user2)
        self.assert_refused(self.edit_in_chat(copy), 403)
        self.assert_refused(self.delete_in_chat(copy), 403)
        self.assert_unchanged(row, copy)

    def test_the_comment_is_edited_and_deleted_on_the_task(self):
        row, copy = self.comment(self.user2)
        res = self.client.put(
            COMMENT_URL,
            {
                "task_id": self.task.task_id,
                "comment_id": row.comment_id,
                "comment_body": paragraph("gimbal leaks"),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        copy.refresh_from_db()
        self.assertIn("gimbal leaks", str(copy.body))

        res = self.client.delete(
            f"{COMMENT_URL}?task_id={self.task.task_id}&comment_id={row.comment_id}"
        )
        self.assertEqual(res.status_code, 200, res.content)
        copy.refresh_from_db()
        self.assertIsNotNone(copy.deleted_at)
        # Deleting a deleted message is not an error.
        self.assertEqual(self.delete_in_chat(copy).status_code, 204)

    def test_a_reply_typed_under_a_tasks_card_is_the_chats(self):
        self.comment(self.user)
        card = Message.objects.get(
            channel=self.channel, task_id=self.task.task_id, is_thread_reply=False
        )
        self.authenticate(self.user2)
        res = self.client.post(
            reverse("v3_messages_delta", args=[self.channel.id]),
            {"body": paragraph("on it"), "parent_id": str(card.id)},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        reply = Message.objects.get(pk=res.data["id"])
        self.assertEqual(self.edit_in_chat(reply).status_code, 200)
        self.assertEqual(self.delete_in_chat(reply).status_code, 204)
