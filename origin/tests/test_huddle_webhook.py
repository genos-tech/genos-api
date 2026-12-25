"""What a LiveKit webhook may change, and the list of live huddles (MIP-3530)."""

from __future__ import annotations

import json
import time
import uuid
from datetime import timedelta
from unittest import mock

import jwt
import requests
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.chat.unified_models import Channel, ChannelMember
from origin.services import huddles, livekit, realtime_push, throttles
from origin.services.throttles import parse_rate
from origin.tests.huddle_support import (
    LIVE_URL,
    NOW,
    SECRET,
    WEBHOOK_URL,
    HuddleMixin,
    moment,
    signed,
    webhook,
)
from origin.tests.test_base import BaseAPITestCase
from origin.views.chat.huddle_views import HuddleWebhookThrottle
from origin.views.public import anonymous_throttle


class HookBase(HuddleMixin, BaseAPITestCase):
    def state(self):
        return (
            list(Huddle.objects.order_by("pk").values()),
            list(HuddleParticipant.objects.order_by("pk").values()),
        )

    def assert_changes_nothing(self, call):
        before, pushes = self.state(), self.push.call_count
        answer = call()
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.push.call_count, pushes)

    def events(self):
        return [c.args[0] for c in self.push.call_args_list]


class SignatureTests(HookBase):
    def setUp(self):
        super().setUp()
        self.join(self.user)
        self.row = HuddleParticipant.objects.get()
        self.body = webhook("participant_joined", self.row.huddle, self.row)

    def assert_refused(self, answer):
        self.assertEqual(answer.status_code, 401)
        self.row.refresh_from_db()
        self.assertFalse(self.row.present)

    def test_a_signed_event_counts(self):
        self.assertEqual(self.post_hook(self.body).status_code, 200)
        self.row.refresh_from_db()
        self.assertTrue(self.row.present)

    def test_signed_with_another_secret_or_key(self):
        self.assert_refused(self.post_hook(self.body, secret="x" * 40))
        self.assert_refused(self.post_hook(self.body, key="another-key"))

    def test_out_of_date_or_without_a_date(self):
        now = int(time.time())
        self.assert_refused(self.post_hook(self.body, exp=now - 600, nbf=now - 900))
        self.assert_refused(self.post_hook(self.body, drop=["exp"]))

    def test_another_body_than_the_signed_one(self):
        raw = json.dumps(self.body).encode()
        for other in (raw + b" ", raw.replace(b"participant_joined", b"participant_left")):
            self.assert_refused(
                APIClient().post(
                    WEBHOOK_URL,
                    data=other,
                    content_type="application/webhook+json",
                    HTTP_AUTHORIZATION=signed(raw),
                )
            )

    def test_no_signature_or_not_a_signature(self):
        raw = json.dumps(self.body).encode()
        for extra in ({}, {"HTTP_AUTHORIZATION": ""}, {"HTTP_AUTHORIZATION": "Bearer x"}):
            self.assert_refused(
                APIClient().post(
                    WEBHOOK_URL, data=raw, content_type="application/webhook+json", **extra
                )
            )

    def test_a_participants_own_token_is_not_a_signature(self):
        token = self.join(self.user2).json()["token"]
        answer = APIClient().post(
            WEBHOOK_URL,
            data=json.dumps(self.body).encode(),
            content_type="application/webhook+json",
            HTTP_AUTHORIZATION=token,
        )
        self.assert_refused(answer)

    def test_an_unsigned_token(self):
        raw = json.dumps(self.body).encode()
        claims = jwt.decode(signed(raw), SECRET, algorithms=["HS256"])
        answer = APIClient().post(
            WEBHOOK_URL,
            data=raw,
            content_type="application/webhook+json",
            HTTP_AUTHORIZATION=jwt.encode(claims, None, algorithm="none"),
        )
        self.assert_refused(answer)

    @override_settings(LIVEKIT_API_SECRET="", LIVEKIT_API_KEY="")
    def test_with_no_secret_nothing_is_accepted(self):
        raw = json.dumps(self.body).encode()
        self.assert_refused(
            APIClient().post(
                WEBHOOK_URL,
                data=raw,
                content_type="application/webhook+json",
                HTTP_AUTHORIZATION=signed(raw),
            )
        )

    def test_a_large_body_is_refused_before_it_is_checked(self):
        self.assertEqual(self.post_hook(b"x" * (256 * 1024 + 1)).status_code, 413)

    def test_signed_but_not_json_is_a_400(self):
        for raw in (b"not json", b"[1]", b"null", b"\xff"):
            self.assertEqual(self.post_hook(raw).status_code, 400)

    def test_the_log_says_nothing_of_the_body(self):
        with self.assertLogs("origin.views.chat.huddle_views", level="WARNING") as logs:
            self.post_hook(self.body, secret="x" * 40)
        self.assertNotIn("not-for-the-logs", "\n".join(logs.output))
        self.assertNotIn(str(self.row.pk), "\n".join(logs.output))


