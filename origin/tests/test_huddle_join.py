"""Who may join a huddle, and what the answer lets them do (MIP-3530)."""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import timedelta
from unittest import mock

import jwt
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, connections, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.chat.huddle_models import Huddle, HuddleParticipant, HuddleUsage
from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import huddles, livekit, throttles
from origin.services.huddles import MAX_PARTICIPANTS
from origin.services.session_tokens import end_other_sessions
from origin.services.share_roles import is_view_only_project
from origin.tests.huddle_support import (
    KEY,
    LIVE_URL,
    NOW,
    ON,
    SECRET,
    WEBHOOK_URL,
    HuddleMixin,
    join_url,
    webhook,
)
from origin.tests.security_clock import MidMinute
from origin.tests.test_base import BaseAPITestCase
from origin.tests.test_view_only_share import _ViewOnlyCase
from origin.tests.transaction_support import CheapFlushTransactionTestCase


class HuddleBase(HuddleMixin, BaseAPITestCase):
    pass


def claims_of(token) -> dict:
    return jwt.decode(token, SECRET, algorithms=["HS256"], issuer=KEY)


class JoinAnswerTests(HuddleBase):
    def test_a_member_starts_a_huddle_and_gets_a_token_for_that_room_only(self):
        answer = self.join(self.user)

        self.assertEqual(answer.status_code, 200, answer.content)
        huddle = Huddle.objects.get()
        body = answer.json()
        self.assertEqual(
            body["huddle"],
            {
                "huddleId": str(huddle.pk),
                "channelId": str(self.chat.id),
                "channelKind": ChannelKind.GM,
                "teamId": str(self.team.team_id),
                "startedAt": None,
                "maxParticipants": 25,
                "participants": [],
            },
        )
        self.assertEqual(body["url"], "wss://livekit.example.test")
        claims = claims_of(body["token"])
        self.assertEqual(claims["video"]["room"], f"huddle-{huddle.pk}")
        self.assertEqual(claims["sub"], body["participantId"])

    def test_the_token_lasts_ten_minutes_and_grants_the_least_a_call_needs(self):
        claims = claims_of(self.join(self.user).json()["token"])

        self.assertEqual(claims["exp"] - claims["iat"], 600)
        self.assertEqual(
            claims["video"],
            {
                "roomJoin": True,
                "room": f"huddle-{Huddle.objects.get().pk}",
                "canSubscribe": True,
                "canPublish": True,
                "canPublishSources": ["microphone", "camera", "screen_share"],
                "canPublishData": False,
                "canUpdateOwnMetadata": False,
            },
        )
        # A room LiveKit makes again from this token keeps the same limit.
        self.assertEqual(claims["roomConfig"]["maxParticipants"], 25)

    def test_nothing_that_says_who_or_where_is_sent_to_livekit(self):
        self.user.username = "Alice Chen"
        self.user.save(update_fields=["username"])

        with self.assertLogs("origin", level="DEBUG") as logs:
            token = self.join(self.user).json()["token"]
            logging.getLogger(__name__).info("so that there is a line")

        row = HuddleParticipant.objects.get()
        sent = json.dumps(claims_of(token)) + repr(self.create_room.call_args_list)
        for private in (
            "Alice",
            self.user.email,
            str(self.user.id),
            "secret plans",
            str(self.chat.id),
            str(self.team.team_id),
        ):
            self.assertNotIn(private, sent)
        self.assertNotEqual(row.pk, self.user.id)
        self.assertNotIn(token, "\n".join(logs.output))
        self.assertNotIn(self.user.email, "\n".join(logs.output))

    def test_a_second_member_joins_the_same_huddle_with_an_id_of_their_own(self):
        first, second = self.join(self.user).json(), self.join(self.user2).json()

        self.assertEqual(first["huddle"]["huddleId"], second["huddle"]["huddleId"])
        self.assertNotEqual(first["participantId"], second["participantId"])
        self.assertEqual(Huddle.objects.count(), 1)

    def test_a_second_tab_gets_the_same_id_so_the_call_moves_there(self):
        first, second = self.join(self.user).json(), self.join(self.user).json()

        self.assertEqual(first["participantId"], second["participantId"])
        self.assertEqual(HuddleParticipant.objects.count(), 1)

    def test_the_next_huddle_has_another_room_and_another_id_for_the_same_person(self):
        row = self.enter(self.user)
        self.finish(row.huddle)

        body = self.join(self.user).json()

        self.assertNotEqual(body["huddle"]["huddleId"], str(row.huddle_id))
        self.assertNotEqual(body["participantId"], str(row.pk))

    def test_the_answer_lists_who_is_in_the_call(self):
        row = self.enter(self.user)

        body = self.join(self.user2).json()

        self.assertEqual(
            body["huddle"]["participants"], [{"id": str(row.pk), "userId": str(self.user.id)}]
        )
        self.assertIsNotNone(body["huddle"]["startedAt"])

    def test_a_body_that_is_not_an_object_is_refused(self):
        answer = self.as_user(self.user).post(join_url(self.chat.id), [1], format="json")
        self.assertEqual(answer.status_code, 400)

    def test_nobody_is_told_before_someone_is_in(self):
        self.join(self.user)
        self.push.assert_not_called()


