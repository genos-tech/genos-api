"""The periodic check of huddles against LiveKit's own list (MIP-3531)."""

from __future__ import annotations

import io
import time
from datetime import timedelta
from unittest import mock

import requests
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.chat.unified_models import Channel, ChannelMember
from origin.services import huddle_repair, livekit
from origin.tests.huddle_support import (
    KEY,
    NOW,
    ON,
    SECRET,
    FreshLiveKitMixin,
    HuddleMixin,
    moment,
    webhook,
)
from origin.tests.railway_ts import env_values
from origin.tests.test_base import BaseAPITestCase
from origin.tests.test_railway_schedule_tick_env import RAILWAY_TS

# A second so recent that nobody has been alone for ten minutes. `RepairBase` takes it for each test.
LATELY = 0


class RepairBase(HuddleMixin, BaseAPITestCase):
    def setUp(self):
        global LATELY
        super().setUp()
        LATELY = int(time.time()) - 60

    def repair(self):
        self.push.reset_mock()
        self.asked.clear()
        with self.captureOnCommitCallbacks(execute=True):
            return huddle_repair.repair()

    def old(self, huddle, minutes=5):
        Huddle.objects.filter(pk=huddle.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes)
        )

    def ended(self, huddle):
        return Huddle.objects.get(pk=huddle.pk).ended_at is not None


class LostEndTests(RepairBase):
    def test_a_huddle_whose_room_is_gone_ends_and_the_marker_goes(self):
        row = self.enter(self.user)
        self.old(row.huddle)
        self.repair()
        self.assertTrue(self.ended(row.huddle))
        self.assertEqual(self.push.call_args.args[0], "huddle.ended")
        row.refresh_from_db()
        self.assertFalse(row.present)

    def test_one_made_a_moment_ago_may_have_no_room_yet(self):
        self.join(self.user)
        self.repair()
        self.assertFalse(self.ended(Huddle.objects.get()))

    def test_a_room_made_while_it_was_looking_is_not_ended(self):
        row = self.enter(self.user)
        self.old(row.huddle)

        def someone_joins():
            Huddle.objects.filter(pk=row.huddle_id).update(room_sid="RM_second")
            return []

        self.list_rooms.side_effect = someone_joins
        self.repair()
        self.assertFalse(self.ended(row.huddle))

    def test_a_running_one_is_left_alone(self):
        one, two = self.enter(self.user), self.enter(self.user2)
        self.old(one.huddle)
        self.runs(one.huddle, (one, f"PA_{one.pk}", NOW), (two, f"PA_{two.pk}", NOW))
        self.repair()
        self.assertFalse(self.ended(one.huddle))
        self.push.assert_not_called()
        self.assertEqual(self.asked, [])


class LostPresenceTests(RepairBase):
    def test_someone_whose_leaving_was_not_told_is_marked_out(self):
        one, two = self.enter(self.user, at=LATELY), self.enter(self.user2)
        self.runs(one.huddle, (one, f"PA_{one.pk}", LATELY))
        self.repair()
        two.refresh_from_db()
        self.assertFalse(two.present)
        self.assertEqual(self.push.call_args.args[0], "huddle.updated")

    def test_someone_whose_coming_was_not_told_is_marked_in(self):
        one = self.enter(self.user, at=LATELY)
        self.join(self.user2)
        two = HuddleParticipant.objects.get(user=self.user2)
        self.runs(one.huddle, (one, f"PA_{one.pk}", LATELY), (two, "PA_two", LATELY + 9))
        self.repair()
        two.refresh_from_db()
        self.assertEqual((two.present, two.joined_at), (True, moment(LATELY + 9)))

    def test_someone_still_connecting_is_not_in_yet(self):
        one = self.enter(self.user, at=LATELY)
        self.join(self.user2)
        two = HuddleParticipant.objects.get(user=self.user2)
        self.runs(one.huddle, (one, f"PA_{one.pk}", LATELY), (two, "PA_two", LATELY + 9))
        self.inside[one.huddle.room_name][1]["state"] = "JOINING"
        self.repair()
        two.refresh_from_db()
        self.assertFalse(two.present)
        self.assertEqual(self.asked, [])

    def test_someone_who_came_while_it_was_looking_stays_in(self):
        one, two = self.enter(self.user, at=LATELY), self.enter(self.user2, sid="PA_1")
        self.runs(one.huddle, (one, f"PA_{one.pk}", LATELY))

        def two_reconnects(room):
            self.post_hook(
                webhook("participant_joined", two.huddle, two, sid="PA_2", joined=NOW + 50)
            )
            return self.inside[room]

        self.list_participants.side_effect = two_reconnects
        self.repair()
        two.refresh_from_db()
        self.assertTrue(two.present)


