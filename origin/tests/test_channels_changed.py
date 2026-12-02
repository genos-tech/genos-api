"""`GET /api/v3/channels/changed/?since=` (MIP-2734): which of my chats have anything newer.

The endpoint must never under-report: a chat it leaves out is a chat the realtime service does not ask
about, so a missed message is a stale screen. Each thing the per-chat delta views read has its own test
(a message, a thread reply, a soft-delete, a reaction, a message that moved away), as does everything that
must NOT make a chat appear (another person's chat, a deleted chat, a change older than `since`).
"""

from datetime import timedelta

from django.utils import timezone

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageMovedAway,
    MessageReaction,
)
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v3/channels/changed/"


class ChannelsChangedTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        self.a = self._chat("a", [self.user, self.user2])
        self.b = self._chat("b", [self.user, self.user2])
        self.theirs = self._chat("theirs", [self.user2])  # self.user is not in it
        self.long_ago = timezone.now() - timedelta(days=2)
        self.since = timezone.now() - timedelta(hours=1)
        self._seq = 0

    def _chat(self, title, members, **fields):
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title=title, owner=self.user2, **fields
        )
        for user in members:
            ChannelMember.objects.create(channel=channel, user=user)
        return channel

    def _message(self, channel, updated_at, **fields):
        self._seq += 1
        msg = Message.objects.create(
            channel=channel,
            sender=self.user2,
            seq=self._seq,
            body={"text": "hi"},
            body_text="hi",
            **fields,
        )
        # `ts_updated_at` is auto_now: an UPDATE is the only way to choose the instant.
        Message.objects.filter(pk=msg.pk).update(ts_updated_at=updated_at)
        return msg

    def _get(self, since):
        params = {} if since is None else {"since": since.isoformat()}
        res = self.client.get(URL, params)
        self.assertEqual(res.status_code, 200, res.content[:300])
        return res.json()

    def _ids(self, since=None):
        body = self._get(self.since if since is None else since)
        self.assertFalse(body["all"])
        return set(body["channel_ids"])

    def test_names_nothing_when_nothing_is_newer(self):
        self._message(self.a, self.long_ago)
        body = self._get(self.since)
        self.assertEqual((body["all"], body["channel_ids"]), (False, []))
        self.assertTrue(body["server_time"])

    def test_known_ids_are_every_chat_the_caller_is_in_changed_or_not(self):
        self._message(self.a, timezone.now())
        body = self._get(self.since)
        self.assertEqual(set(body["known_ids"]), {str(self.a.id), str(self.b.id)})
        self.assertEqual(body["channel_ids"], [str(self.a.id)])
        self.assertNotIn(str(self.theirs.id), body["known_ids"])

    def test_names_a_chat_with_a_newer_message_and_only_that_chat(self):
        self._message(self.a, timezone.now())
        self._message(self.b, self.long_ago)
        self.assertEqual(self._ids(), {str(self.a.id)})

    def test_a_thread_reply_counts(self):
        root = self._message(self.b, self.long_ago)
        self._message(self.b, timezone.now(), parent=root, is_thread_reply=True, thread_root=root)
        self.assertEqual(self._ids(), {str(self.b.id)})

    def test_a_soft_deleted_message_counts_so_its_tombstone_reaches_the_client(self):
        msg = self._message(self.a, self.long_ago)
        Message.objects.filter(pk=msg.pk).update(
            deleted_at=timezone.now(), ts_updated_at=timezone.now()
        )
        self.assertEqual(self._ids(), {str(self.a.id)})

    def test_a_reaction_on_an_old_message_counts(self):
        msg = self._message(self.a, self.long_ago)
        MessageReaction.objects.create(user=self.user2, message=msg, emoji="+1")
        self.assertEqual(self._ids(), {str(self.a.id)})

    def test_an_old_reaction_does_not(self):
        msg = self._message(self.a, self.long_ago)
        reaction = MessageReaction.objects.create(user=self.user2, message=msg, emoji="+1")
        MessageReaction.objects.filter(pk=reaction.pk).update(ts_updated_at=self.long_ago)
        self.assertEqual(self._ids(), set())

    def test_a_message_that_moved_away_counts_with_the_delta_views_overlap(self):
        row = MessageMovedAway.objects.create(channel=self.a, message_id=Message().id)
        # Just inside the 5-minute overlap before `since`: the delta view still reports its tombstone.
        MessageMovedAway.objects.filter(pk=row.pk).update(
            moved_at=self.since - timedelta(minutes=4)
        )
        self.assertEqual(self._ids(), {str(self.a.id)})
        MessageMovedAway.objects.filter(pk=row.pk).update(
            moved_at=self.since - timedelta(minutes=6)
        )
        self.assertEqual(self._ids(), set())

    def test_never_names_a_chat_the_caller_is_not_in(self):
        self._message(self.theirs, timezone.now())
        self.assertEqual(self._ids(), set())

    def test_a_chat_the_caller_left_is_not_named(self):
        self._message(self.a, timezone.now())
        ChannelMember.objects.filter(channel=self.a, user=self.user).update(is_deleted=True)
        self.assertEqual(self._ids(), set())

    def test_a_deleted_chat_is_not_named(self):
        self._message(self.a, timezone.now())
        Channel.objects.filter(pk=self.a.pk).update(is_deleted=True)
        self.assertEqual(self._ids(), set())

    def test_without_a_usable_since_the_caller_is_told_to_ask_about_everything(self):
        self._message(self.a, timezone.now())
        for since in (None, timezone.now() - timedelta(days=61)):
            with self.subTest(since=since):
                body = self._get(since)
                self.assertEqual((body["all"], body["channel_ids"]), (True, []))
        res = self.client.get(URL, {"since": "not a date"})
        self.assertEqual(res.json()["all"], True)

    def test_the_answer_for_any_number_of_chats_is_one_query_after_authentication(self):
        for i in range(5):
            chat = self._chat(f"more-{i}", [self.user, self.user2])
            self._message(chat, timezone.now())
        with self.assertNumQueries(2):  # 1 the caller, 2 the chats
            self.client.get(URL, {"since": self.since.isoformat()})

    def test_needs_a_signed_in_caller(self):
        self.client.credentials()
        self.assertIn(
            self.client.get(URL, {"since": self.since.isoformat()}).status_code, (401, 403)
        )
