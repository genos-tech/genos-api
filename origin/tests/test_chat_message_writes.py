"""Sending, editing and deleting a chat message: what the three v3 endpoints answer and write
(MIP-3515). The rules live in `services/chat_messages`, so these pin them for every caller."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from origin.models.chat.unified_models import (
    Activity,
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageMention,
)
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services import chat_messages, realtime_push
from origin.services.share_roles import VIEW_ONLY_CODE
from origin.tests.test_base import BaseAPITestCase
from origin.tests.test_view_only_share import _ViewOnlyCase

ALL_KINDS = (ChannelKind.DM, ChannelKind.GM, ChannelKind.PM, ChannelKind.MDM)


def body(text="hi", mention=None):
    content = [{"type": "text", "text": text, "styles": {}}]
    if mention is not None:
        content.append(
            {"type": "mention", "props": {"userId": str(mention.id), "userName": mention.username}}
        )
    return [{"type": "paragraph", "content": content}]


class ChatWritesCase(BaseAPITestCase):
    """`user` owns the chats, `user2` is a member, `outsider` is on the team but in none."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.outsider = get_user_model().objects.create_user(
            username="outside", email="outside@example.com", password="pw123456"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.outsider)
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Apollo", owner=self.user
        )
        for user in (self.user, self.user2):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=user)

    def chat(self, kind=ChannelKind.GM) -> Channel:
        extra = {"project": self.project} if kind == ChannelKind.PM else {}
        if kind == ChannelKind.PM:
            channel, _ = Channel.objects.get_or_create(
                team=self.team, kind=kind, **extra, defaults={"owner": self.user}
            )
        else:
            channel = Channel.objects.create(
                team=self.team, kind=kind, title="Room", owner=self.user
            )
        for user in (self.user, self.user2):
            ChannelMember.objects.get_or_create(channel=channel, user=user)
        return channel

    def send(self, channel, user=None, text="hi", mention=None, **data):
        self.authenticate(user or self.user)
        url = reverse("v3_messages_delta", args=[channel.id])
        data = {"body": body(text, mention), "body_text": text, **data}
        return self.client.post(url, data, format="json")

    def sent(self, channel, user=None, **kwargs) -> Message:
        res = self.send(channel, user, **kwargs)
        self.assertEqual(res.status_code, 201, res.data)
        return Message.objects.get(id=res.data["id"])

    def edit(self, message, user=None, data=None):
        self.authenticate(user or self.user)
        if data is None:
            data = {"body": body("new"), "body_text": "new"}
        return self.client.patch(f"/api/v3/messages/{message.id}/", data, format="json")

    def delete(self, message, user=None):
        self.authenticate(user or self.user)
        return self.client.delete(f"/api/v3/messages/{message.id}/")

    def assert_answer(self, res, code, error=None):
        self.assertEqual(res.status_code, code, getattr(res, "data", res))
        if error is not None:
            self.assertEqual(res.data, {"error": error})