class LeftoverAccessTests(RepairBase):
    def test_someone_without_access_or_without_a_row_is_put_out(self):
        one, two = self.enter(self.user, at=LATELY), self.enter(self.user2)
        self.runs(
            one.huddle,
            (one, f"PA_{one.pk}", LATELY),
            (two, f"PA_{two.pk}", LATELY),
            ("an-id-from-before", "PA_x", LATELY),
        )
        ChannelMember.objects.filter(channel=self.chat, user=self.user2).update(is_deleted=True)
        self.repair()
        room = one.huddle.room_name
        self.assertCountEqual(
            self.asked, [("remove", room, str(two.pk)), ("remove", room, "an-id-from-before")]
        )
        self.assertEqual(list(HuddleParticipant.objects.filter(present=True)), [one])

    def test_a_removal_livekit_did_not_answer_is_done_at_the_next_check(self):
        from origin.services.session_tokens import end_other_sessions

        one, two = self.enter(self.user, at=LATELY), self.enter(self.user2)
        self.runs(one.huddle, (one, f"PA_{one.pk}", LATELY), (two, f"PA_{two.pk}", LATELY))
        working = self.remove_participant.side_effect
        self.remove_participant.side_effect = livekit.LiveKitUnavailable
        with (
            self.assertLogs("origin.services.huddles", level="WARNING"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            end_other_sessions(self.user2)
        self.remove_participant.side_effect = working
        self.repair()
        self.assertEqual(self.asked, [("remove", one.huddle.room_name, str(two.pk))])

    def test_a_room_whose_huddle_ended_or_is_gone_is_closed(self):
        ended = self.enter(self.user, at=LATELY).huddle
        self.finish(ended)
        gone = self.enter(self.user, self.make_chat(self.user, self.user2)).huddle
        self.runs(ended)
        self.runs(gone)
        Huddle.objects.filter(pk=gone.pk).delete()
        self.repair()
        self.assertCountEqual(self.asked, [("delete", ended.room_name), ("delete", gone.room_name)])

    def test_a_huddle_in_a_chat_that_is_gone_ends(self):
        row = self.enter(self.user, at=LATELY)
        self.runs(row.huddle, (row, f"PA_{row.pk}", LATELY))
        Channel.objects.filter(pk=self.chat.pk).update(is_deleted=True)
        self.repair()
        self.assertTrue(self.ended(row.huddle))
        self.assertEqual(self.asked, [("delete", row.huddle.room_name)])

    def test_rooms_that_are_not_huddles_are_left_alone(self):
        self.rooms += [{"name": n, "sid": "RM_x"} for n in ("meeting", "huddle-", "huddle-1", None)]
        self.repair()
        self.assertEqual(self.asked, [])


class AloneTests(RepairBase):
    def alone(self, since_minutes):
        """Two came; one left `since_minutes` ago."""
        start = int(time.time()) - 3600
        one, two = self.enter(self.user, at=start), self.enter(self.user2, at=start)
        self.leave(two, joined=start, at=int(time.time()) - since_minutes * 60)
        self.runs(one.huddle, (one, f"PA_{one.pk}", start))
        return one, two

    def test_ten_minutes_alone_ends_the_huddle(self):
        one, _two = self.alone(10)
        self.repair()
        self.assertTrue(self.ended(one.huddle))
        self.assertEqual(self.asked, [("delete", one.huddle.room_name)])
        self.assertEqual(self.push.call_args.args[0], "huddle.ended")

    def test_nine_do_not(self):
        one, _two = self.alone(9)
        self.repair()
        self.assertFalse(self.ended(one.huddle))
        self.assertEqual(self.asked, [])

    def test_waiting_alone_for_the_first_other_counts_too(self):
        row = self.enter(self.user, at=int(time.time()) - 601)
        self.runs(row.huddle, (row, f"PA_{row.pk}", int(time.time()) - 601))
        self.repair()
        self.assertTrue(self.ended(row.huddle))

    def test_company_starts_the_count_again(self):
        one, two = self.alone(30)
        back = int(time.time()) - 60
        self.post_hook(
            webhook("participant_joined", two.huddle, two, sid="PA_b", joined=back, at=back)
        )
        self.leave(two, sid="PA_b", joined=back, at=back + 30)
        self.repair()
        self.assertFalse(self.ended(one.huddle))

    def test_moving_to_another_device_does_not(self):
        one, _two = self.alone(11)
        now = int(time.time())
        self.post_hook(webhook("participant_joined", one.huddle, one, sid="PA_n", joined=now))
        self.inside[one.huddle.room_name][0].update(sid="PA_n", joined_at_ms=str(now * 1000))
        self.repair()
        self.assertTrue(self.ended(one.huddle))

    def test_someone_genos_was_not_told_about_is_company(self):
        one, two = self.alone(30)
        now = int(time.time())
        self.runs(one.huddle, (one, f"PA_{one.pk}", now - 3600), (two, "PA_back", now - 1200))
        self.repair()
        self.assertFalse(self.ended(one.huddle))


class PassTests(RepairBase):
    def test_livekit_down_changes_nothing_and_says_so(self):
        row = self.enter(self.user)
        self.old(row.huddle)
        self.list_rooms.side_effect = livekit.LiveKitUnavailable
        with self.assertLogs("origin.services.huddle_repair", level="WARNING"):
            self.repair()
        self.assertFalse(self.ended(row.huddle))

    def three_calls(self) -> list:
        rows = []
        for name in ("a", "b", "c"):
            person = self.make_user(name)
            row = self.enter(person, self.make_chat(self.user, person), at=LATELY)
            self.runs(row.huddle, (row, f"PA_{row.pk}", LATELY))
            rows.append(row)
        return rows

    def test_a_room_that_fails_does_not_keep_the_others_waiting(self):
        gone, *others = self.three_calls()
        Huddle.objects.filter(pk=gone.huddle_id).delete()
        working = self.delete_room.side_effect
        self.delete_room.side_effect = livekit.LiveKitUnavailable
        ChannelMember.objects.filter(user__in=[row.user_id for row in others]).update(
            is_deleted=True
        )
        with self.assertLogs("origin.services.huddle_repair", level="WARNING") as logs:
            self.assertEqual(self.repair().failed, 1)
        self.assertIn("1 rooms", logs.output[0])
        self.assertCountEqual(
            self.asked, [("remove", row.huddle.room_name, str(row.pk)) for row in others]
        )
        self.delete_room.side_effect = working
        self.repair()
        self.assertIn(("delete", gone.huddle.room_name), self.asked)

    def test_it_stops_at_its_time_limit_rooms_to_close_included(self):
        gone = self.three_calls()[0]
        Huddle.objects.filter(pk=gone.huddle_id).delete()
        with (
            mock.patch.object(huddle_repair, "BUDGET_SECONDS", 0),
            self.assertLogs("origin.services.huddle_repair", level="WARNING") as logs,
        ):
            self.repair()
        self.assertIn("3 left for the next pass", logs.output[0])
        self.list_participants.assert_not_called()
        self.assertEqual(self.asked, [])

    def test_what_a_quiet_pass_costs_does_not_grow(self):
        def cost():
            with CaptureQueriesContext(connection) as ctx:
                self.repair()
            return len(ctx)

        def one_more(name):
            people = self.make_user(name), self.make_user(f"{name}-2")
            chat = self.make_chat(*people)
            rows = [self.enter(p, chat) for p in people]
            self.runs(rows[0].huddle, *((r, f"PA_{r.pk}", NOW) for r in rows))

        one_more("p0")
        small = cost()
        for i in range(1, 6):
            one_more(f"p{i}")
        self.assertEqual(cost(), small)
        self.push.assert_not_called()

    def test_switched_off_it_calls_nothing(self):
        row = self.enter(self.user)
        self.old(row.huddle, minutes=20)
        with (
            override_settings(HUDDLES_ENABLED=False),
            self.assertLogs("origin.services.huddle_repair", level="WARNING") as logs,
        ):
            self.repair()
        self.assertIn("HUDDLES_ENABLED", logs.output[0])
        self.list_rooms.assert_not_called()
        self.assertEqual(self.asked, [])

    @override_settings(HUDDLES_ENABLED=False)
    def test_switched_off_with_no_huddles_it_is_silent(self):
        with self.assertNoLogs("origin.services.huddle_repair", level="WARNING"):
            self.repair()


class TickTests(RepairBase):
    def tick(self):
        out = io.StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("message_reminder_tick", stdout=out)
        return out.getvalue()

    def test_the_reminder_tick_runs_it(self):
        row = self.enter(self.user)
        self.old(row.huddle)
        self.assertIn("huddles: 1 ended", self.tick())
        self.assertTrue(self.ended(row.huddle))

    def test_its_failure_is_logged_after_the_reminders_ran(self):
        with (
            mock.patch.object(huddle_repair, "repair", side_effect=RuntimeError("boom")),
            self.assertLogs("origin.reminders", level="ERROR") as logs,
        ):
            self.assertIn("trial_notice: 0 sent", self.tick())
        self.assertIn("huddles: pass failed", logs.output[0])

    @override_settings(HUDDLES_ENABLED=False)
    def test_switched_off_it_adds_nothing_to_the_output(self):
        self.assertNotIn("huddles", self.tick())


class RailwayTests(SimpleTestCase):
    def test_the_service_that_runs_it_has_the_settings_of_the_web_service(self):
        values = env_values(RAILWAY_TS.read_text(), "reminder-tick")
        for name in (
            "HUDDLES_ENABLED",
            "HUDDLES_END_CALLS_AT_PERCENT",
            "HUDDLES_MAX_CALL_HOURS",
            "HUDDLES_TOTAL_MONTHLY_MINUTES",
            "HUDDLES_WARN_AT_PERCENT",
            "TIER_QUOTAS_JSON",
            "LIVEKIT_URL",
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
        ):
            self.assertEqual(values.get(name), f'"${{{{backend-django.{name}}}}}"')
        # The marks of `huddle_connections` are shared with the web service (MIP-4079).
        self.assertEqual(values.get("REDIS_URL"), '"${{Redis.REDIS_URL}}"')


@override_settings(**ON)
class LiveKitCallTests(FreshLiveKitMixin, SimpleTestCase):
    """The shapes a real livekit-server 1.14 answers."""

    def answer(self, status, body):
        response = requests.Response()
        response.status_code, response._content = status, body.encode()
        return mock.patch.object(livekit.requests, "post", return_value=response)

    def claims(self, post):
        import jwt

        token = post.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        return jwt.decode(token, SECRET, algorithms=["HS256"], issuer=KEY)["video"]

    def test_remove_participant(self):
        with self.answer(200, "{}") as post:
            livekit.remove_participant("huddle-1", "who")
        self.assertTrue(
            post.call_args.args[0].endswith("/twirp/livekit.RoomService/RemoveParticipant")
        )
        sent = post.call_args.kwargs["json"]
        self.assertAlmostEqual(sent.pop("revoke_token_ts"), time.time(), delta=5)
        self.assertEqual(sent, {"room": "huddle-1", "identity": "who"})
        self.assertEqual(self.claims(post), {"roomAdmin": True, "room": "huddle-1"})
        self.assertLessEqual(sum(post.call_args.kwargs["timeout"]), 5)

    def test_delete_room(self):
        with self.answer(200, "{}") as post:
            livekit.delete_room("huddle-1")
        self.assertEqual(post.call_args.kwargs["json"], {"room": "huddle-1"})
        self.assertEqual(self.claims(post), {"roomCreate": True})

    def test_gone_already_is_done(self):
        missing = '{"code":"not_found","msg":"participant does not exist"}'
        with self.answer(404, missing):
            livekit.remove_participant("huddle-1", "who")
            livekit.delete_room("huddle-1")
            self.assertEqual(livekit.list_participants("huddle-1"), [])

    def test_the_lists(self):
        with self.answer(200, '{"rooms":[{"name":"a","sid":"RM_1"},5]}') as post:
            self.assertEqual(livekit.list_rooms(), [{"name": "a", "sid": "RM_1"}])
        self.assertEqual(self.claims(post), {"roomList": True})
        with self.answer(200, '{"participants":[{"identity":"p"}]}') as post:
            self.assertEqual(livekit.list_participants("a"), [{"identity": "p"}])
        self.assertEqual(self.claims(post), {"roomAdmin": True, "room": "a"})

    def test_anything_else_is_no_answer_and_never_an_empty_list(self):
        for status, body in (
            (404, "<html>not found</html>"),
            (401, '{"code":"unauthenticated"}'),
            (500, ""),
            (200, "not json"),
            (200, "[]"),
            (200, "{}"),
            (200, '{"rooms":null}'),
        ):
            with (
                self.subTest(status=status, body=body),
                self.answer(status, body),
                self.assertLogs("origin.services.livekit", level="WARNING"),
                self.assertRaises(livekit.LiveKitUnavailable),
            ):
                livekit.list_rooms()

    def test_no_answer(self):
        for call in (
            lambda: livekit.remove_participant("huddle-1", "who"),
            lambda: livekit.delete_room("huddle-1"),
            livekit.list_rooms,
            lambda: livekit.list_participants("huddle-1"),
        ):
            with (
                mock.patch.object(livekit.requests, "post", side_effect=requests.ReadTimeout),
                self.assertLogs("origin.services.livekit", level="WARNING") as logs,
                self.assertRaises(livekit.LiveKitUnavailable),
            ):
                call()
            self.assertNotIn("who", logs.output[0])