class WhoMayJoinTests(HuddleBase):
    def assert_like_no_chat(self, person, chat):
        """The answer is, byte for byte, the one for an id that is no chat."""
        none = self.as_user(person).post(join_url(uuid.uuid4()), {}, format="json")
        answer = self.join(person, chat)
        self.assertEqual(answer.status_code, 404)
        self.assertEqual((answer.status_code, answer.content), (none.status_code, none.content))
        self.assertEqual(self.open_huddles(chat).count(), 0)
        self.create_room.assert_not_called()

    def test_a_person_who_is_not_in_the_chat(self):
        outsider = self.make_user("outsider")
        TeamMembers.objects.create(team=self.team, attendee=outsider)
        self.assert_like_no_chat(outsider, self.chat)

    def test_a_person_of_another_team(self):
        stranger = self.make_user("stranger")
        self.make_team(stranger)
        self.assert_like_no_chat(stranger, self.chat)

    def test_a_removed_member(self):
        ChannelMember.objects.filter(channel=self.chat, user=self.user2).update(is_deleted=True)
        self.assert_like_no_chat(self.user2, self.chat)

    def test_a_deleted_chat(self):
        Channel.objects.filter(pk=self.chat.pk).update(is_deleted=True)
        self.assert_like_no_chat(self.user, self.chat)

    def test_a_non_member_learns_nothing_from_an_archived_or_a_live_chat(self):
        outsider = self.make_user("outsider")
        self.enter(self.user)
        self.create_room.reset_mock()
        none = self.as_user(outsider).post(join_url(uuid.uuid4()), {}, format="json")
        self.assertEqual(self.join(outsider).content, none.content)
        Channel.objects.filter(pk=self.chat.pk).update(archived_at=timezone.now())
        self.assertEqual(self.join(outsider).content, none.content)
        self.create_room.assert_not_called()

    def test_signed_out(self):
        answer = APIClient().post(join_url(self.chat.id), {}, format="json")
        self.assertEqual(answer.status_code, 401)

    def test_a_guest_from_another_team_starts_and_joins(self):
        guest = self.make_user("guest")
        self.make_team(guest)
        chat = self.make_chat(self.user, guest, is_external=True, is_private=True)

        self.assertEqual(self.join(guest, chat).status_code, 200)
        self.assertEqual(self.join(self.user, chat).status_code, 200)
        # The chat's own team is the one that is counted.
        self.assertEqual(Huddle.objects.get().team_id, self.team.team_id)

    def test_every_kind_of_chat(self):
        for kind in (ChannelKind.DM, ChannelKind.MDM):
            with self.subTest(kind=kind):
                chat = self.make_chat(self.user, self.user2, kind=kind)
                self.assertEqual(self.join(self.user2, chat).status_code, 200)

    def project_chat(self):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="P",
            code="HUD",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return project, Channel.objects.get(kind=ChannelKind.PM, project=project)

    def test_a_project_chat_is_for_the_people_on_the_project(self):
        project, chat = self.project_chat()
        ChannelMember.objects.get_or_create(channel=chat, user=self.user2)

        self.assertEqual(self.join(self.user2, chat).status_code, 404)
        self.assertEqual(self.join(self.user, chat).status_code, 200)

    def test_an_archived_chat_and_an_archived_project(self):
        Channel.objects.filter(pk=self.chat.pk).update(archived_at=timezone.now())
        project, project_chat = self.project_chat()
        ProjectMaster.objects.filter(pk=project.pk).update(archived_at=timezone.now())

        for chat in (self.chat, project_chat):
            answer = self.join(self.user, chat)
            self.assertEqual((answer.status_code, answer.json()["code"]), (409, "archived"))
        self.assertEqual(Huddle.objects.count(), 0)

    def test_the_chat_with_yourself(self):
        answer = self.join(self.user, self.make_self_chat(self.user))
        self.assertEqual((answer.status_code, answer.json()["code"]), (400, "self_chat"))
        self.assertEqual(Huddle.objects.count(), 0)


