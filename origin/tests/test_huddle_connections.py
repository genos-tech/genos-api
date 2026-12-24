"""Every connection to a huddle is counted as LiveKit bills it, and once (MIP-3657)."""

from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta
from unittest import mock

from django.core.cache import cache
from django.test import override_settings

from origin.models.chat.huddle_models import Huddle, HuddleParticipant, HuddleUsage
from origin.services import huddle_connections, huddles, livekit, throttles
from origin.services.account_deletion import delete_account
from origin.services.channel_delete import HARD, delete_group_chat
from origin.tests.huddle_support import NOW, HuddleMixin, webhook
from origin.tests.test_base import BaseAPITestCase


class ConnectionsBase(HuddleMixin, BaseAPITestCase):
    def counted(self) -> int:
        return sum(HuddleUsage.objects.values_list("seconds", flat=True))

    def hook(self, kind, row, sid, *, joined=NOW, at=NOW, room_sid="RM_first"):
        body = webhook(
            f"participant_{kind}", row.huddle, row, sid=sid, joined=joined, at=at, room_sid=room_sid
        )
        with self.captureOnCommitCallbacks(execute=True):
            answer = self.post_hook(body)
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()["detail"]

    def connect(self, row, sid, *, joined=NOW, seconds=0):
        self.hook("joined", row, sid, joined=joined, at=joined)
        self.hook("left", row, sid, joined=joined, at=joined + seconds)

    def joined_row(self, person=None):
        """A person who has a token and has not come in yet."""
        answer = self.join(person or self.user)
        return HuddleParticipant.objects.get(pk=answer.json()["participantId"])


class LeastTimeTests(ConnectionsBase):
    def test_the_least_a_connection_counts(self):
        for seconds, expected in ((0, 10), (3, 10), (10, 10), (11, 11), (60, 60)):
            with self.subTest(seconds=seconds):
                before = self.counted()
                row = self.enter(self.user, self.make_chat(self.user, self.user2))
                self.leave(row, at=NOW + seconds)
                self.assertEqual(self.counted() - before, expected)
                self.assertEqual(Huddle.objects.get(pk=row.huddle_id).participant_seconds, expected)

    def test_a_part_of_a_second_is_a_second(self):
        row = self.joined_row()
        body = webhook("participant_left", row.huddle, row, at=NOW + 21)
        body["participant"]["joinedAtMs"] = str(NOW * 1000 + 400)
        self.post_hook(body)
        self.assertEqual(self.counted(), 21)

    def test_a_connection_that_another_one_took_over(self):
        row = self.enter(self.user, sid="PA_1")
        self.hook("joined", row, "PA_2", joined=NOW + 2, at=NOW + 2)
        self.hook("left", row, "PA_1", at=NOW + 2)
        self.assertEqual(self.counted(), 10)

    def test_at_the_end_of_a_month_every_second_is_in_a_month(self):
        start = datetime(2026, 5, 31, 23, 59, 57, tzinfo=UTC)
        row = self.enter(self.user, at=int(start.timestamp()))
        self.leave(row, joined=int(start.timestamp()), at=int(start.timestamp()) + 5)
        months = dict(HuddleUsage.objects.values_list("month", "seconds"))
        self.assertEqual(months, {date(2026, 5, 1): 3, date(2026, 6, 1): 7})

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES=1, HUDDLES_TOTAL_MONTHLY_MINUTES=1)
    def test_many_connections_within_a_second_use_up_the_minutes(self):
        row, now = self.joined_row(), int(time.time())
        for i in range(300):
            self.connect(row, f"PA_{i}", joined=now)
        self.assertEqual(Huddle.objects.get().participant_seconds, 3000)
        self.assertEqual(self.counted(), 3000)
        answer = self.join(self.user2, self.make_chat(self.user, self.user2))
        self.assertEqual((answer.status_code, answer.json()["code"]), (403, "huddle_minutes_used"))


