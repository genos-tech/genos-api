"""MIP-2722: `?read_state=1` lets a client keep its feed with a delta instead of re-downloading it.

A row has no update time, so `since` never re-serves one that was read on another device. The
first page now lists the ids still unread, and a cached row whose message changed is served again.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.utils import timezone

from origin.models.chat.unified_models import Activity, ChannelMember, Message
from origin.tests.test_activity_feed_tombstone import FeedBase
from origin.views.chat import activity_views_v3


class ReadStateTests(FeedBase):
    def setUp(self):
        super().setUp()
        self.chat = self.group_chat(self.user, self.user2)
        self.hour_ago = timezone.now() - timedelta(hours=1)
        self.old = self.activity(self.chat, when=timezone.now() - timedelta(days=2), text="old")
        self.other = self.activity(self.chat, when=timezone.now() - timedelta(days=3), text="two")
        # The messages were last touched when they were written, before `since`.
        Message.objects.update(ts_updated_at=timezone.now() - timedelta(days=2))

    def delta(self, **params):
        return self.get(since=self.hour_ago.isoformat(), team_id=str(self.chat.team_id), **params)

    def test_a_read_elsewhere_reaches_the_delta(self):
        before = self.delta(read_state="1")
        self.assertEqual(set(before["unread_ids"]), {str(self.old.id), str(self.other.id)})
        # Device B reads one.
        self.assertEqual(
            self.client.put(f"/api/v3/activities/{self.old.id}/read/").status_code, 200
        )
        after = self.delta(read_state="1")
        self.assertEqual(after["unread_ids"], [str(self.other.id)])
        self.assertEqual(self.ids(after), set())

    def test_only_own_rows_of_this_team_in_the_window(self):
        Activity.objects.filter(pk=self.old.pk).update(recipient=self.user2)
        Activity.objects.filter(pk=self.other.pk).update(
            ts_created_at=timezone.now() - timedelta(days=31)
        )
        self.assertEqual(self.delta(read_state="1")["unread_ids"], [])

    def test_without_the_flag_nothing_changes(self):
        self.assertNotIn("unread_ids", self.delta())

    def test_a_cursor_page_carries_no_list(self):
        with mock.patch.object(activity_views_v3, "_MAX_ROWS", 1):
            since = (timezone.now() - timedelta(days=10)).isoformat()
            first = self.get(since=since, read_state="1")
            second = self.get(since=since, read_state="1", cursor=first["next_cursor"])
        self.assertIn("unread_ids", first)
        self.assertNotIn("unread_ids", second)

    def test_too_many_unread_says_so_instead_of_a_short_list(self):
        with mock.patch.object(activity_views_v3, "_MAX_LISTED_IDS", 1):
            data = self.delta(read_state="1")
            self.assertIsNone(data["ids"])
            self.assertIsNone(data["unread_ids"])
        with mock.patch.object(activity_views_v3, "_MAX_LISTED_IDS", 2):
            self.assertEqual(len(self.delta(read_state="1")["unread_ids"]), 2)

    def test_an_edited_message_is_served_again(self):
        Message.objects.filter(pk=self.old.message_id).update(
            body_text="edited", ts_updated_at=timezone.now()
        )
        self.assertEqual(self.ids(self.delta(read_state="1")), {str(self.old.id)})
        # An older client keeps today's answer: only a delete re-serves the row.
        self.assertEqual(self.ids(self.delta()), set())

    def test_ids_name_every_listed_row_so_a_deleted_one_can_be_dropped(self):
        Activity.objects.filter(pk=self.old.pk).update(is_read=True)
        self.assertEqual(
            set(self.delta(read_state="1")["ids"]), {str(self.old.id), str(self.other.id)}
        )
        Activity.objects.filter(pk=self.other.pk).delete()
        self.assertEqual(self.delta(read_state="1")["ids"], [str(self.old.id)])

    def test_a_chat_the_caller_left_is_not_listed(self):
        ChannelMember.objects.filter(channel=self.chat, user=self.user).delete()
        data = self.delta(read_state="1")
        self.assertEqual((data["ids"], data["unread_ids"]), ([], []))