@override_settings(**ON)
class ViewOnlyGuestTests(_ViewOnlyCase):
    def test_a_guest_who_may_only_view_joins_too(self):
        """Everybody in the chat may: a call writes nothing in it."""
        self.assertTrue(is_view_only_project(self.pid, self.b_editor.id))
        chat = Channel.objects.get(project=self.project)
        with mock.patch.object(livekit, "create_room", return_value="RM_1"):
            answer = self.client.post(join_url(chat.id), {}, format="json")
        self.assertEqual(answer.status_code, 200, answer.content)


class LimitTests(MidMinute, HuddleBase):
    # The join throttle counts in fixed minute windows, read through `throttles.time` (MIP-3609).
    clock_modules = (throttles,)

    def fill(self, count):
        """`count` people in the chat's huddle, written directly."""
        self.join(self.user)
        huddle = Huddle.objects.get()
        users = get_user_model().objects.bulk_create(
            get_user_model()(username=f"u{i}", email=f"u{i}@example.com") for i in range(count)
        )
        HuddleParticipant.objects.bulk_create(
            HuddleParticipant(
                huddle=huddle, user=u, present=True, joined_at=timezone.now(), connection_sid=u.pk
            )
            for u in users
        )
        return huddle, users

    def test_the_room_is_made_for_twenty_five_people(self):
        self.assertEqual(MAX_PARTICIPANTS, 25)

    def test_the_twenty_sixth_person_is_told_that_it_is_full(self):
        self.fill(25)
        answer = self.join(self.user2)
        self.assertEqual((answer.status_code, answer.json()["code"]), (409, "huddle_full"))
        self.assertEqual(answer.json()["maxParticipants"], 25)

    def test_the_twenty_fifth_person_gets_in(self):
        self.fill(24)
        self.assertEqual(self.join(self.user2).status_code, 200)

    def test_a_person_who_is_in_a_full_huddle_may_move_it_to_another_device(self):
        huddle, users = self.fill(25)
        ChannelMember.objects.create(channel=self.chat, user=users[3], role="member")
        self.assertEqual(self.join(users[3]).status_code, 200)

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES=10)
    def test_the_months_minutes_are_counted_per_team(self):
        row = self.enter(self.user)
        self.leave(row, at=NOW + 9 * 60)
        self.assertEqual(self.join(self.user2).status_code, 200)

        HuddleUsage.objects.update_or_create(
            team=self.team,
            month=huddles.month_start().date(),
            defaults={"seconds": 10 * 60},
        )
        answer = self.join(self.user2)
        self.assertEqual((answer.status_code, answer.json()["code"]), (403, "huddle_minutes_used"))

        other = self.make_chat(self.user, self.user2, team=self.make_team(self.user))
        self.assertEqual(self.join(self.user2, other).status_code, 200)

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES=10)
    def test_a_call_that_is_running_counts_too(self):
        self.enter(self.user)
        HuddleParticipant.objects.update(connected_at=timezone.now() - timedelta(minutes=11))
        # Only this month's part of it, in the first minutes of a month.
        so_far = int((timezone.now() - huddles.month_start()).total_seconds())
        team_id = self.team.team_id
        self.assertAlmostEqual(
            huddles.seconds_this_month([team_id])[team_id], min(11 * 60, so_far), delta=5
        )

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES=10)
    def test_last_months_minutes_do_not_count(self):
        last = (huddles.month_start() - timedelta(days=1)).date().replace(day=1)
        HuddleUsage.objects.create(team=self.team, month=last, seconds=99_999)
        self.assertEqual(self.join(self.user).status_code, 200)

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES=0)
    def test_a_limit_of_zero_lets_nobody_in(self):
        self.assertEqual(self.join(self.user).status_code, 403)

    def test_joining_is_throttled(self):
        with mock.patch("origin.services.throttles.HuddleJoinThrottle.rate", "2/min"):
            codes = [self.join(self.user).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])


