"""Deletes of one reply that overlap count its thread down once (MIP-3606).

Every test runs two callers on two database connections with real commits, and holds them until
both have read the reply, so neither has seen the other's delete when it starts its own.
"""

import threading
import time
from contextlib import contextmanager
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, transaction

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import chat_messages, force_delete, message_tombstone, unified_writer
from origin.tests.transaction_support import CheapFlushTransactionTestCase

User = get_user_model()

TASK_ID, COMMENT_ID = 7001, 31


class ReplyDeleteCountsOnceTests(CheapFlushTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            username="owns", email="owns@example.com", password="testpass123"
        )
        self.sender = User.objects.create_user(
            username="sends", email="sends@example.com", password="testpass123"
        )
        self.team = TeamMaster.objects.create(
            team_name="Count Team", team_email="count@example.com", owner=self.owner
        )
        self.channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Room", owner=self.owner
        )
        for user in (self.owner, self.sender):
            TeamMembers.objects.create(team=self.team, attendee=user)
            ChannelMember.objects.create(channel=self.channel, user=user)
        self.root = self.message(1, reply_count=2)
        self.reply = self.message(2, parent=self.root)
        self.message(3, parent=self.root)

    def message(self, seq, **fields):
        return Message.objects.create(
            channel=self.channel,
            seq=seq,
            sender=self.sender,
            body=[],
            body_text="hi",
            is_thread_reply="parent" in fields,
            thread_root=fields.get("parent"),
            **fields,
        )

    def mirror(self):
        """The reply that stands for a task comment in its task's thread."""
        self.reply.delete()
        self.reply = self.message(
            2, parent=self.root, id=unified_writer.task_comment_message_uuid(TASK_ID, COMMENT_ID)
        )

    @contextmanager
    def held_at(self, module, name, *, after=False):
        """Both callers wait at `module.name` (before it runs, or `after`) for each other."""
        real = getattr(module, name)
        barrier = threading.Barrier(2)

        def waiting(*args, **kwargs):
            if not after:
                barrier.wait(10)
            result = real(*args, **kwargs)
            if after:
                barrier.wait(10)
            return result

        with mock.patch.object(module, name, waiting):
            yield

    def together(self, *calls):
        out, errors = [None] * len(calls), []

        def run(i):
            try:
                out[i] = calls[i]()
            except Exception as e:  # noqa: BLE001
                errors.append(e)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        return out

    def assert_counted_once(self):
        self.assertEqual(Message.objects.get(pk=self.root.pk).reply_count, 1)
        reply = Message.objects.get(pk=self.reply.pk)
        self.assertIsNotNone(reply.deleted_at)
        self.assertEqual(reply.body_text, "")

    def test_the_sender_and_the_owner_delete_it_at_once(self):
        with self.held_at(chat_messages, "member_message", after=True):
            first, second = self.together(
                lambda: chat_messages.delete_message(self.sender, self.reply.id),
                lambda: chat_messages.delete_message(self.owner, self.reply.id),
            )
        self.assert_counted_once()
        # Both are answered with the one delete that happened.
        self.assertEqual(first.deleted_at, second.deleted_at)
        self.assertEqual((first.body_text, second.body_text), ("", ""))

    def test_a_delete_that_starts_before_the_first_one_has_committed(self):
        deleted, may_commit = threading.Event(), threading.Event()

        def first():
            with transaction.atomic():
                chat_messages.delete_message(self.sender, self.reply.id)
                deleted.set()
                may_commit.wait(10)

        def second():
            deleted.wait(10)
            chat_messages.delete_message(self.owner, self.reply.id)

        def commit_later():
            deleted.wait(10)
            time.sleep(0.5)  # the second has read the reply and waits for the first
            may_commit.set()

        self.together(first, second, commit_later)
        self.assert_counted_once()

    def test_two_deletes_of_one_task_comment(self):
        self.mirror()

        def delete():
            return unified_writer.soft_delete_task_comment_as_thread_reply(
                task_id=TASK_ID, comment_id=COMMENT_ID
            )

        with self.held_at(message_tombstone, "tombstone_message"):
            results = self.together(delete, delete)
        self.assert_counted_once()
        self.assertCountEqual(results, [True, False])

    def test_two_force_deletes(self):
        def delete():
            reply = Message.objects.select_related("channel").get(pk=self.reply.pk)
            return force_delete.force_delete_message(reply, actor=self.sender)

        with self.held_at(force_delete, "_erase_message"):
            self.together(delete, delete)
        self.assert_counted_once()

    def test_a_delete_and_a_force_delete(self):
        deleted, loaded = threading.Event(), threading.Event()

        def force():
            reply = Message.objects.select_related("channel").get(pk=self.reply.pk)
            loaded.set()
            deleted.wait(10)
            force_delete.force_delete_message(reply, actor=self.sender)

        def delete():
            loaded.wait(10)
            chat_messages.delete_message(self.owner, self.reply.id)
            deleted.set()

        self.together(force, delete)
        self.assert_counted_once()

    def test_the_cleanup_command_beside_a_comment_delete(self):
        self.mirror()
        TaskMaster.objects.create(task_id=TASK_ID, team=self.team, title="T", status="Open")
        TaskComments.objects.create(
            task_id=TASK_ID,
            comment_id=COMMENT_ID,
            sender=self.sender,
            comment_body=[],
            is_deleted=True,
        )
        with self.held_at(message_tombstone, "tombstone_message"):
            self.together(
                lambda: call_command("blank_deleted_text", "--apply", "--yes", stdout=mock.Mock()),
                lambda: unified_writer.soft_delete_task_comment_as_thread_reply(
                    task_id=TASK_ID, comment_id=COMMENT_ID
                ),
            )
        self.assert_counted_once()