class SendTests(ChatWritesCase):
    def test_every_kind_of_chat_takes_a_message_and_numbers_it(self):
        for kind in ALL_KINDS:
            with self.subTest(kind=kind):
                channel = self.chat(kind)
                first = self.send(channel)
                second = self.send(channel, self.user2)
                self.assertEqual((first.status_code, second.status_code), (201, 201))
                self.assertEqual(second.data["seq"], first.data["seq"] + 1)
                self.assertEqual(first.data["bodyText"], "hi")
                self.assertIn("_v3_activities", first.data)
                self.assertIsNone(first.data["nonMemberMentions"])

    def test_not_a_member_is_not_found_before_the_body_is_read(self):
        channel = self.chat()
        res = self.send(channel, self.outsider, body="not a list", metadata=3)
        self.assertEqual(res.status_code, 404)
        ChannelMember.objects.filter(channel=channel, user=self.user2).update(is_deleted=True)
        self.assertEqual(self.send(channel, self.user2).status_code, 404)
        Channel.objects.filter(pk=channel.pk).update(is_deleted=True)
        self.assertEqual(self.send(channel).status_code, 404)
        self.assertFalse(Message.objects.exists())

    def test_archived_answers_before_the_body_is_read(self):
        channel = self.chat()
        Channel.objects.filter(pk=channel.pk).update(archived_at=timezone.now())
        self.assertEqual(self.send(channel, body="not a list").status_code, 409)
        project_chat = self.chat(ChannelKind.PM)
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        self.assertEqual(self.send(project_chat).status_code, 409)
        self.assertFalse(Message.objects.exists())

    def test_what_a_body_must_be(self):
        channel = self.chat()
        for bad in (None, "text", {"a": 1}):
            self.assert_answer(
                self.send(channel, body=bad), 400, "body must be a non-empty list of blocks."
            )
        self.assert_answer(
            self.send(channel, metadata=["x"]), 400, "metadata must be a JSON object."
        )
        self.assert_answer(
            self.send(channel, also_in_channel=True), 400, "also_in_channel requires parent_id."
        )
        project_chat = self.chat(ChannelKind.PM)
        root = self.sent(project_chat)
        self.assert_answer(
            self.send(project_chat, parent_id=str(root.id), also_in_channel=True),
            400,
            "A project chat has no 'also send to chat'.",
        )
        # An empty list is a list, and no body_text is no text.
        res = self.send(channel, body=[], body_text=None)
        self.assertEqual((res.status_code, res.data["bodyText"]), (201, ""))

    def test_a_reply_counts_on_its_parent_and_keeps_the_root(self):
        channel = self.chat()
        root = self.sent(channel)
        reply = self.sent(channel, self.user2, parent_id=str(root.id))
        nested = self.sent(channel, parent_id=str(reply.id))
        root.refresh_from_db()
        reply.refresh_from_db()
        self.assertEqual((root.reply_count, reply.reply_count), (1, 1))
        self.assertEqual((reply.thread_root_id, nested.thread_root_id), (root.id, root.id))
        self.assertTrue(reply.is_thread_reply)

    def test_a_parent_of_another_chat_or_no_id_is_not_found(self):
        channel = self.chat()
        elsewhere = self.sent(self.chat())
        for parent in (str(elsewhere.id), "corr-123"):
            self.assertEqual(self.send(channel, parent_id=parent).status_code, 404)
        self.assertFalse(Message.objects.filter(channel=channel).exists())

    def test_a_mention_is_a_row_and_an_activity_for_members_only(self):
        channel = self.chat()
        res = self.send(channel, mention=self.user2)
        rows = MessageMention.objects.filter(message_id=res.data["id"])
        self.assertEqual([str(r.mentioned_user_id) for r in rows], [str(self.user2.id)])
        self.assertEqual(
            [str(a["recipientUserId"]) for a in res.data["_v3_activities"]], [str(self.user2.id)]
        )
        res = self.send(channel, mention=self.outsider)
        self.assertFalse(MessageMention.objects.filter(message_id=res.data["id"]).exists())
        self.assertFalse(Activity.objects.filter(recipient=self.outsider).exists())
        self.assertEqual(
            [m["userId"] for m in res.data["nonMemberMentions"]["users"]], [str(self.outsider.id)]
        )

    def test_compact_activities_on_request(self):
        res = self.send(self.chat(), mention=self.user2, compact_activities=True)
        self.assertIn("_v3_activity_batch", res.data)
        self.assertNotIn("_v3_activities", res.data)

    def test_the_same_correlation_id_sends_once(self):
        channel = self.chat()
        first = self.send(channel, mention=self.user2, correlation_id="c1")
        again = self.send(channel, mention=self.user2, correlation_id="c1")
        self.assertEqual((again.status_code, again.data["id"]), (201, first.data["id"]))
        self.assertEqual(again.data["_v3_activities"], [])
        self.assertEqual(Message.objects.filter(channel=channel).count(), 1)

    def test_a_task_card_is_linked_once_and_takes_replies(self):
        channel = self.chat(ChannelKind.PM)
        task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="Card", reporter=self.user
        )
        card = self.sent(channel, metadata={"taskId": task.task_id, "via": {"kind": "claude"}})
        self.assertEqual(card.task_id, task.task_id)
        self.assertEqual(card.metadata, {"taskId": task.task_id})
        again = self.sent(channel, metadata={"taskId": task.task_id})
        self.assertEqual(again.id, card.id)
        reply = self.sent(channel, self.user2, parent_id=str(card.id))
        self.assertEqual(reply.thread_root_id, card.id)

    def test_only_a_hidden_direct_chat_that_comes_back_is_pushed_live(self):
        """The app's sockets service relays send, edit and delete itself: the API pushes nothing
        but the return of a chat somebody had removed from their list."""
        names = [n for n in dir(realtime_push) if n.startswith("push_")]
        mocks = {}
        for name in names:
            patcher = mock.patch.object(realtime_push, name)
            mocks[name] = patcher.start()
            self.addCleanup(patcher.stop)

        def called():
            return sorted(name for name, m in mocks.items() if m.called)

        channel = self.chat(ChannelKind.DM)
        message = self.sent(channel)
        self.edit(message)
        self.delete(message)
        self.assertEqual(called(), [])
        ChannelMember.objects.filter(channel=channel, user=self.user2).update(
            hidden_at=timezone.now()
        )
        self.sent(channel)
        self.assertEqual(called(), ["push_channel_appeared"])