class RefusedOftenTests(HookBase):
    """Requests without a valid signature are slowed down, per address. Signed ones never are."""

    limit = parse_rate(HuddleWebhookThrottle.rate)[0]

    def setUp(self):
        super().setUp()
        self.join(self.user)
        self.row = HuddleParticipant.objects.get()
        # Both within one minute of the clock, or the count starts again halfway.
        clock = mock.patch.object(anonymous_throttle, "time", mock.Mock(time=lambda: 1_000_000_020))
        clock.start()
        self.addCleanup(clock.stop)

    def unsigned(self, address="203.0.113.7", **extra):
        return APIClient().post(
            WEBHOOK_URL,
            data=b"{}",
            content_type="application/webhook+json",
            REMOTE_ADDR=address,
            **extra,
        )

    def test_after_the_limit_an_address_is_told_to_wait(self):
        for _ in range(self.limit):
            self.assertEqual(self.unsigned().status_code, 401)
        with (
            self.assertNoLogs("origin.views.chat.huddle_views", level="WARNING"),
            mock.patch.object(livekit, "verify_webhook", wraps=livekit.verify_webhook) as check,
        ):
            answer = self.unsigned(HTTP_AUTHORIZATION="Bearer x")
        self.assertEqual(answer.status_code, 429)
        self.assertGreater(int(answer["Retry-After"]), 0)
        self.assertEqual(check.call_count, 1)
        self.assertEqual(self.unsigned("203.0.113.8").status_code, 401)

    def test_a_large_body_counts_too(self):
        big = b"x" * (256 * 1024 + 1)
        for expected in [413] * self.limit + [429]:
            answer = APIClient().post(
                WEBHOOK_URL, data=big, content_type="application/webhook+json"
            )
            self.assertEqual(answer.status_code, expected)

    def test_signed_events_in_a_burst_are_all_taken(self):
        """Many calls that end at once, all told by one address."""
        with mock.patch.object(huddles, "apply_event", return_value=True) as apply:
            for _ in range(self.limit * 3):
                answer = self.post_hook(webhook("room_finished", self.row.huddle))
                self.assertEqual(answer.status_code, 200)
        self.assertEqual(apply.call_count, self.limit * 3)
        self.assertEqual(self.unsigned("127.0.0.1").status_code, 401)  # none of them was counted

    def test_a_signed_event_counts_from_an_address_that_has_to_wait(self):
        for _ in range(self.limit + 5):
            last = self.unsigned("127.0.0.1")
        self.assertEqual(last.status_code, 429)
        answer = self.post_hook(webhook("participant_joined", self.row.huddle, self.row))
        self.assertEqual(answer.status_code, 200)
        self.row.refresh_from_db()
        self.assertTrue(self.row.present)

    def test_without_the_cache_the_signature_still_decides(self):
        with mock.patch.object(throttles, "throttle_cache", side_effect=throttles.CacheDown):
            self.assertEqual(self.unsigned().status_code, 401)
            answer = self.post_hook(webhook("participant_joined", self.row.huddle, self.row))
        self.assertEqual(answer.status_code, 200)

    @override_settings(HUDDLES_ENABLED=False)
    def test_with_huddles_off_it_stays_a_404(self):
        for _ in range(self.limit + 5):
            self.assertEqual(self.unsigned().status_code, 404)


