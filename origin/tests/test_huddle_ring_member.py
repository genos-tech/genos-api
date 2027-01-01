"""MIP-3965: somebody in a call rings a member of the chat who is not in it.

`GET /api/v3/huddles/{id}/ring/` says who can be rung, `POST` rings one of them, and the live list
tells that person's open app.
"""

import json
import uuid
from unittest import mock

from django.core.cache import cache
from django.test import override_settings

from origin.models.chat.huddle_models import Huddle
from origin.models.chat.unified_models import ChannelKind, ChannelMember
from origin.models.common.content_report_models import UserBlock
from origin.models.common.notification_models import NotificationPreference
from origin.models.common.team_models import TeamMembers
from origin.services import huddle_ring, huddles, throttles
from origin.services.throttles import HuddleRingThrottle
from origin.tests.huddle_support import LIVE_URL, NOW
from origin.tests.security_clock import MidMinute
from origin.tests.test_huddle_quiet import QuietCase


def ring_url(huddle_id) -> str:
    return f"/api/v3/huddles/{huddle_id}/ring/"


class RingCase(QuietCase):
    """A group of three: `user` (in the call), `user2` and `third`."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(huddle_ring, "push_huddle_ring")
        self.push_ring = patcher.start()
        self.addCleanup(patcher.stop)
        self.third = self.member("third")
        self.group = self.make_chat(self.user, self.user2, self.third)
        self.row = self.call(chat=self.group)
        self.cards.clear()

    def member(self, name):
        person = self.make_user(name)
        TeamMembers.objects.create(team=self.team, attendee=person)
        self.subscribe(person)
        return person

    def ring(self, target=None, by=None, huddle_id=None):
        return self.committed(
            self.as_user(by or self.user).post,
            ring_url(huddle_id or self.row.huddle_id),
            {"userId": str((target or self.user2).pk)},
            format="json",
        )

    def people(self, by=None):
        return self.as_user(by or self.user).get(ring_url(self.row.huddle_id))

    def rings(self, person=None):
        return self.as_user(person or self.user2).get(LIVE_URL).json()["rings"]

    def later(self):
        """Past the shortest time between two rings of one person."""
        self.clock += 60
        cache.delete_many(
            [
                huddle_ring.floor_key(self.row.huddle_id, person.pk)
                for person in (self.user, self.user2, self.third)
            ]
        )

    def assert_silent_to_all(self):
        self.assertEqual(self.cards, [])
        self.push_ring.assert_not_called()


class RingingTests(RingCase):
    def test_the_person_is_rung_on_their_devices_and_in_the_open_app(self):
        answer = self.ring()
        self.assertEqual(answer.status_code, 204)
        (card,) = self.to(self.user2)
        payload = card["payload"]
        self.assertEqual(payload["title"], f"{self.user.username} is calling you")
        self.assertEqual(payload["body"], self.group.title)
        self.assertIs(payload["requireInteraction"], True)
        self.assertEqual([a["action"] for a in payload["actions"]], ["join", "dismiss"])
        self.assertEqual(payload["url"], f"/workspace/chat/gm/{self.group.id}")
        self.assertEqual(card["urgency"], "high")
        self.assertEqual(self.to(self.third), [])
        self.push_ring.assert_called_once_with(str(self.user2.pk), str(self.row.huddle_id))
        (ring,) = self.rings()
        self.assertEqual(ring["huddleId"], str(self.row.huddle_id))
        self.assertEqual(ring["callerId"], str(self.user.pk))
        self.assertIs(ring["quiet"], False)
        self.assertTrue(ring["ringId"])
        self.assertLess(ring["ageSeconds"], 30)
        self.assertEqual(self.rings(self.third), [])

    def test_a_person_rung_again_soon_is_not_told_twice(self):
        self.ring()
        answer = self.ring(by=self.user)
        self.assertEqual(answer.status_code, 204)
        self.assertEqual(len(self.to(self.user2)), 1)
        self.assertEqual(self.push_ring.call_count, 1)

    def test_after_not_now_the_same_callers_ring_is_quiet(self):
        self.ring()
        first = self.rings()[0]["ringId"]
        self.decline(self.row)
        self.assertEqual(self.rings(), [])
        self.cards.clear()
        self.later()
        self.ring()
        (card,) = self.to(self.user2)
        self.assertIs(card["payload"]["silent"], True)
        self.assertNotIn("requireInteraction", card["payload"])
        (ring,) = self.rings()
        self.assertIs(ring["quiet"], True)
        self.assertNotEqual(ring["ringId"], first)
        # It shows again, and can be joined.
        self.assertNotIn(
            str(self.row.huddle_id),
            self.as_user(self.user2).get(LIVE_URL).json()["dismissed"],
        )

    def test_three_unanswered_rings_make_the_next_one_quiet(self):
        for _ in range(3):
            self.cards.clear()
            self.ring()
            (card,) = self.to(self.user2)
            self.assertNotIn("silent", card["payload"])
            self.later()
        self.cards.clear()
        self.ring()
        self.assertIs(self.to(self.user2)[0]["payload"]["silent"], True)

    def test_ten_minutes_later_it_rings_again(self):
        self.ring()
        self.decline(self.row)
        self.later()
        self.clock += 10 * 60
        self.cards.clear()
        self.ring()
        self.assertNotIn("silent", self.to(self.user2)[0]["payload"])

    def test_another_persons_ring_is_not_quieted(self):
        self.enter(self.third, self.group, at=NOW + 90)
        self.ring()
        self.decline(self.row)
        self.later()
        self.cards.clear()
        self.ring(by=self.third)
        self.assertNotIn("silent", self.to(self.user2)[0]["payload"])

    def test_coming_into_the_call_ends_the_ring(self):
        self.ring()
        self.committed(self.enter, self.user2, self.group, at=NOW + 90)
        self.assertEqual(self.rings(), [])

    def test_a_ring_that_was_not_answered_is_missed_when_the_call_ends(self):
        self.ring()
        self.cards.clear()
        self.give_up(self.row)
        (card,) = self.to(self.user2)
        self.assertEqual(card["payload"]["title"], f"Missed huddle from {self.user.username}")
        self.assertIs(card["payload"]["silent"], True)
        self.assertEqual(self.to(self.third), [])
        self.assertEqual(self.rings(), [])

    def test_a_direct_message_can_ring_again(self):
        row = self.call(chat=self.dm)
        self.cards.clear()
        self.assertEqual(self.ring(huddle_id=row.huddle_id).status_code, 204)
        self.assertEqual(len(self.to(self.user2)), 1)


class QuietByThePersonsOwnChoiceTests(RingCase):
    def assert_no_card(self):
        answer = self.ring()
        # The same answer as any ring: what somebody has switched off is theirs.
        self.assertEqual(answer.status_code, 204)
        self.assertEqual(self.to(self.user2), [])

    def preferences(self, **fields):
        NotificationPreference.objects.create(user=self.user2, **fields)

    def test_a_muted_chat(self):
        self.preferences(muted_chats=[{"chat_type": 2, "chat_id": str(self.group.id)}])
        self.assert_no_card()

    def test_the_ring_switched_off(self):
        self.preferences(category_settings={"huddle_ring": False})
        self.assert_no_card()

    def test_paused_notifications(self):
        with mock.patch("origin.services.webpush_gating.is_snoozed", return_value=True):
            self.preferences()
            self.assert_no_card()

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_somebody_who_blocks_the_caller_hears_nothing(self):
        UserBlock.objects.create(blocker=self.user2, blocked=self.user)
        answer = self.ring()
        self.assertEqual(answer.status_code, 204)
        self.assert_silent_to_all()
        self.assertEqual(self.rings(), [])


class WhoMayRingWhomTests(MidMinute, RingCase):
    clock_modules = (throttles,)  # the limit counts in fixed minutes

    def assert_not_found(self, answer):
        self.assertEqual(answer.status_code, 404)
        self.assert_silent_to_all()

    def test_a_member_who_is_not_in_the_call_cannot_ring_or_list(self):
        self.assert_not_found(self.ring(by=self.third))
        self.assertEqual(self.people(by=self.third).status_code, 404)

    def test_a_stranger_cannot_ring_or_list(self):
        stranger = self.make_user("stranger")
        self.make_team(stranger)
        self.assert_not_found(self.ring(by=stranger))
        self.assertEqual(self.people(by=stranger).status_code, 404)

    def test_somebody_who_left_the_call_cannot_ring(self):
        self.give_up(self.row)
        self.assert_not_found(self.ring())

    def test_somebody_removed_from_the_chat_cannot_ring(self):
        ChannelMember.objects.filter(channel=self.group, user=self.user).update(is_deleted=True)
        self.assert_not_found(self.ring())
        self.assertEqual(self.people().status_code, 404)

    def test_only_members_of_the_chat_can_be_rung(self):
        outsider = self.member("outsider")
        self.assert_not_found(self.ring(outsider))
        self.assert_not_found(self.ring(self.user))

    def test_a_removed_or_deleted_member_cannot_be_rung(self):
        ChannelMember.objects.filter(channel=self.group, user=self.user2).update(is_deleted=True)
        self.assert_not_found(self.ring())
        self.third.is_deleted = True
        self.third.save(update_fields=["is_deleted"])
        self.assert_not_found(self.ring(self.third))

    def test_a_body_without_a_user_is_not_found(self):
        for body in ({}, {"userId": "nobody"}, {"userId": 7}, {"userId": str(uuid.uuid4())}):
            answer = self.as_user(self.user).post(ring_url(self.row.huddle_id), body, format="json")
            self.assert_not_found(answer)

    def test_a_body_that_is_not_an_object_is_refused_and_rings_nobody(self):
        # The app's rule for a JSON body (`object_body`): an empty value reads as `{}`.
        cases = [([], 404), ("", 404), (0, 404), (False, 404), (None, 404)]
        target = str(self.user2.pk)
        cases += [([target], 400), (target, 400), (1, 400), (True, 400)]
        for body, expected in cases:
            with self.subTest(body=body):
                cache.clear()
                answer = self.as_user(self.user).post(
                    ring_url(self.row.huddle_id), json.dumps(body), content_type="application/json"
                )
                self.assertEqual(answer.status_code, expected)
        self.assert_silent_to_all()

    def test_an_unknown_huddle(self):
        self.assert_not_found(self.ring(huddle_id=uuid.uuid4()))

    def test_while_huddles_are_off(self):
        with override_settings(HUDDLES_ENABLED=False):
            self.assert_not_found(self.ring())

    def test_while_huddles_are_limited_to_other_teams(self):
        with override_settings(HUDDLES_ONLY_TEAMS=frozenset([uuid.uuid4()])):
            self.assert_not_found(self.ring())

    def test_somebody_without_huddles_cannot_be_rung(self):
        guest = self.make_user("guest")
        other = self.make_team(guest)
        ChannelMember.objects.create(channel=self.group, user=guest, role="member")
        with override_settings(HUDDLES_ONLY_TEAMS=frozenset([self.team.team_id])):
            self.assert_not_found(self.ring(guest))
            self.assertNotIn(str(guest.pk), self.people().json()["people"])
        self.assertIn(str(guest.pk), self.people().json()["people"])
        self.assertIsNotNone(other)

    def test_a_person_in_the_call_is_not_rung(self):
        self.enter(self.user2, self.group, at=NOW + 90)
        self.cards.clear()
        self.assertEqual(self.ring().status_code, 204)
        self.assert_silent_to_all()

    def test_rings_are_limited_per_person(self):
        with mock.patch.object(HuddleRingThrottle, "rate", "2/min"):
            self.assertEqual(self.ring().status_code, 204)
            self.assertEqual(self.ring(self.third).status_code, 204)
            self.assertEqual(self.ring(self.third).status_code, 429)


class MissedNoticeTests(RingCase):
    """Who is told "Missed huddle" is checked when the notice is sent."""

    def assert_not_told(self):
        self.cards.clear()
        self.give_up(self.row)
        self.assertEqual(self.to(self.user2), [])

    def test_somebody_no_longer_in_the_chat(self):
        self.ring()
        ChannelMember.objects.filter(channel=self.group, user=self.user2).update(is_deleted=True)
        self.assert_not_told()

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_somebody_who_blocks_the_person_who_rang(self):
        self.ring()
        UserBlock.objects.create(blocker=self.user2, blocked=self.user)
        self.assert_not_told()

    def test_somebody_who_no_longer_has_huddles(self):
        self.ring()
        with mock.patch.object(huddles, "has_huddles", lambda uid: str(uid) != str(self.user2.pk)):
            self.assert_not_told()


class OneCallerAcrossChatsTests(RingCase):
    """The unanswered count and "Not now" for one caller and one person hold in every chat."""

    def second_call(self):
        """The caller moves on to a call in another group with the same person."""
        other = self.make_chat(self.user, self.user2, self.member("fourth"))
        self.row = self.call(chat=other)
        self.cards.clear()

    def ring_three_times(self):
        for _ in range(3):
            self.ring()
            self.later()

    def assert_ring(self, *, quiet):
        self.cards.clear()
        self.ring()
        (card,) = self.to(self.user2)
        self.assertIs(card["payload"].get("silent", False), quiet)
        self.assertIs(self.rings()[0]["quiet"], quiet)

    def ring_runs_out(self):
        """What the cache does after the ring's half minute."""
        cache.delete(huddle_ring._ring_key(self.row.huddle_id, self.user2.pk))
        self.later()

    def test_three_unanswered_rings_make_one_in_another_chat_quiet(self):
        self.ring_three_times()
        self.second_call()
        self.assert_ring(quiet=True)

    def test_not_now_makes_a_ring_in_another_chat_quiet(self):
        self.ring()
        self.decline(self.row)
        self.later()
        self.second_call()
        self.assert_ring(quiet=True)

    def test_it_rings_again_after_ten_minutes(self):
        self.ring_three_times()
        self.decline(self.row)
        self.clock += 10 * 60
        self.second_call()
        self.assert_ring(quiet=False)

    def test_unanswered_direct_calls_count_for_a_ring_in_a_group(self):
        for _ in range(3):
            self.missed(chat=self.dm)
        self.row = self.call(chat=self.group)
        self.assert_ring(quiet=True)

    def test_a_direct_call_still_rings_after_unanswered_rings_elsewhere(self):
        self.ring_three_times()
        self.assert_rings(self.call(chat=self.dm))

    def test_a_direct_call_is_quiet_after_not_now_to_that_caller_elsewhere(self):
        self.ring()
        self.decline(self.row)
        self.assert_quiet(self.call(chat=self.dm))

    def test_coming_into_a_call_of_a_chat_with_the_caller_ends_both(self):
        self.ring()
        self.decline(self.row)
        self.ring_three_times()
        self.committed(self.enter, self.user2, self.dm, at=NOW + 90)
        self.later()
        self.second_call()
        self.assert_ring(quiet=False)

    def test_not_now_after_the_ring_ran_out_counts(self):
        self.ring()
        self.ring_runs_out()
        self.decline(self.row)
        self.assert_ring(quiet=True)

    def test_dismissing_after_having_answered_is_not_a_not_now(self):
        self.ring()
        answered = self.committed(self.enter, self.user2, self.group, at=NOW + 90)
        self.committed(self.leave, answered, joined=NOW + 90, at=NOW + 100)
        self.decline(self.row)
        self.later()
        self.assert_ring(quiet=False)


class PeopleTests(RingCase):
    def test_the_members_who_are_not_in_the_call(self):
        answer = self.people()
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(
            sorted(answer.json()["people"]), sorted([str(self.user2.pk), str(self.third.pk)])
        )
        self.assertEqual(answer["Cache-Control"], "no-store")
        self.enter(self.third, self.group, at=NOW + 90)
        self.assertEqual(self.people().json()["people"], [str(self.user2.pk)])

    def test_it_costs_the_same_for_a_big_chat(self):
        huddle = Huddle.objects.select_related("channel").get(pk=self.row.huddle_id)
        with override_settings(HUDDLES_ONLY_TEAMS=frozenset([self.team.team_id])):
            with self.assertNumQueries(1):
                huddle_ring.ringable(huddle, self.user.pk)
            for n in range(5):
                ChannelMember.objects.create(
                    channel=self.group, user=self.member(f"more{n}"), role="member"
                )
            with self.assertNumQueries(1):
                self.assertEqual(len(huddle_ring.ringable(huddle, self.user.pk)), 7)
        self.assertEqual(huddle.channel.kind, ChannelKind.GM)
        self.assertTrue(huddles.enabled())
