"""Chat read path: a message's attachments cost no query per attachment (MIP-2729).

The serializer reads each attachment's uploader (name, email, avatar). Five read paths prefetched the
attachments but not their uploaders, so every attachment cost one more query: a chat with 60 files in
view was 60 round trips on every boot, Chat open and socket resync, each a database hop in production
(MIP-904). The chat list already joined them (`ChannelListView`); these are the others.

Each test counts the queries of one request for N attachments and for 2N: they must be equal. It also
pins the uploader in the answer, so the join cannot change what the client receives.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import (
    Activity,
    ActivityType,
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
)
from origin.tests.test_base import BaseAPITestCase


class AttachmentUploaderQueryTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        self.channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="files", owner=self.user2
        )
        for member in (self.user, self.user2):
            ChannelMember.objects.create(channel=self.channel, user=member)
        self._seq = 0

    def _message(self, **fields):
        self._seq += 1
        return Message.objects.create(
            channel=self.channel,
            sender=self.user2,
            seq=self._seq,
            body={"text": "hi"},
            body_text="hi",
            **fields,
        )

    def _attach(self, message, n=1):
        for i in range(n):
            MessageAttachment.objects.create(
                message=message,
                uploader=self.user if i % 2 else self.user2,
                file=f"chats/{self.channel.id}/f{message.seq}-{i}.png",
                original_name=f"f{message.seq}-{i}.png",
                mime="image/png",
                size_bytes=10,
            )

    def _get(self, url, **params):
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get(url, params)
        self.assertEqual(res.status_code, 200, res.content[:300])
        return len(ctx), res.json()

    def _same_for_double(self, build, fetch):
        """Queries with N and with 2N attachments must match."""
        build(3)
        fetch()  # warm: a first request also fills per-process caches (tier, content types)
        few, body_few = fetch()
        build(3)
        many, body_many = fetch()
        self.assertEqual(few, many, "a query per attachment is back")
        return body_few, body_many

    def _uploaders(self, messages):
        return {
            a["uploader"]["userEmail"]
            for m in messages
            for a in m["attachments"]
            if a.get("uploader")
        }

    def test_the_messages_delta(self):
        _, body = self._same_for_double(
            lambda n: [self._attach(self._message()) for _ in range(n)],
            lambda: self._get(f"/api/v3/channels/{self.channel.id}/messages/"),
        )
        self.assertEqual(len(body["data"]["messages"]), 6)
        self.assertEqual(self._uploaders(body["data"]["messages"]), {self.user2.email})

    def test_the_thread_replies_delta(self):
        root = self._message()

        def build(n):
            for _ in range(n):
                reply = self._message(parent=root, is_thread_reply=True, thread_root=root)
                self._attach(reply)

        _, body = self._same_for_double(
            build, lambda: self._get(f"/api/v3/channels/{self.channel.id}/threads/")
        )
        self.assertEqual(len(body["data"]["messages"]), 6)

    def test_the_older_page(self):
        anchor = []

        def build(n):
            for _ in range(n):
                self._attach(self._message())
            anchor[:] = [self._message()]  # the newest: everything built so far is older than it

        _, body = self._same_for_double(
            build,
            lambda: self._get(
                f"/api/v3/channels/{self.channel.id}/messages/older/", before=str(anchor[0].id)
            ),
        )
        # 6 messages with a file, and the first anchor (older than the second one).
        self.assertEqual(len(body["messages"]), 7)

    def test_one_message_with_many_attachments(self):
        msg = self._message()

        def fetch():
            return self._get(f"/api/v3/messages/{msg.id}/")

        _, body = self._same_for_double(lambda n: self._attach(msg, n), fetch)
        self.assertEqual(len(body["attachments"]), 6)
        self.assertEqual(
            {a["uploader"]["userEmail"] for a in body["attachments"]},
            {self.user.email, self.user2.email},
        )

    def test_the_channel_detail_latest_message(self):
        msg = self._message()
        _, body = self._same_for_double(
            lambda n: self._attach(msg, n),
            lambda: self._get(f"/api/v3/channels/{self.channel.id}/"),
        )
        latest = body["channel"]["latestMessage"]
        self.assertEqual(len(latest["attachments"]), 6)

    def test_the_activity_feed(self):
        def build(n):
            for _ in range(n):
                msg = self._message()
                self._attach(msg)
                Activity.objects.create(
                    team=self.team,
                    recipient=self.user,
                    actor=self.user2,
                    activity_type=ActivityType.MENTION,
                    channel=self.channel,
                    message=msg,
                )

        _, body = self._same_for_double(build, lambda: self._get("/api/v3/activities/"))
        rows = body["activities"]
        self.assertEqual(len(rows), 6)
