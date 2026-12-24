""" "Stay": somebody alone in a huddle keeps it open for another `ALONE_AFTER` (MIP-3704)."""

from __future__ import annotations

import time
import uuid
from datetime import timedelta

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.chat.huddle_models import Huddle
from origin.models.chat.unified_models import ChannelMember
from origin.models.common.team_models import TeamMembers
from origin.services import huddle_repair
from origin.tests.huddle_support import HuddleMixin, stay_url
from origin.tests.test_base import BaseAPITestCase


class StayBase(HuddleMixin, BaseAPITestCase):
    def stay(self, person, huddle):
        return self.as_user(person).post(stay_url(getattr(huddle, "pk", huddle)), {}, format="json")

    def repair(self):
        with self.captureOnCommitCallbacks(execute=True):
            return huddle_repair.repair()

    def alone(self, since_minutes, person=None):
        """One person in the call, alone for `since_minutes`; LiveKit says the same."""
        start = int(time.time()) - since_minutes * 60
        row = self.enter(person or self.user, at=start)
        self.runs(row.huddle, (row, f"PA_{row.pk}", start))
        return row

    def huddle(self, row):
        return Huddle.objects.get(pk=row.huddle_id)

    def assert_just_restarted(self, row, *, after):
        since = self.huddle(row).alone_since
        self.assertGreaterEqual(since, after)
        self.assertLessEqual(since, timezone.now())


class StayTests(StayBase):
    def test_stay_starts_the_ten_minutes_again(self):
        row = self.alone(11)  # overdue: the next pass would end it
        before = timezone.now()

        answer = self.stay(self.user, row.huddle)

        self.assertEqual((answer.status_code, answer.content), (204, b""))
        self.assert_just_restarted(row, after=before)
        self.repair()
        self.assertIsNone(self.huddle(row).ended_at)
        self.assertEqual(self.asked, [])

    def test_ten_minutes_after_stay_it_ends(self):
        row = self.alone(9)
        self.stay(self.user, row.huddle)
        Huddle.objects.filter(pk=row.huddle_id).update(
            alone_since=timezone.now() - huddle_repair.ALONE_AFTER
        )

        self.repair()

        self.assertIsNotNone(self.huddle(row).ended_at)

    def test_stay_while_the_check_is_looking_is_kept(self):
        """The pass read the old time before it asked LiveKit."""
        row = self.alone(11)
        room = row.huddle.room_name
        answers = []

        def pressed_meanwhile(name):
            answers.append(self.stay(self.user, row.huddle).status_code)
            return list(self.inside.get(name, []))

        self.list_participants.side_effect = pressed_meanwhile

        self.repair()

        self.assertEqual(answers, [204], room)
        self.assertIsNone(self.huddle(row).ended_at)

    def test_in_a_call_of_two_nothing_is_written(self):
        row = self.enter(self.user)
        self.enter(self.user2)

        self.assertEqual(self.stay(self.user, row.huddle).status_code, 204)

        self.assertIsNone(self.huddle(row).alone_since)

    def test_it_does_not_make_a_call_longer_than_a_call_may_be(self):
        row = self.alone(11)
        Huddle.objects.filter(pk=row.huddle_id).update(
            started_at=timezone.now() - timedelta(hours=12.01)
        )
        self.assertEqual(self.stay(self.user, row.huddle).status_code, 204)

        self.repair()

        self.assertIsNotNone(self.huddle(row).ended_at)

    def test_only_somebody_in_the_call(self):
        row = self.alone(5)
        since = self.huddle(row).alone_since
        outsider = self.make_user("outsider")
        self.make_team(outsider)

        # In the chat and not in the call; in the chat with a token only; not in the chat.
        answers = [self.stay(self.user2, row.huddle)]
        self.assertEqual(self.join(self.user2).status_code, 200)
        answers += [self.stay(self.user2, row.huddle), self.stay(outsider, row.huddle)]
        answers.append(self.stay(self.user, uuid.uuid4()))

        self.assertEqual([a.status_code for a in answers], [404] * 4)
        self.assertEqual(len({a.content for a in answers}), 1)
        self.assertEqual(self.huddle(row).alone_since, since)

    def test_somebody_who_left(self):
        row = self.enter(self.user)
        self.enter(self.user2)
        self.leave(row)

        self.assertEqual(self.stay(self.user, row.huddle).status_code, 404)

    def test_somebody_who_may_no_longer_be_in_it(self):
        row = self.alone(5, self.user2)
        since = self.huddle(row).alone_since
        ChannelMember.objects.filter(channel=self.chat, user=self.user2).delete()

        self.assertEqual(self.stay(self.user2, row.huddle).status_code, 404)
        self.assertEqual(self.huddle(row).alone_since, since)

    def test_a_call_that_ended(self):
        row = self.alone(5)
        self.finish(row.huddle)

        self.assertEqual(self.stay(self.user, row.huddle).status_code, 404)

    def test_not_signed_in(self):
        row = self.alone(5)

        answer = APIClient().post(stay_url(row.huddle_id), {}, format="json")

        self.assertEqual(answer.status_code, 401)


class StayLimitsTests(StayBase):
    """Huddles off, or limited to some teams (MIP-3703): one answer."""

    def setUp(self):
        super().setUp()
        self.outsider = self.make_user("outsider")
        self.other_team = self.make_team(self.outsider)

    def only(self, team):
        return override_settings(HUDDLES_ONLY_TEAMS=frozenset([team.team_id]))

    def assert_as_off(self, person, row):
        since = self.huddle(row).alone_since
        with override_settings(HUDDLES_ENABLED=False):
            off = self.stay(person, row.huddle)
        answer = self.stay(person, row.huddle)

        self.assertEqual((off.status_code, answer.status_code), (404, 404))
        self.assertEqual(answer.json(), off.json())
        self.assertEqual(self.huddle(row).alone_since, since)

    def test_off(self):
        row = self.alone(5)
        with override_settings(HUDDLES_ENABLED=False):
            self.assertEqual(self.stay(self.user, row.huddle).status_code, 404)

    def test_a_listed_team_has_stay(self):
        row = self.alone(5)
        with self.only(self.team):
            self.assertEqual(self.stay(self.user, row.huddle).status_code, 204)

    def test_the_chat_of_a_team_that_is_not_listed(self):
        TeamMembers.objects.create(team=self.other_team, attendee=self.user)
        row = self.alone(5)
        with self.only(self.other_team):
            self.assert_as_off(self.user, row)

    def test_a_guest_who_is_not_a_member_of_a_listed_team(self):
        chat = self.make_chat(self.user, self.outsider, is_external=True, is_private=True)
        row = self.enter(self.outsider, chat)
        with self.only(self.team):
            self.assert_as_off(self.outsider, row)
