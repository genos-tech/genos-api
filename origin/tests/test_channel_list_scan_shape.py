"""`GET /api/v3/channels/`: what the two big per-chat lookups answer, and how they are shaped (MIP-2729).

On 200 chats of 5,000 messages (1M rows) the chat list took 4.3 s with no network in between, from two
lookups, both correct and both far too slow for a reason that is only visible in the query plan:

  * the unread count looked the person's read cursor up once per MESSAGE counted (the cursor subquery was
    correlated to the message row), about a million lookups: 3.1 s. It is now correlated to the CHAT:
    once per chat (0.29 s);
  * the latest message was a DISTINCT ON over every message of every listed chat, which Postgres answered by
    sorting 900,000 rows to keep 200: 1.3 s. It is now one index probe per chat (2.4 ms).

A test cannot see a plan, so it pins what makes the plan: where the cursor subquery is correlated (in the SQL),
and that the answers did not move (which message is the latest, what counts as unread, per chat and per person).
"""

import re
from datetime import timedelta

from django.utils import timezone

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    ReadCursor,
)
from origin.tests.test_base import BaseAPITestCase
from origin.views.chat.channel_views import _annotate_unread

LIST = "/api/v3/channels/"


class ChannelListLatestAndUnreadTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        self.a = self._chat("a")
        self.b = self._chat("b")
        self.empty = self._chat("empty")
        self._seq = {}

    def _chat(self, title):
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title=title, owner=self.user2
        )
        for member in (self.user, self.user2):
            ChannelMember.objects.create(channel=channel, user=member)
        return channel

    def _message(self, channel, **fields):
        self._seq[channel.id] = self._seq.get(channel.id, 0) + 1
        return Message.objects.create(
            channel=channel,
            sender=self.user2,
            seq=self._seq[channel.id],
            body={"text": "hi"},
            body_text="hi",
            **fields,
        )

    def _reply(self, channel, root, **fields):
        return self._message(channel, parent=root, is_thread_reply=True, thread_root=root, **fields)

    def _read_up_to(self, channel, message, user=None):
        ReadCursor.objects.create(
            user=user or self.user,
            channel=channel,
            last_read_message=message,
            last_read_at=timezone.now(),
        )

    def _rows(self):
        res = self.client.get(LIST, {"team_id": str(self.team.team_id)})
        self.assertEqual(res.status_code, 200, res.content[:300])
        return {row["title"]: row for row in res.json()["channels"]}

    # ── the latest message ────────────────────────────────────────────────

    def test_the_latest_message_is_the_newest_one_on_the_main_timeline(self):
        first = self._message(self.a)
        newest = self._message(self.a)
        self._reply(self.a, first)  # a thread reply is not on the main timeline
        self.assertEqual(self._rows()["a"]["latestMessage"]["id"], str(newest.id))

    def test_a_deleted_message_is_never_the_latest(self):
        kept = self._message(self.a)
        gone = self._message(self.a)
        Message.objects.filter(pk=gone.pk).update(deleted_at=timezone.now())
        self.assertEqual(self._rows()["a"]["latestMessage"]["id"], str(kept.id))

    def test_a_thread_reply_also_sent_to_the_chat_can_be_the_latest(self):
        root = self._message(self.a)
        also = self._reply(self.a, root, also_in_channel=True)
        self.assertEqual(self._rows()["a"]["latestMessage"]["id"], str(also.id))

    def test_each_chat_gets_its_own_latest_message_and_an_empty_chat_gets_none(self):
        self._message(self.a)
        a_last = self._message(self.a)
        b_last = self._message(self.b)
        rows = self._rows()
        self.assertEqual(rows["a"]["latestMessage"]["id"], str(a_last.id))
        self.assertEqual(rows["b"]["latestMessage"]["id"], str(b_last.id))
        self.assertIsNone(rows["empty"]["latestMessage"])

    # ── the unread count ──────────────────────────────────────────────────

    def test_unread_is_counted_after_the_callers_cursor_in_each_chat_separately(self):
        a = [self._message(self.a) for _ in range(5)]
        b = [self._message(self.b) for _ in range(5)]
        self._read_up_to(self.a, a[1])  # 3 unread in a
        self._read_up_to(self.b, b[3])  # 1 unread in b
        rows = self._rows()
        self.assertEqual(rows["a"]["unreadCount"], 3)
        self.assertEqual(rows["b"]["unreadCount"], 1)

    def test_a_chat_never_read_counts_every_message(self):
        for _ in range(4):
            self._message(self.a)
        self.assertEqual(self._rows()["a"]["unreadCount"], 4)
        self.assertEqual(self._rows()["empty"]["unreadCount"], 0)

    def test_thread_replies_and_deleted_messages_are_not_unread(self):
        root = self._message(self.a)
        self._reply(self.a, root)
        self._reply(self.a, root, also_in_channel=True)  # on the main timeline: counts
        gone = self._message(self.a)
        Message.objects.filter(pk=gone.pk).update(deleted_at=timezone.now())
        self._message(self.a)
        self.assertEqual(
            self._rows()["a"]["unreadCount"], 3
        )  # root, the also-in-chat reply, the last

    def test_another_persons_cursor_does_not_move_my_count(self):
        msgs = [self._message(self.a) for _ in range(4)]
        self._read_up_to(self.a, msgs[3], user=self.user2)
        self.assertEqual(self._rows()["a"]["unreadCount"], 4)

    def test_a_thread_cursor_is_not_the_chats_cursor(self):
        root = self._message(self.a)
        self._message(self.a)
        reply = self._reply(self.a, root)
        ReadCursor.objects.create(
            user=self.user,
            channel=self.a,
            last_read_message=reply,
            thread_root=root,
            last_read_at=timezone.now() - timedelta(hours=1),
        )
        self.assertEqual(self._rows()["a"]["unreadCount"], 2)

    def test_unread_is_exact_up_to_99_and_stops_at_100(self):
        """The client shows 100 and more as "99+" (MIP-2729)."""
        for unread, expected in ((0, 0), (42, 42), (99, 99), (100, 100), (150, 100)):
            with self.subTest(unread=unread):
                Message.objects.filter(channel=self.a).delete()
                for _ in range(unread):
                    self._message(self.a)
                self.assertEqual(self._rows()["a"]["unreadCount"], expected)

    # ── the shape that keeps the plan cheap ──────────────────────────────

    def test_the_read_cursor_lookup_is_correlated_to_the_chat_not_to_each_message(self):
        sql = str(_annotate_unread(Channel.objects.all(), self.user, cutoff=None).query)
        cursor = re.search(r'FROM "origin_readcursor".*?LIMIT 1', sql, re.S)
        self.assertIsNotNone(cursor, sql)
        text = cursor.group(0)
        self.assertRegex(
            text,
            r'"channel_id" = \("origin_channel"\."id"\)',
            "the cursor must be looked up once per chat (a lookup per message counted is a million "
            "lookups on a big chat list)",
        )
        self.assertNotRegex(text, r'"channel_id" = \(V0\."channel_id"\)')