class PresenceTests(HookBase):
    def test_the_first_person_in_starts_the_huddle(self):
        row = self.enter(self.user)

        huddle = row.huddle
        huddle.refresh_from_db()
        self.assertEqual(huddle.started_at, moment(NOW))
        self.assertEqual((row.joined_at, row.left_at), (moment(NOW), None))
        event, told, people = self.push.call_args.args
        self.assertEqual((event, told.pk), ("huddle.started", huddle.pk))
        self.assertEqual(people, [{"id": str(row.pk), "userId": str(self.user.id)}])

    def test_the_second_and_each_leaving_is_an_update_and_the_end_an_end(self):
        one, two = self.enter(self.user), self.enter(self.user2, at=NOW + 5)
        self.leave(one, at=NOW + 60)
        self.leave(two, joined=NOW + 5, at=NOW + 65)
        self.finish(one.huddle, at=NOW + 95)

        self.assertEqual(
            self.events(),
            ["huddle.started"] + ["huddle.updated"] * 3 + ["huddle.ended"],
        )
        self.assertEqual([len(c.args[2]) for c in self.push.call_args_list], [1, 2, 1, 0, 0])
        huddle = Huddle.objects.get()
        self.assertEqual(huddle.ended_at, moment(NOW + 95))
        self.assertEqual(huddle.participant_seconds, 120)
        one.refresh_from_db()
        self.assertEqual((one.present, one.left_at), (False, moment(NOW + 60)))

    def test_every_event_sent_again_changes_nothing(self):
        self.join(self.user)
        row = HuddleParticipant.objects.get()
        joined = webhook("participant_joined", row.huddle, row)
        left = webhook("participant_left", row.huddle, row, at=NOW + 60)
        finished = webhook("room_finished", row.huddle, at=NOW + 90)
        sent = []
        for body in (joined, left, finished):
            self.post_hook(body)
            sent.append(body)
            for earlier in sent:
                with self.subTest(after=body["event"], again=earlier["event"]):
                    self.assert_changes_nothing(lambda b=earlier: self.post_hook(b))

    def test_an_old_connections_events_after_a_new_one_change_nothing(self):
        row = self.enter(self.user, sid="PA_1")
        self.leave(row, sid="PA_1", at=NOW + 10)
        self.post_hook(
            webhook("participant_joined", row.huddle, row, sid="PA_2", joined=NOW + 20, at=NOW + 20)
        )
        self.assert_changes_nothing(
            lambda: self.post_hook(webhook("participant_joined", row.huddle, row, sid="PA_1"))
        )
        self.assert_changes_nothing(lambda: self.leave(row, sid="PA_1", at=NOW + 10))

    def test_moving_to_another_device_keeps_the_person_in(self):
        for first in ("joined", "left"):
            with self.subTest(first=first):
                chat = self.make_chat(self.user, self.user2)
                row = self.enter(self.user, chat, sid="PA_1")
                pushes = self.push.call_count
                in_new = webhook(
                    "participant_joined", row.huddle, row, sid="PA_2", joined=NOW + 30, at=NOW + 30
                )
                out_old = webhook("participant_left", row.huddle, row, sid="PA_1", at=NOW + 30)
                for body in (in_new, out_old) if first == "joined" else (out_old, in_new):
                    self.post_hook(body)
                row.refresh_from_db()
                self.assertTrue(row.present)
                self.assertEqual(row.joined_at, moment(NOW))
                self.assertEqual(Huddle.objects.get(pk=row.huddle_id).participant_seconds, 30)
                # The same people are in the call, so nobody is told when the new one came first.
                self.assertEqual(self.push.call_count - pushes, 0 if first == "joined" else 2)

    def test_leaving_that_is_reported_before_joining(self):
        self.join(self.user)
        row = HuddleParticipant.objects.get()
        self.leave(row, sid="PA_1", at=NOW + 40)
        self.assert_changes_nothing(
            lambda: self.post_hook(webhook("participant_joined", row.huddle, row, sid="PA_1"))
        )
        row.refresh_from_db()
        self.assertEqual((row.present, row.left_at), (False, moment(NOW + 40)))
        self.assertEqual(Huddle.objects.get().participant_seconds, 40)
        self.push.assert_not_called()

    def test_the_end_closes_whoever_was_still_marked_as_in(self):
        row = self.enter(self.user)
        self.finish(row.huddle, at=NOW + 100)
        row.refresh_from_db()
        self.assertEqual((row.present, row.left_at), (False, moment(NOW + 100)))
        self.assertEqual(Huddle.objects.get().participant_seconds, 100)
        self.assert_changes_nothing(lambda: self.leave(row, at=NOW + 99))

    def test_a_person_who_got_a_token_but_never_came_is_forgotten_at_the_end(self):
        row = self.enter(self.user)
        self.join(self.user2)
        self.finish(row.huddle)
        self.assertEqual(list(HuddleParticipant.objects.values_list("pk", flat=True)), [row.pk])

    def test_a_huddle_nobody_entered_ends_without_telling_anyone(self):
        self.join(self.user)
        self.finish(Huddle.objects.get())
        self.assertIsNotNone(Huddle.objects.get().ended_at)
        self.push.assert_not_called()

    def test_the_end_of_an_earlier_room_does_not_end_the_huddle(self):
        """The room closed, someone joined and so opened it again, and only then the news came."""
        row = self.enter(self.user)
        self.leave(row)
        self.room_sid = "RM_second"
        self.join(self.user2)
        self.assert_changes_nothing(lambda: self.finish(row.huddle, room_sid="RM_first"))
        self.finish(row.huddle, room_sid="RM_second")
        self.assertIsNotNone(Huddle.objects.get().ended_at)

    def test_events_for_rooms_and_people_genos_does_not_know(self):
        row = self.enter(self.user)
        stranger = webhook("participant_joined", row.huddle, HuddleParticipant(), sid="PA_9")
        no_id = webhook("participant_joined", row.huddle, row, sid="PA_9", joined=NOW + 9)
        no_id["participant"]["identity"] = "Alice"
        bodies = [stranger, no_id, {}, {"event": "room_finished"}, {"event": ["x"], "room": 5}]
        for name in ("someone-elses-room", "huddle-", "huddle-1", f"huddle-{uuid.uuid4()}", None):
            bodies.append({"event": "room_finished", "room": {"name": name, "sid": "RM_first"}})
        for event in ("room_started", "track_published", "egress_ended"):
            bodies.append(webhook(event, row.huddle, row))
        for body in bodies:
            with self.subTest(body=str(body)[:80]):
                self.assert_changes_nothing(lambda b=body: self.post_hook(b))

    def test_odd_values_in_a_signed_event_are_not_a_crash(self):
        self.join(self.user)
        row = HuddleParticipant.objects.get()
        for value in (None, "x", -5, [], "9" * 40, True, 1.5):
            body = webhook("participant_joined", row.huddle, row, sid=f"PA_{value}")
            body["participant"].update(joinedAt=value, joinedAtMs=value)
            body["createdAt"] = value
            with self.subTest(value=value):
                self.assertEqual(self.post_hook(body).status_code, 200)

    @override_settings(SOCKETS_INTERNAL_URL="http://sockets.test", SOCKETS_INTERNAL_SECRET="s" * 40)
    def test_sockets_being_down_does_not_lose_the_event(self):
        self.push.side_effect = realtime_push.push_huddle
        with (
            mock.patch.object(
                realtime_push.session, "post", side_effect=requests.ConnectionError
            ) as post,
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = self.enter(self.user)
        post.assert_called_once()
        self.assertTrue(row.present)

    def test_a_failure_rolls_back_so_livekit_can_send_it_again(self):
        self.join(self.user)
        row = HuddleParticipant.objects.get()
        body = webhook("participant_joined", row.huddle, row)
        with mock.patch.object(HuddleParticipant, "save", side_effect=RuntimeError("boom")):
            with self.assertLogs("origin.views.chat.huddle_views", level="ERROR"):
                self.assertEqual(self.post_hook(body).status_code, 500)
        self.assertIsNone(Huddle.objects.get().started_at)
        self.post_hook(body)
        self.assertIsNotNone(Huddle.objects.get().started_at)

    def test_a_row_deleted_meanwhile_does_not_come_back(self):
        """The person's account is deleted between reading their row and writing it."""
        self.join(self.user)
        row = HuddleParticipant.objects.get()
        real = huddles._seconds

        def delete_first(*args):
            HuddleParticipant.objects.all().delete()
            return real(*args)

        with (
            mock.patch.object(huddles, "_seconds", side_effect=delete_first),
            self.assertLogs("origin.views.chat.huddle_views", level="ERROR"),
        ):
            self.assertEqual(self.leave(row).status_code, 500)
        self.assertEqual(HuddleParticipant.objects.filter(present=True).count(), 0)

    def test_nobody_leaves_before_they_came(self):
        self.join(self.user)
        row = HuddleParticipant.objects.get()
        self.leave(row, joined=NOW, at=NOW - 5)
        row.refresh_from_db()
        self.assertEqual((row.joined_at, row.left_at), (moment(NOW), moment(NOW)))


class LiveListTests(HookBase):
    def live(self, person):
        answer = self.as_user(person).get(LIVE_URL)
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()["huddles"]

    def test_it_lists_the_live_huddles_of_my_chats_only(self):
        row = self.enter(self.user)
        outsider = self.make_user("outsider")
        other_chat = self.make_chat(outsider, self.user2)
        self.enter(outsider, other_chat)

        self.assertEqual(
            self.live(self.user),
            [
                {
                    "huddleId": str(row.huddle_id),
                    "channelId": str(self.chat.id),
                    "channelKind": 2,
                    "teamId": str(self.team.team_id),
                    "startedAt": moment(NOW).isoformat().replace("+00:00", "Z"),
                    "ageSeconds": mock.ANY,
                    "maxParticipants": 25,
                    "participants": [{"id": str(row.pk), "userId": str(self.user.id)}],
                }
            ],
        )
        self.assertEqual(len(self.live(self.user2)), 2)
        self.assertEqual([h["channelId"] for h in self.live(outsider)], [str(other_chat.id)])

    def test_not_live(self):
        self.join(self.user)
        self.assertEqual(self.live(self.user), [])  # nobody is in yet
        row = self.enter(self.user)
        self.assertEqual(len(self.live(self.user)), 1)
        self.leave(row)
        self.assertEqual(self.live(self.user), [])  # the last one left
        self.finish(row.huddle)
        self.assertEqual(self.live(self.user), [])

    def test_a_removed_member_a_deleted_chat_and_an_archived_one(self):
        self.enter(self.user)
        ChannelMember.objects.filter(channel=self.chat, user=self.user2).update(is_deleted=True)
        self.assertEqual(self.live(self.user2), [])
        Channel.objects.filter(pk=self.chat.pk).update(archived_at=timezone.now())
        self.assertEqual(self.live(self.user), [])
        Channel.objects.filter(pk=self.chat.pk).update(archived_at=None, is_deleted=True)
        self.assertEqual(self.live(self.user), [])

    def test_signed_out(self):
        self.assertEqual(APIClient().get(LIVE_URL).status_code, 401)

    def test_the_number_of_queries_does_not_grow_with_chats_huddles_or_people(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def cost():
            with CaptureQueriesContext(connection) as ctx:
                count = len(self.live(self.user))
            return len(ctx), count

        self.enter(self.user)
        small, one = cost()
        for i in range(12):
            chat = self.make_chat(self.user, self.user2)
            if i % 2:
                self.enter(self.user, chat, at=NOW + i)
                self.enter(self.user2, chat, at=NOW + i)
        big, many = cost()
        self.assertEqual((one, many), (1, 7))
        self.assertEqual(small, big)


class AgeTests(HookBase):
    def test_a_connection_longer_than_a_day_is_counted_in_full(self):
        row = self.enter(self.user)
        self.leave(row, at=NOW + 90_000)
        self.assertEqual(Huddle.objects.get().participant_seconds, 90_000)
        self.assertEqual(
            HuddleParticipant.objects.get().left_at - moment(NOW), timedelta(seconds=90_000)
        )
