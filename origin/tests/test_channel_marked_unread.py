"""A person's own "unread" mark on a chat (`ReadCursor.marked_unread_at`).

The mark is theirs alone: it shows in their chat list and app badge, leaves the read place where it
is, and stays until they open the chat.
"""

import uuid

from django.urls import reverse

from origin.models.chat.unified_models import Activity, ActivityType, ReadCursor
from origin.services.unread_badge import unread_badge_total

from .test_channel_hide import _Base


class _Marked(_Base):
    def url(self, channel=None):
        return reverse("v3_channel_unread", args=[(channel or self.dm).id])

    def mark(self, user=None, channel=None):
        return self.call(user or self.user, "post", self.url(channel))

    def clear(self, user=None, channel=None):
        return self.call(user or self.user, "delete", self.url(channel))

    def row(self, user=None, channel=None):
        res = self.call(user or self.user, "get", reverse("v3_channel_list"))
        wanted = str((channel or self.dm).id)
        return next(c for c in res.data["channels"] if c["id"] == wanted)

    def read_to(self, message_id, user=None, channel=None):
        url = reverse("v3_read_cursor", args=[(channel or self.dm).id])
        res = self.call(user or self.user, "put", url, {"last_read_message_id": message_id})
        self.assertEqual(res.status_code, 200, res.data)

    def read_chat(self, channel=None):
        """A chat with one message from the other person, read."""
        message_id = self.send(self.user2, channel=channel).data["id"]
        self.read_to(message_id, channel=channel)
        self.push.reset_mock()
        return message_id


class MarkTests(_Marked):
    def test_a_marked_chat_says_so_in_my_list_only(self):
        self.read_chat()
        self.assertIs(self.row()["markedUnread"], False)

        self.assertEqual(self.mark().status_code, 204)

        self.assertIs(self.row()["markedUnread"], True)
        self.assertIs(self.row(self.user2)["markedUnread"], False)

    def test_the_read_place_the_counts_and_the_activities_stay(self):
        message_id = self.read_chat()
        activity = Activity.objects.create(
            team=self.team,
            recipient=self.user,
            actor=self.user2,
            channel=self.dm,
            message_id=message_id,
            activity_type=ActivityType.MENTION,
            is_read=True,
        )

        self.mark()

        row = self.row()
        self.assertEqual(row["unreadCount"], 0)
        self.assertEqual(row["lastReadSeq"], 1)
        self.assertIsNone(row["unreadMentionSeq"])
        activity.refresh_from_db()
        self.assertTrue(activity.is_read)
        cursor = ReadCursor.objects.get(user=self.user, channel=self.dm)
        self.assertEqual(str(cursor.last_read_message_id), message_id)

    def test_a_chat_with_no_read_place_can_be_marked(self):
        self.send(self.user, channel=self.gm)
        self.assertEqual(self.mark(channel=self.gm).status_code, 204)
        self.assertIs(self.row(channel=self.gm)["markedUnread"], True)

    def test_clearing_takes_the_mark_off(self):
        self.read_chat()
        self.mark()

        self.assertEqual(self.clear().status_code, 204)

        self.assertIs(self.row()["markedUnread"], False)

    def test_clearing_a_chat_with_no_read_place_makes_none(self):
        self.assertEqual(self.clear(channel=self.gm).status_code, 204)
        self.assertFalse(ReadCursor.objects.filter(channel=self.gm).exists())

    def test_reading_on_keeps_the_mark(self):
        """Only opening the chat clears it: an open pane in the background reads new messages."""
        self.read_chat()
        self.mark()
        self.read_to(self.send(self.user2).data["id"])
        self.assertIs(self.row()["markedUnread"], True)

    def test_removing_the_chat_from_the_sidebar_clears_it(self):
        self.read_chat()
        self.mark()
        self.call(self.user, "post", self.hide_url)
        self.assertFalse(
            ReadCursor.objects.filter(
                user=self.user, channel=self.dm, marked_unread_at__isnull=False
            ).exists()
        )

    def test_my_apps_are_told_once_per_change(self):
        self.read_chat()

        self.mark()
        self.mark()
        self.assertEqual(self.told_ids(), [str(self.user.id)])

        self.push.reset_mock()
        self.clear()
        self.clear()
        self.assertEqual(self.told_ids(), [str(self.user.id)])

    def test_someone_outside_the_chat_gets_not_found(self):
        for method in ("post", "delete"):
            res = self.call(self.outsider, method, self.url())
            self.assertEqual(res.status_code, 404)
        missing = reverse("v3_channel_unread", args=[uuid.uuid4()])
        self.assertEqual(self.call(self.user, "post", missing).status_code, 404)
        self.assertFalse(ReadCursor.objects.filter(user=self.outsider).exists())

    def test_signed_out_is_refused(self):
        self.client.force_authenticate(user=None)
        self.client.credentials()
        self.assertEqual(self.client.post(self.url()).status_code, 401)


class BadgeTests(_Marked):
    def test_a_marked_chat_counts_on_the_app_icon(self):
        self.read_chat()
        before = unread_badge_total(self.user.id, self.team.team_id)

        self.mark()

        self.assertEqual(unread_badge_total(self.user.id, self.team.team_id), before + 1)

    def test_also_when_the_last_word_is_mine(self):
        self.send(self.user, channel=self.gm)
        before = unread_badge_total(self.user.id, self.team.team_id)

        self.mark(channel=self.gm)

        self.assertEqual(unread_badge_total(self.user.id, self.team.team_id), before + 1)

    def test_not_for_a_chat_with_no_message_to_show(self):
        before = unread_badge_total(self.user.id, self.team.team_id)
        self.mark(channel=self.gm)
        self.assertEqual(unread_badge_total(self.user.id, self.team.team_id), before)