class EditTests(ChatWritesCase):
    def setUp(self):
        super().setUp()
        self.channel = self.chat()
        self.message = self.sent(self.channel, mention=self.user2)

    def test_the_sender_edits_in_every_kind_of_chat(self):
        for kind in ALL_KINDS:
            with self.subTest(kind=kind):
                message = self.sent(self.chat(kind), self.user2)
                res = self.edit(message, self.user2)
                self.assert_answer(res, 200)
                self.assertEqual(res.data["bodyText"], "new")
                message.refresh_from_db()
                self.assertIsNotNone(message.edited_at)

    def test_nobody_else_edits_not_even_the_owner(self):
        message = self.sent(self.channel, self.user2)
        self.assert_answer(self.edit(message), 403, "Only the sender can edit a message.")
        self.assertEqual(self.edit(message, self.outsider).status_code, 404)
        ChannelMember.objects.filter(channel=self.channel, user=self.user2).update(is_deleted=True)
        self.assertEqual(self.edit(message, self.user2).status_code, 404)
        message.refresh_from_db()
        self.assertEqual(message.body_text, "hi")

    def test_the_order_of_refusals(self):
        other = self.sent(self.channel, self.user2)
        self.delete(other, self.user2)
        self.assert_answer(self.edit(other), 403)
        self.assert_answer(
            self.edit(other, self.user2, data={}), 400, "Cannot edit a deleted message."
        )
        self.assert_answer(
            self.edit(self.message, data={"body": "x"}),
            400,
            "body must be a non-empty list of blocks.",
        )
        Channel.objects.filter(pk=self.channel.pk).update(archived_at=timezone.now())
        self.assertEqual(self.edit(other).status_code, 409)

    def test_mentions_follow_the_new_text_and_nobody_is_told_again(self):
        before = Activity.objects.count()
        self.edit(self.message)
        self.assertFalse(MessageMention.objects.filter(message=self.message).exists())
        self.edit(self.message, data={"body": body("again", self.user2), "body_text": "again"})
        self.assertTrue(MessageMention.objects.filter(message=self.message).exists())
        self.assertEqual(Activity.objects.count(), before)

    def test_a_persons_edit_drops_the_connected_app_mark(self):
        Message.objects.filter(pk=self.message.pk).update(metadata={"via": {"kind": "claude"}})
        self.edit(self.message)
        self.message.refresh_from_db()
        self.assertEqual(self.message.metadata, {})


