"""A collected answer follows later removals of messages and task comments (MIP-3077)."""

from django.core.cache import cache

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.search_engine.models import AgentStep
from origin.services import message_tombstone, retention
from origin.tests.slack_fixtures import build_zip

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

    def collect_chat(self, channel=None, **kwargs):
        channel = channel or self.channel
        return self.collect(
            "fetch_chat_thread", {"chat_type": "gm", "chat_id": str(channel.id)}, **kwargs
        )

    def test_a_chat_source_without_a_thread(self):
        message = self.message(2)
        run = self.collect_chat()
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        message_tombstone.tombstone_message(message)

        self.assertEqual(self.found(client=self.client2), [])
        self.index_pass()
        self.assertEqual(self.found(client=self.client2), [])

    def test_another_chat_and_earlier_removals_change_nothing(self):
        message_tombstone.tombstone_message(self.message(2))
        other = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="Other")
        elsewhere = Message.objects.create(
            channel=other, sender=self.user, seq=1, body=[], body_text="m"
        )
        run = self.collect_chat()

        message_tombstone.tombstone_message(elsewhere)

        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

    def test_a_mentioned_chat(self):
        run = self.collect_task_answer()
        run.mentions = [{"type": "chat", "chat_type_label": "gm", "chat_id": str(self.channel.id)}]
        run.save(update_fields=["mentions"])
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        message_tombstone.tombstone_message(self.root)

        self.assertEqual(self.found(client=self.client2), [])

    def test_blanked_step_results(self):
        run = self.collect_chat()
        AgentStep.objects.filter(run=run).update(**retention._STEP_BLANK_TO)

        message_tombstone.tombstone_message(self.root)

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


class ImportUndoTests(AnswerAccessTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        data = {"team_id": self.tid, "file": build_zip()}
        res = self.client.post("/api/v2/team/import/slack/", data, format="multipart")
        self.assertEqual(res.status_code, 201, res.data)
        self.import_run = res.data["run_id"]
        self.channel = Channel.objects.get(team=self.team, title="general")
        # A message of a member's own keeps the chat through the undo.
        seq = Message.objects.filter(channel=self.channel).order_by("-seq").first().seq
        Message.objects.create(
            channel=self.channel, sender=self.user, seq=seq + 1, body=[], body_text="m"
        )

    def undo(self):
        res = self.client.post(
            f"/api/v2/team/import/slack/runs/{self.import_run}/undo/",
            {"team_id": self.tid},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)

    def check(self, **source):
        run = self.collect(
            "fetch_chat_thread", {"chat_type": "gm", "chat_id": str(self.channel.id), **source}
        )
        self.assertEqual(self.found(client=self.client2), [str(run.run_id)])

        self.undo()

        self.assertEqual(self.found(client=self.client2), [])

    def test_a_chat_source(self):
        self.check()

    def test_a_thread_source(self):
        root = Message.objects.get(channel=self.channel, body_text__startswith="Hello")
        Message.objects.create(
            channel=self.channel,
            sender=self.user,
            seq=1000,
            body=[],
            body_text="m",
            parent=root,
            thread_root=root,
            is_thread_reply=True,
        )
        self.check(thread_id=str(root.id))
