"""An edit that overlaps a delete leaves the deleted message with no text (MIP-3637).

Every test runs the edit and the delete on two database connections with real commits. The delete
starts while the edit is under way: after the edit has read the row, or before the delete's own
commit.
"""

import threading
from contextlib import contextmanager
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from rest_framework.test import APIClient

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.agent.tools import ToolContext, ToolError, update_comment
from origin.services import chat_messages, task_comment_manage, unified_writer
from origin.tests.transaction_support import CheapFlushTransactionTestCase
from origin.views.task import task_views

User = get_user_model()

TASK_ID, COMMENT_ID = 7002, 41
NEW = [{"type": "paragraph", "content": [{"type": "text", "text": "new words"}]}]


class EditBesideDeleteBase(CheapFlushTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            username="owns", email="owns@example.com", password="testpass123"
        )
        self.sender = User.objects.create_user(
            username="sends", email="sends@example.com", password="testpass123"
        )
        self.team = TeamMaster.objects.create(
            team_name="Edit Team", team_email="edit@example.com", owner=self.owner
        )
        self.channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Room", owner=self.owner
        )
        for user in (self.owner, self.sender):
            TeamMembers.objects.create(team=self.team, attendee=user)
            ChannelMember.objects.create(channel=self.channel, user=user)

    def message(self, **fields):
        return Message.objects.create(
            channel=self.channel, seq=1, sender=self.sender, body=[], body_text="hi", **fields
        )

    def run_on_another_connection(self, call, errors):
        def run():
            try:
                call()
            except Exception as e:  # noqa: BLE001
                errors.append(e)
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        return thread

    @contextmanager
    def delete_after(self, module, name, delete):
        """`delete` starts on another connection as soon as the edit's `module.name` returns. The
        edit goes on once the delete has finished, or after a moment if the delete waits for it."""
        real = getattr(module, name)
        threads, errors = [], []

        def then_delete(*args, **kwargs):
            result = real(*args, **kwargs)
            if not threads:
                threads.append(None)  # the delete may call `name` too
                threads[0] = self.run_on_another_connection(delete, errors)
                threads[0].join(2)
            return result

        with mock.patch.object(module, name, then_delete):
            yield
        self.assertTrue(threads, f"the edit never called {name}")
        threads[0].join(30)
        self.assertFalse(threads[0].is_alive())
        self.assertEqual(errors, [])

    def assert_no_text(self, message_id):
        row = Message.objects.get(pk=message_id)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual((row.body, row.body_text), ([], ""))


class MessageEditBesideDeleteTests(EditBesideDeleteBase):
    def patch(self, message):
        client = APIClient()
        client.force_authenticate(self.sender)
        return client.patch(
            f"/api/v3/messages/{message.id}/",
            {"body": NEW, "body_text": "new words"},
            format="json",
        )

    def test_a_delete_that_lands_after_the_edit_read_the_message(self):
        message = self.message()
        with self.delete_after(
            chat_messages,
            "member_message",
            lambda: chat_messages.delete_message(self.owner, message.id),
        ):
            response = self.patch(message)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Cannot edit a deleted message.")
        self.assert_no_text(message.id)

    def test_an_edit_that_starts_before_the_delete_has_committed(self):
        message = self.message()
        deleted, may_commit = threading.Event(), threading.Event()
        errors, responses = [], []

        def delete():
            with transaction.atomic():
                chat_messages.delete_message(self.owner, message.id)
                deleted.set()
                may_commit.wait(10)

        deleting = self.run_on_another_connection(delete, errors)
        self.assertTrue(deleted.wait(10))
        editing = self.run_on_another_connection(
            lambda: responses.append(self.patch(message)), errors
        )
        editing.join(1)  # it has read the message and waits for the delete
        may_commit.set()
        deleting.join(30)
        editing.join(30)
        self.assertFalse(deleting.is_alive() or editing.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(responses[0].status_code, 400)
        self.assert_no_text(message.id)


class CommentEditBesideDeleteTests(EditBesideDeleteBase):
    def setUp(self):
        super().setUp()
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Edits",
            code="EDT",
            owner=self.owner,
            project_system_user=self.owner,
        )
        for user in (self.owner, self.sender):
            ProjectMembers.objects.create(team=self.team, project=project, attendee=user)
        TaskMaster.objects.create(
            task_id=TASK_ID, team=self.team, project=project, title="T", status="Open"
        )
        self.comment = TaskComments.objects.create(
            task_id=TASK_ID, comment_id=COMMENT_ID, sender=self.sender, comment_body=[]
        )
        root = self.message(reply_count=1)
        self.mirror = Message.objects.create(
            id=unified_writer.task_comment_message_uuid(TASK_ID, COMMENT_ID),
            channel=self.channel,
            seq=2,
            sender=self.sender,
            body=[],
            body_text="hi",
            is_thread_reply=True,
            parent=root,
            thread_root=root,
        )

    def delete(self):
        task_comment_manage.soft_delete_comment(TaskComments.objects.get(pk=self.comment.pk))

    def assert_deleted_with_no_text(self):
        row = TaskComments.objects.get(pk=self.comment.pk)
        self.assertTrue(row.is_deleted)
        self.assertEqual(row.comment_body, [])
        self.assert_no_text(self.mirror.id)

    def put(self):
        client = APIClient()
        client.force_authenticate(self.sender)
        return client.put(
            "/api/v2/task/comment/",
            {"task_id": TASK_ID, "comment_id": COMMENT_ID, "comment_body": NEW},
            format="json",
        )

    def test_the_page_edit_when_the_delete_lands_after_it_read_the_comment(self):
        with self.delete_after(task_views, "_own_comment", self.delete):
            response = self.put()
        self.assertEqual(response.status_code, 404)
        self.assert_deleted_with_no_text()

    def test_the_agent_edit_of_a_comment_deleted_since_it_was_read(self):
        read = TaskComments.objects.get(pk=self.comment.pk)
        errors = []
        self.run_on_another_connection(self.delete, errors).join(30)
        self.assertEqual(errors, [])
        self.assertIsNone(task_comment_manage.edit_comment(read, NEW))
        self.assert_deleted_with_no_text()

    def test_the_agent_tool_answers_a_comment_deleted_under_it_as_a_missing_one(self):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.sender.id))
        args = {"task_id": TASK_ID, "comment_id": COMMENT_ID, "body_text": "new words"}
        with self.delete_after(update_comment, "load_own_comment", self.delete):
            with self.assertRaisesMessage(ToolError, f"Comment {COMMENT_ID} not found on"):
                update_comment.UPDATE_COMMENT.run(args, ctx)
        self.assert_deleted_with_no_text()

    def test_a_delete_that_lands_while_the_thread_copy_is_edited(self):
        # `_body_text_from_body` runs between the copy's read and its save.
        with self.delete_after(unified_writer, "_body_text_from_body", self.delete):
            unified_writer.update_task_comment_thread_reply(
                task_id=TASK_ID, comment_id=COMMENT_ID, body=NEW
            )
        self.assert_deleted_with_no_text()
