"""Deleting a thread reply reaches a client that catches up with `?since=` (MIP-3588).

The chat's delta returns the rows changed since the client's last read, so a delete that counts a
parent's `reply_count` down stamps the parent's change time. Nothing else about the parent changes:
it is not edited and nobody is told anything.
"""

from django.utils import timezone

from origin.models.chat.unified_models import Activity, Message
from origin.tests.test_chat_message_writes import ChatWritesCase


class ReplyDeleteDeltaTests(ChatWritesCase):
    def thread(self):
        """A message with two replies, and the time a client read it: after both."""
        channel = self.chat()
        root = self.sent(channel)
        replies = [self.sent(channel, self.user2, parent_id=str(root.id)) for _ in range(2)]
        root.refresh_from_db()
        self.assertEqual(root.reply_count, 2)
        return channel, root, replies, timezone.now()

    def caught_up(self, channel, since):
        """{message id: replyCount} of the top-level rows the delta gives."""
        self.authenticate(self.user)
        res = self.client.get(
            f"/api/v3/channels/{channel.id}/messages/", {"since": since.isoformat()}
        )
        self.assertEqual(res.status_code, 200, res.content)
        return {row["id"]: row["replyCount"] for row in res.json()["data"]["messages"]}

    def assert_only_the_count_changed(self, before, since, channel, activities):
        self.assertEqual(self.caught_up(channel, since), {str(before.id): before.reply_count - 1})
        after = Message.objects.get(pk=before.pk)
        self.assertEqual(
            (after.edited_at, after.deleted_at, after.seq, after.body_text),
            (before.edited_at, None, before.seq, before.body_text),
        )
        self.assertEqual(Activity.objects.count(), activities)

    def test_a_reply_deleted_by_its_sender(self):
        channel, root, replies, since = self.thread()
        activities = Activity.objects.count()
        self.assertEqual(self.caught_up(channel, since), {})

        self.assert_answer(self.delete(replies[0], self.user2), 204)

        self.assert_only_the_count_changed(root, since, channel, activities)

    def test_a_reply_force_deleted(self):
        channel, root, replies, since = self.thread()
        self.assertEqual(self.caught_up(channel, since), {})

        self.authenticate(self.user2)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                f"/api/v3/messages/{replies[0].id}/force-delete/",
                {"confirm": "delete-permanently"},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.content)

        # A force delete takes the reply's activity rows with it, so they are counted after.
        self.assert_only_the_count_changed(root, since, channel, Activity.objects.count())