class DeleteTests(ChatWritesCase):
    def assert_gone(self, message):
        message.refresh_from_db()
        self.assertIsNotNone(message.deleted_at)
        self.assertEqual((message.body, message.body_text), ([], ""))

    def test_the_sender_deletes_in_every_kind_of_chat_and_a_thread(self):
        for kind in ALL_KINDS:
            with self.subTest(kind=kind):
                channel = self.chat(kind)
                root = self.sent(channel)
                reply = self.sent(channel, self.user2, parent_id=str(root.id))
                self.assert_answer(self.delete(reply, self.user2), 204)
                self.assert_gone(reply)
                root.refresh_from_db()
                self.assertEqual(root.reply_count, 0)
                # Again: still 204, and the count does not go down a second time.
                self.assert_answer(self.delete(reply, self.user2), 204)
                self.assert_answer(self.delete(root), 204)
                self.assert_gone(root)

    def test_the_owner_deletes_another_persons_a_member_does_not(self):
        channel = self.chat()
        mine = self.sent(channel)
        self.assert_answer(
            self.delete(mine, self.user2), 403, "Only the sender or channel owner can delete."
        )
        self.assertEqual(self.delete(mine, self.outsider).status_code, 404)
        theirs = self.sent(channel, self.user2)
        self.assert_answer(self.delete(theirs), 204)
        self.assert_gone(theirs)

    def test_archived_keeps_the_message(self):
        channel = self.chat()
        message = self.sent(channel)
        Channel.objects.filter(pk=channel.pk).update(archived_at=timezone.now())
        self.assertEqual(self.delete(message).status_code, 409)
        message.refresh_from_db()
        self.assertIsNone(message.deleted_at)


class DirectCallTests(ChatWritesCase):
    """The function itself, for a caller with no web request: it passes the acting person."""

    def refused(self, code, call):
        with self.assertRaises(chat_messages.ChatWriteRefused) as raised:
            call()
        self.assertEqual(raised.exception.status, code, raised.exception.payload)

    def test_send_edit_delete_as_the_person_passed_in(self):
        channel = self.chat()
        sent = chat_messages.send_message(self.user2, channel.id, body=body(), body_text="hi")
        self.assertEqual(sent.message.sender_id, self.user2.id)
        chat_messages.edit_message(self.user2, sent.message.id, body=body("new"), body_text="new")
        chat_messages.delete_message(self.user2, sent.message.id)
        self.assertIsNotNone(Message.objects.get(pk=sent.message.pk).deleted_at)

    def test_the_same_rules_without_a_request(self):
        channel = self.chat()
        message = self.sent(channel)
        with self.assertRaises(Http404):
            chat_messages.send_message(self.outsider, channel.id, body=body())
        for call in (
            lambda: chat_messages.edit_message(self.outsider, message.id, body=body()),
            lambda: chat_messages.delete_message(self.outsider, message.id),
        ):
            with self.assertRaises(Http404):
                call()
        self.refused(403, lambda: chat_messages.edit_message(self.user2, message.id, body=body()))
        self.refused(403, lambda: chat_messages.delete_message(self.user2, message.id))
        self.refused(400, lambda: chat_messages.send_message(self.user, channel.id, body="x"))
        Channel.objects.filter(pk=channel.pk).update(archived_at=timezone.now())
        for call in (
            lambda: chat_messages.send_message(self.user, channel.id, body=body()),
            lambda: chat_messages.edit_message(self.user, message.id, body=body()),
            lambda: chat_messages.delete_message(self.user, message.id),
        ):
            self.refused(409, call)


class DirectCallViewOnlyTests(_ViewOnlyCase):
    """View only is about the person passed in, not about whose request is running."""

    def test_a_person_who_may_only_view_writes_nothing(self):
        chat = Channel.objects.filter(project=self.project).first() or Channel.objects.create(
            team=self.team_a, kind=ChannelKind.PM, project=self.project
        )
        self.allow_editing()
        sent = chat_messages.send_message(self.b_editor, chat.id, body=body(), body_text="hi")
        self.view_only_again()
        for call in (
            lambda: chat_messages.send_message(self.b_editor, chat.id, body=body()),
            lambda: chat_messages.edit_message(self.b_editor, sent.message.id, body=body("x")),
            lambda: chat_messages.delete_message(self.b_editor, sent.message.id),
        ):
            with self.assertRaises(chat_messages.ChatWriteRefused) as raised:
                call()
            self.assertEqual(raised.exception.payload["code"], VIEW_ONLY_CODE)
        self.assertEqual(Message.objects.filter(channel=chat, deleted_at=None).count(), 1)