class RoomTests(HuddleBase):
    def test_no_livekit_answers_503_and_the_next_try_uses_the_same_huddle(self):
        self.create_room.side_effect = livekit.LiveKitUnavailable("no answer")
        answer = self.join(self.user)
        self.assertEqual((answer.status_code, answer.json()["code"]), (503, "huddles_unavailable"))

        self.create_room.side_effect = None
        self.create_room.return_value = "RM_later"
        self.assertEqual(self.join(self.user).status_code, 200)
        self.assertEqual(Huddle.objects.get().room_sid, "RM_later")

    def test_a_huddle_that_ends_while_someone_joins_is_replaced_by_a_new_one(self):
        old = self.enter(self.user).huddle
        sids = iter(["RM_again", "RM_new"])

        def make(name):
            if name == old.room_name:
                huddles.end_huddle(old.pk, at=timezone.now())
            return next(sids)

        self.create_room.side_effect = make
        body = self.join(self.user2).json()

        self.assertNotEqual(body["huddle"]["huddleId"], str(old.pk))
        self.assertEqual(
            claims_of(body["token"])["video"]["room"], f"huddle-{body['huddle']['huddleId']}"
        )
        self.assertEqual(old.participants.filter(user=self.user2).count(), 0)


class AccessAtTheEndOfAJoinTests(HuddleBase):
    """Asking LiveKit takes a moment. Who may join is looked at again after it."""

    def join_while(self, happens):
        def make(name):
            with self.captureOnCommitCallbacks(execute=True):
                happens()
            return self.room_sid

        self.create_room.side_effect = make
        return self.join(self.user2)

    def assert_no_token(self, answer):
        self.assertEqual((answer.status_code, answer.json()["code"]), (409, "huddle_ended"))
        self.assertNotIn("token", answer.json())

    def test_the_sessions_were_ended_meanwhile(self):
        self.assert_no_token(self.join_while(lambda: end_other_sessions(self.user2)))

    def test_the_chat_was_lost_meanwhile(self):
        mine = ChannelMember.objects.filter(channel=self.chat, user=self.user2)
        self.assert_no_token(self.join_while(lambda: mine.update(is_deleted=True)))

    def test_the_chat_was_archived_meanwhile(self):
        chat = Channel.objects.filter(pk=self.chat.pk)
        self.assert_no_token(self.join_while(lambda: chat.update(archived_at=timezone.now())))

    def test_the_account_was_switched_off_meanwhile(self):
        me = get_user_model().objects.filter(pk=self.user2.pk)
        self.assert_no_token(self.join_while(lambda: me.update(is_active=False)))

    def test_put_out_right_after_their_row_was_written(self):
        real = huddles._may_still_join

        def put_out_first(participant, user):
            huddles.put_out_everywhere(user.pk)
            return real(participant, user)

        with mock.patch.object(huddles, "_may_still_join", side_effect=put_out_first):
            self.assert_no_token(self.join(self.user2))

    def test_somebody_elses_loss_changes_nothing(self):
        self.assertEqual(self.join_while(lambda: end_other_sessions(self.user)).status_code, 200)


