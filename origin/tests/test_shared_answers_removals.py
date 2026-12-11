"""A collected answer follows later removals of messages and task comments (MIP-3077)."""

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.services import message_tombstone

from .test_shared_answers_access import AnswerAccessTestCase


class RemovalTests(AnswerAccessTestCase):
    def setUp(self):
        super().setUp()
        self.channel = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="G")
        ChannelMember.objects.create(channel=self.channel, user=self.user)
        ChannelMember.objects.create(channel=self.channel, user=self.user2)
        self.root = self.message(1)

    def message(self, seq, **extra):
        return Message.objects.create(
            channel=self.channel, sender=self.user, seq=seq, body=[], body_text="m", **extra
        )

    def test_a_thread_source(self):
        reply = self.message(2, parent=self.root, thread_root=self.root, is_thread_reply=True)
        run = self.collect(
            "fetch_chat_thread",
            {"chat_type": "gm", "chat_id": str(self.channel.id), "thread_id": str(self.root.id)},
        )
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        message_tombstone.tombstone_message(reply)

        self.assertEqual(self.found(client=self.client2), [])

    def test_a_task_comment_source(self):
        res = self.client.post(
            "/api/v2/task/comment/",
            {"task_id": self.task.task_id, "comment_body": []},
            format="json",
        )
        self.assertLess(res.status_code, 300, res.data)
        comment = self.task.task_comments.get()
        run = self.collect_task_answer()
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        res = self.client.delete(
            f"/api/v2/task/comment/?task_id={self.task.task_id}&comment_id={comment.comment_id}"
        )
        self.assertEqual(res.status_code, 200, res.data)

        self.assertEqual(self.found(client=self.client2), [])
