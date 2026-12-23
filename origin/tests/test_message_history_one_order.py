"""The first load of a chat and the pages before it read messages in one order, `(ts_sent_at, id)`
(MIP-3590).

Several messages can carry the same `ts_sent_at` (an import, a bulk write). When such a group sits
where the first load stops, loading on to the start still gives each message once.
"""

import uuid
from datetime import timedelta

from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.views.utils.incremental import MAX_MESSAGES_PER_DELTA

from .test_base import BaseAPITestCase

# The group sharing one time, in the order it is written: not the order of the ids.
TIED = [7, 2, 9, 0, 4, 1, 8, 3, 6, 5]
# How many of the group the first load has room for.
ROOM = 5


class MessageHistoryOneOrderTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Room", owner=self.user
        )
        ChannelMember.objects.create(channel=self.channel, user=self.user, role="owner")
        self.authenticate()
        self.seq = 0
        self.start = timezone.now() - timedelta(hours=1)

    def write(self, ids, at, root=None):
        """Messages with these ids, all sent `at` seconds after `self.start`."""
        rows = []
        for message_id in ids:
            self.seq += 1
            rows.append(
                Message(
                    id=message_id,
                    channel=self.channel,
                    sender=self.user,
                    seq=self.seq,
                    body=[],
                    body_text=str(self.seq),
                    parent=root,
                    thread_root=root,
                    is_thread_reply=root is not None,
                )
            )
        Message.objects.bulk_create(rows)
        Message.objects.filter(id__in=ids).update(ts_sent_at=self.start + timedelta(seconds=at))
        return [str(i) for i in ids]

    def history(self, older, root=None):
        """`older` messages, the tied group, then enough to leave the first load `ROOM` places.
        Returns every id as the one order has them, oldest first."""
        ids = []
        for n in range(older):
            ids += self.write([uuid.uuid4()], n, root)
        ids += sorted(self.write([uuid.UUID(int=1000 + n) for n in TIED], 100, root))
        for n in range(MAX_MESSAGES_PER_DELTA - ROOM):
            ids += self.write([uuid.uuid4()], 200 + n, root)
        return ids

    def get(self, path, **params):
        res = self.client.get(f"/api/v3/channels/{self.channel.id}/{path}/", params)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def test_loading_to_the_start_gives_every_message_once(self):
        ids = self.history(older=3)

        first = [m["id"] for m in self.get("messages")["data"]["messages"]]
        older = self.get("messages/older", before=first[0])

        self.assertEqual(first, ids[-MAX_MESSAGES_PER_DELTA:])
        self.assertEqual([m["id"] for m in older["messages"]], ids[:-MAX_MESSAGES_PER_DELTA])
        self.assertFalse(older["hasMore"])

    def test_thread_replies_are_cut_and_listed_in_the_same_order(self):
        (root_id,) = self.write([uuid.uuid4()], 0)
        ids = self.history(older=3, root=Message.objects.get(id=root_id))

        replies = [m["id"] for m in self.get("threads")["data"]["messages"]]

        self.assertEqual(replies, ids[-MAX_MESSAGES_PER_DELTA:])