class OneHuddlePerChatTests(HuddleBase):
    def test_the_database_refuses_a_second_open_huddle(self):
        Huddle.objects.create(channel=self.chat, team=self.team)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Huddle.objects.create(channel=self.chat, team=self.team)

    def test_ended_ones_do_not_count(self):
        for _ in range(2):
            Huddle.objects.create(channel=self.chat, team=self.team, ended_at=timezone.now())
        Huddle.objects.create(channel=self.chat, team=self.team)


class TwoStartsAtOnceTests(HuddleMixin, CheapFlushTransactionTestCase):
    """Real commits on two connections, both past the "is there one?" read before either writes."""

    get_access_token = BaseAPITestCase.get_access_token

    def setUp(self):
        self.user = self.make_user("first")
        self.user2 = self.make_user("second")
        self.team = TeamMaster.objects.create(
            team_name="T", team_email="t@example.com", owner=self.user
        )
        super().setUp()

    def test_two_people_starting_at_once_get_one_huddle(self):
        barrier = threading.Barrier(2, timeout=20)
        real = huddles._open_huddle
        first_read = threading.local()

        def read_then_wait(channel):
            found = real(channel)
            if not getattr(first_read, "done", False):
                first_read.done = True
                self.assertIsNone(found)
                barrier.wait()
            return found

        answers = {}

        def start(name, person):
            try:
                answers[name] = self.join(person)
            finally:
                connections.close_all()

        with mock.patch.object(huddles, "_open_huddle", side_effect=read_then_wait):
            threads = [
                threading.Thread(target=start, args=(n, p))
                for n, p in (("a", self.user), ("b", self.user2))
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)

        self.assertEqual({a.status_code for a in answers.values()}, {200})
        self.assertEqual(len({a.json()["huddle"]["huddleId"] for a in answers.values()}), 1)
        self.assertEqual(Huddle.objects.count(), 1)


@override_settings(HUDDLES_ENABLED=False)
class SwitchedOffTests(HuddleBase):
    def setUp(self):
        super().setUp()
        off = override_settings(HUDDLES_ENABLED=False)
        off.enable()
        self.addCleanup(off.disable)

    def test_every_route_answers_404_signed_in_or_not(self):
        huddle = Huddle.objects.create(channel=self.chat, team=self.team, room_sid="RM_1")
        for client in (self.as_user(self.user), APIClient()):
            for method in ("get", "post", "put", "patch", "delete", "options"):
                for url in (join_url(self.chat.id), LIVE_URL, WEBHOOK_URL):
                    with self.subTest(method=method, url=url):
                        self.assertEqual(getattr(client, method)(url).status_code, 404)
        self.assertEqual(self.post_hook(webhook("room_finished", huddle)).status_code, 404)
        huddle.refresh_from_db()
        self.assertIsNone(huddle.ended_at)

    def test_nothing_calls_livekit_or_sockets(self):
        self.join(self.user)
        self.create_room.assert_not_called()
        self.push.assert_not_called()
        self.assertEqual(Huddle.objects.count(), 0)


class QueryCountTests(HuddleBase):
    def test_a_join_costs_the_same_in_a_big_chat(self):
        self.join(self.user)
        with self.assertNumQueries(self._cost()):
            self.join(self.user)
        for i in range(8):
            person = self.make_user(f"p{i}")
            ChannelMember.objects.create(channel=self.chat, user=person, role="member")
            self.enter(person, sid=f"PA_{i}")
        with self.assertNumQueries(self._cost()):
            self.join(self.user)

    def _cost(self):
        if not hasattr(self, "_measured"):
            from django.test.utils import CaptureQueriesContext

            with CaptureQueriesContext(connection) as ctx:
                self.join(self.user)
            self._measured = len(ctx)
        return self._measured