class NoOpenHuddleTests(ConnectionsBase):
    """Connections that the rows of an open huddle do not know."""

    def ended(self):
        """A person's row in a huddle that ended, with 60 seconds counted."""
        row = self.enter(self.user)
        self.finish(row.huddle, at=NOW + 60)
        self.assertEqual(self.counted(), 60)
        return row

    def test_to_a_huddle_that_ended(self):
        row = self.ended()
        for i in range(20):
            self.connect(row, f"PA_after{i}", joined=NOW + 100 + i * 5, seconds=5)
        self.assertEqual(self.counted(), 60 + 200)
        huddle = Huddle.objects.get(pk=row.huddle_id)
        self.assertEqual(huddle.participant_seconds, 260)
        self.assertEqual(huddle.ended_at.timestamp(), NOW + 60)
        self.assertFalse(HuddleParticipant.objects.filter(present=True).exists())
        self.assertEqual(HuddleUsage.objects.get().team_id, self.team.team_id)

    def test_told_again_it_counts_once(self):
        row = self.ended()
        for _ in range(3):
            self.connect(row, "PA_after", joined=NOW + 100, seconds=30)
        self.assertEqual(self.counted(), 90)

    def test_the_connection_that_the_end_closed_is_not_counted_again(self):
        row = self.ended()
        cache.clear()  # the row alone knows it
        self.hook("left", row, f"PA_{row.pk}", at=NOW + 61)
        self.assertEqual(self.counted(), 60)

    def test_it_is_closed_and_its_token_ended(self):
        row = self.ended()
        self.asked.clear()
        self.hook("joined", row, "PA_after", joined=NOW + 100, at=NOW + 100)
        room = row.huddle.room_name
        self.assertEqual(self.asked, [("delete", room), ("remove", room, str(row.pk))])

    def test_with_an_id_that_was_replaced(self):
        row = self.enter(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            huddles.after_sessions_ended(self.user.id)
        before = self.counted()
        self.assertAlmostEqual(before, time.time() - NOW, delta=5)
        # The end of the connection that was put out: its time is counted.
        self.hook("left", row, f"PA_{row.pk}", at=int(time.time()))
        self.assertEqual(self.counted(), before)
        # New ones with the old id.
        for _ in range(2):
            self.connect(row, "PA_again", joined=NOW + 100, seconds=25)
        self.connect(row, "PA_once_more", joined=NOW + 200, seconds=1)
        self.assertEqual(self.counted(), before + 25 + 10)
        self.assertEqual(Huddle.objects.get(pk=row.huddle_id).participant_seconds, self.counted())

    def test_of_a_deleted_account(self):
        row = self.enter(self.user2)
        delete_account(self.user2)
        before = self.counted()
        self.hook("left", row, f"PA_{row.pk}", at=int(time.time()))
        self.assertEqual(self.counted(), before)
        self.connect(row, "PA_again", joined=NOW + 100, seconds=25)
        self.assertEqual(self.counted(), before + 25)

    def test_to_a_huddle_whose_row_is_gone_counts_for_all_teams(self):
        row = self.enter(self.user)
        self.assertEqual(row.huddle.channel_id, self.chat.id)  # read before it is gone
        with self.captureOnCommitCallbacks(execute=True):
            delete_group_chat(self.chat, mode=HARD)
        self.assertFalse(Huddle.objects.filter(pk=row.huddle_id).exists())
        before = self.counted()
        self.hook("left", row, f"PA_{row.pk}", at=int(time.time()))
        self.assertEqual(self.counted(), before)
        for _ in range(2):
            self.connect(row, "PA_again", joined=NOW + 100, seconds=25)
        self.assertEqual(self.counted(), before + 25)
        self.assertEqual(HuddleUsage.objects.get(team=None).seconds, 25)

    def test_an_older_connection_that_is_heard_of_late(self):
        row = self.enter(self.user, sid="PA_new", at=NOW + 100)
        for _ in range(2):
            self.hook("left", row, "PA_old", joined=NOW, at=NOW + 40)
        self.assertEqual(self.counted(), 40)
        row.refresh_from_db()
        self.assertEqual((row.present, row.connection_sid), (True, "PA_new"))

    def test_two_connections_of_the_same_moment_told_again(self):
        row = self.joined_row()
        for _ in range(3):
            self.connect(row, "PA_1", seconds=4)
            self.connect(row, "PA_2", seconds=4)
        self.assertEqual(self.counted(), 20)

    def test_a_failure_is_counted_when_it_is_sent_again(self):
        row = self.ended()
        left = webhook(
            "participant_left", row.huddle, row, sid="PA_after", joined=NOW + 100, at=NOW + 130
        )
        with (
            mock.patch.object(huddles, "_save_spent", side_effect=RuntimeError("boom")),
            self.assertLogs("origin.views.chat.huddle_views", level="ERROR"),
        ):
            self.assertEqual(self.post_hook(left).status_code, 500)
        self.assertEqual(self.counted(), 60)
        self.post_hook(left)
        self.assertEqual(self.counted(), 90)

    def test_without_the_cache_it_is_counted(self):
        row = self.ended()
        with (
            mock.patch.object(throttles, "_down_until", 0.0),
            mock.patch.object(
                huddle_connections.throttles, "throttle_cache", side_effect=throttles.CacheDown
            ),
        ):
            self.connect(row, "PA_after", joined=NOW + 100, seconds=30)
        self.assertEqual(self.counted(), 90)


class NeverInTests(ConnectionsBase):
    """`participant_connection_aborted`: it closed before the person was in."""

    def test_it_counts_once_and_changes_nothing_else(self):
        row = self.joined_row()
        for _ in range(2):
            self.hook("connection_aborted", row, "PA_1", at=NOW + 4)
        self.assertEqual(self.counted(), 10)
        row.refresh_from_db()
        self.assertEqual((row.present, row.joined_at, row.connection_sid), (False, None, ""))
        self.assertIsNone(Huddle.objects.get().started_at)
        self.push.assert_not_called()
        self.assertEqual(self.asked, [])

    def test_whoever_is_in_stays_in(self):
        row = self.enter(self.user)
        self.hook("connection_aborted", row, "PA_2", joined=NOW + 20, at=NOW + 32)
        row.refresh_from_db()
        self.assertTrue(row.present)
        self.assertEqual(self.counted(), 12)
        self.leave(row)
        self.assertEqual(self.counted(), 72)

    def test_to_a_huddle_that_ended_or_with_an_unknown_id(self):
        row = self.enter(self.user)
        room = row.huddle.room_name
        unknown = HuddleParticipant(huddle=row.huddle)
        self.hook("connection_aborted", unknown, "PA_2", at=NOW + 3)
        self.assertEqual(self.asked, [("remove", room, str(unknown.pk))])
        self.assertEqual(self.counted(), 10)
        self.finish(row.huddle, at=NOW + 60)
        self.asked.clear()
        self.hook("connection_aborted", row, "PA_3", joined=NOW + 90, at=NOW + 93)
        self.assertEqual(self.asked, [("delete", room), ("remove", room, str(row.pk))])
        self.assertEqual(self.counted(), 10 + 60 + 10)


class OftenTests(ConnectionsBase):
    """One person, `MAX_CONNECTIONS_A_MINUTE`."""

    most = livekit.MAX_CONNECTIONS_A_MINUTE

    def setUp(self):
        super().setUp()
        # The start of a minute, and "now" in it: the count is per minute of the clock.
        self.start = int(time.time()) // 60 * 60
        clock = mock.patch.object(huddle_connections, "time", lambda: self.start + 59)
        clock.start()
        self.addCleanup(clock.stop)

    def come_back(self, row, times, *, first=0, start=None):
        for i in range(first, first + times):
            at = (start or self.start) + i % 60
            self.hook("joined", row, f"PA_{start}_{i}", joined=at, at=at)

    def is_in(self, person):
        return HuddleParticipant.objects.filter(user=person, present=True).exists()

    def test_more_than_our_own_app_can_ask_for(self):
        """The app joins again by itself after a lost connection, and waits when it is told 429."""
        joins, _seconds = throttles.parse_rate(throttles.HuddleJoinThrottle.rate)
        self.assertGreater(self.most, joins)

    def test_up_to_the_number_nothing_happens(self):
        row = self.joined_row()
        self.come_back(row, self.most)
        self.assertTrue(self.is_in(self.user))
        self.assertEqual(self.asked, [])
        self.assertEqual(self.join(self.user).status_code, 200)

    def test_one_more_puts_the_person_out_of_every_call_for_this_minute(self):
        row = self.joined_row()
        other_chat = self.make_chat(self.user, self.user2)
        waiting = HuddleParticipant.objects.get(
            pk=self.join(self.user, other_chat).json()["participantId"]
        )
        with self.assertLogs("origin.services.huddles", level="WARNING") as logs:
            self.come_back(row, self.most + 1)
        self.assertNotIn(str(self.user.pk), "\n".join(logs.output))
        self.assertFalse(self.is_in(self.user))
        self.assertCountEqual(
            self.asked,
            [("remove", r.huddle.room_name, str(r.pk)) for r in (row, waiting)],
        )
        # The tokens they hold name ids that nobody has now.
        ids = HuddleParticipant.objects.filter(user=self.user).values_list("pk", flat=True)
        self.assertFalse({row.pk, waiting.pk} & set(ids))
        answer = self.join(self.user)
        self.assertEqual(
            (answer.status_code, answer.json()["code"]), (429, "huddle_too_many_connections")
        )
        self.assertEqual(self.join(self.user2).status_code, 200)

    def test_connections_that_never_got_in_are_counted_with_the_others(self):
        row = self.joined_row()
        self.come_back(row, self.most)
        self.hook("connection_aborted", row, "PA_x", joined=self.start + 40, at=self.start + 41)
        self.assertFalse(self.is_in(self.user))
        self.assertEqual(self.join(self.user).status_code, 429)

    def test_a_minute_later_they_may_join(self):
        self.come_back(self.joined_row(), self.most + 1)
        with mock.patch.object(huddle_connections, "time", lambda: self.start + 60):
            self.assertEqual(self.join(self.user).status_code, 200)

    def test_the_minute_is_the_one_they_connected_in(self):
        """Events that come late, all at once, are not many connections in one minute."""
        row = self.joined_row()
        for minute in range(4):
            self.come_back(row, self.most // 2, start=self.start - 600 + minute * 60)
        self.assertTrue(self.is_in(self.user))
        self.assertEqual(self.asked, [])

    def test_the_same_connection_told_again_is_one(self):
        row = self.joined_row()
        for _ in range(self.most + 5):
            self.hook("joined", row, "PA_same", joined=self.start, at=self.start)
        for _ in range(self.most + 5):
            self.hook("left", row, "PA_same", joined=self.start, at=self.start + 9)
        self.assertEqual(self.join(self.user).status_code, 200)
        self.assertEqual(self.asked, [])

    def test_people_are_counted_apart(self):
        one, two = self.joined_row(self.user), self.joined_row(self.user2)
        self.come_back(one, self.most)
        for i in range(self.most):
            at = self.start + i
            self.hook("joined", two, f"PA_two{i}", joined=at, at=at)
        self.assertTrue(self.is_in(self.user) and self.is_in(self.user2))

    def test_without_the_cache_nobody_is_stopped(self):
        row = self.joined_row()
        with mock.patch.object(
            huddle_connections.throttles, "throttle_cache", side_effect=throttles.CacheDown
        ):
            self.come_back(row, self.most + 5)
            self.assertEqual(self.join(self.user).status_code, 200)
        self.assertTrue(self.is_in(self.user))
        self.assertEqual(self.counted(), 10 * (self.most + 4))


class RememberedTests(BaseAPITestCase):
    def test_a_connection_is_remembered_longer_than_livekit_sends_an_event_again(self):
        self.assertGreaterEqual(huddle_connections.REMEMBER, timedelta(hours=1))
