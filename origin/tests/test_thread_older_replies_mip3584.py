"""The replies of one thread, a page at a time (MIP-3584).

`GET /api/v3/channels/{id}/messages/older/?thread_root_id=` pages one thread backwards: without
`before` the newest page, with it the page before that reply.
"""

from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
    MessageMention,
    MessageReaction,
)

from .test_message_retention import RetentionTestBase
from .test_quota_monthly import TEST_QUOTAS, _search_engine_with_quotas

PAGE = "origin.views.chat.message_views.MAX_MESSAGES_PER_DELTA"


class ThreadBase(RetentionTestBase):
    def setUp(self):
        super().setUp()
        self.root = self.make_message("root")

    def reply(self, text, **kwargs):
        return self.make_message(text, thread_root=kwargs.pop("root", self.root), **kwargs)

    def older(self, root=None, before=None, channel=None):
        params = {"thread_root_id": str(root.id if root else self.root.id)}
        if before is not None:
            params["before"] = str(before.id)
        return self.client.get(
            f"/api/v3/channels/{(channel or self.channel).id}/messages/older/", params
        )

    def texts(self, res):
        self.assertEqual(res.status_code, 200, res.content[:300])
        return [m["bodyText"] for m in res.data["messages"]]


class ThreadOlderRepliesTests(ThreadBase):
    def test_without_before_the_replies_of_this_thread_only_oldest_first(self):
        other_root = self.make_message("other root")
        self.reply("1", days_ago=2)
        self.reply("2", days_ago=1)
        self.reply("elsewhere", root=other_root)
        self.make_message("in the chat")
        res = self.older()
        self.assertEqual(self.texts(res), ["1", "2"])
        self.assertFalse(res.data["hasMore"])
        self.assertEqual({m["threadRootId"] for m in res.data["messages"]}, {str(self.root.id)})

    def test_a_long_thread_comes_newest_page_first(self):
        replies = [self.reply(str(i)) for i in range(5)]
        with mock.patch(PAGE, 2):
            newest = self.older()
            middle = self.older(before=replies[3])
            oldest = self.older(before=replies[1])
        self.assertEqual(self.texts(newest), ["3", "4"])
        self.assertTrue(newest.data["hasMore"])
        self.assertEqual(self.texts(middle), ["1", "2"])
        self.assertTrue(middle.data["hasMore"])
        self.assertEqual(self.texts(oldest), ["0"])
        self.assertFalse(oldest.data["hasMore"])

    def test_replies_sent_at_the_same_moment_are_each_read_once(self):
        replies = [self.reply(str(i)) for i in range(5)]
        Message.objects.filter(id__in=[r.id for r in replies]).update(ts_sent_at=timezone.now())
        seen, before = [], None
        with mock.patch(PAGE, 2):
            for _ in range(5):
                res = self.older(before=before)
                page = res.data["messages"]
                seen = [m["id"] for m in page] + seen
                if not res.data["hasMore"]:
                    break
                before = Message.objects.get(id=page[0]["id"])
        self.assertEqual(seen, sorted(str(r.id) for r in replies))

    def test_a_reply_also_sent_to_the_chat_is_in_the_thread(self):
        shared = self.reply("shared")
        Message.objects.filter(pk=shared.pk).update(also_in_channel=True)
        self.assertEqual(self.texts(self.older()), ["shared"])

    def test_deleted_replies_are_left_out_and_still_serve_as_before(self):
        self.reply("kept", days_ago=2)
        gone = self.reply("gone", days_ago=1)
        Message.objects.filter(pk=gone.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.texts(self.older()), ["kept"])
        self.assertEqual(self.texts(self.older(before=gone)), ["kept"])

    def test_the_replies_of_a_deleted_message_are_still_read(self):
        self.reply("under it")
        Message.objects.filter(pk=self.root.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.texts(self.older()), ["under it"])

    def test_the_thread_must_be_a_message_of_this_chat(self):
        other = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="other", owner=self.user
        )
        ChannelMember.objects.create(channel=other, user=self.user, role="owner")
        foreign = Message.objects.create(channel=other, sender=self.user, seq=1, body=[])
        Message.objects.create(
            channel=other,
            sender=self.user,
            seq=2,
            body=[],
            is_thread_reply=True,
            thread_root=foreign,
        )
        self.assertEqual(self.older(root=foreign).status_code, 404)
        # A reply is not a thread, also one that the chat shows.
        reply = self.reply("reply")
        Message.objects.filter(pk=reply.pk).update(also_in_channel=True)
        self.assertEqual(self.older(root=reply).status_code, 404)
        res = self.client.get(
            f"/api/v3/channels/{self.channel.id}/messages/older/", {"thread_root_id": "nope"}
        )
        self.assertEqual(res.status_code, 400)

    def test_before_must_be_a_reply_of_this_thread(self):
        other_root = self.make_message("other root")
        elsewhere = self.reply("elsewhere", root=other_root)
        self.reply("mine")
        for message in (elsewhere, other_root, self.root):
            self.assertEqual(self.older(before=message).status_code, 404, message.body_text)
        for bad in ("nope", ""):
            res = self.client.get(
                f"/api/v3/channels/{self.channel.id}/messages/older/",
                {"thread_root_id": str(self.root.id), "before": bad},
            )
            self.assertEqual(res.status_code, 400, bad)

    def test_the_chat_timeline_still_needs_before(self):
        res = self.client.get(f"/api/v3/channels/{self.channel.id}/messages/older/")
        self.assertEqual(res.status_code, 400)

    def test_a_non_member_gets_404(self):
        reply = self.reply("x")
        ChannelMember.objects.filter(channel=self.channel, user=self.user2).delete()
        self.authenticate(self.user2)
        self.assertEqual(self.older().status_code, 404)
        self.assertEqual(self.older(before=reply).status_code, 404)

    @override_settings(SEARCH_ENGINE=_search_engine_with_quotas(TEST_QUOTAS))
    def test_the_history_window_applies(self):
        self.reply("ancient", days_ago=120)
        self.reply("recent", days_ago=1)
        newest = self.reply("newest")
        res = self.older()
        self.assertEqual(self.texts(res), ["recent", "newest"])
        self.assertFalse(res.data["hasMore"])
        self.assertEqual(self.texts(self.older(before=newest)), ["recent"])

    def test_the_page_costs_the_same_for_a_short_or_a_long_thread(self):
        def add(n):
            for _ in range(n):
                reply = self.reply("r")
                MessageReaction.objects.create(message=reply, user=self.user2, emoji="+1")
                MessageMention.objects.create(message=reply, mentioned_user=self.user2)
                MessageAttachment.objects.create(
                    message=reply,
                    uploader=self.user2,
                    file=f"chats/{self.channel.id}/f{reply.seq}.png",
                    original_name="f.png",
                    mime="image/png",
                    size_bytes=10,
                )

        def fetch():
            with CaptureQueriesContext(connection) as ctx:
                res = self.older()
            return len(ctx), len(self.texts(res))

        add(2)
        fetch()  # warm the per-process caches (tier, content types)
        few, two = fetch()
        add(18)
        many, twenty = fetch()
        self.assertEqual((two, twenty), (2, 20))
        self.assertEqual(many, few)
