"""The number on the icon, counted once for everyone a notification goes to (MIP-4129).

It was counted person by person, four queries each: nine tenths of the time a message to a chat of
50 took. `unread_badge_totals` counts them together, and one person is a group of one, so every
rule `test_unread_badge` pins for one person holds here too. These tests are about the group: each
gets their own number, and the queries do not grow with it.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import (
    ActivityType,
    ChannelDirectPair,
    ChannelKind,
    ChannelMember,
    ReadCursor,
)
from origin.models.common.content_report_models import UserBlock
from origin.models.common.notification_models import PushSubscription
from origin.models.common.team_models import TeamMembers
from origin.search_engine.quota import get_effective_tier, get_effective_tiers
from origin.services import unread_badge, webpush_dispatch
from origin.services.unread_badge import unread_badge_total, unread_badge_totals
from origin.tests.test_unread_badge import (
    ACTIVITY_NOTICE,
    JOIN_TEAM,
    LOCMEM,
    _Fixture,
    _plans,
)
from origin.tests.test_unread_badge_questions import _Questions

User = get_user_model()


class _Group(_Fixture):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.room = self.chat()

    def person(self, *channels, teams=None, browsers=0):
        user = User.objects.create_user(
            username=f"p-{uuid.uuid4().hex[:8]}",
            email=f"{uuid.uuid4().hex}@m4129.test",
            password=None,
        )
        for team in teams or (self.team_a,):
            TeamMembers.objects.create(team=team, attendee=user)
        for channel in channels:
            ChannelMember.objects.create(channel=channel, user=user)
        for _ in range(browsers):
            PushSubscription.objects.create(
                user=user,
                endpoint=f"https://example.com/{uuid.uuid4()}",
                p256dh="p256",
                auth="auth",
                device_id=uuid.uuid4().hex,
            )
        return user

    def direct(self, one, two, team):
        channel = self.chat(ChannelKind.DM, team=team, me_in=False)
        lo, hi = sorted((one.id, two.id))
        ChannelDirectPair.objects.create(channel=channel, user_lo=lo, user_hi=hi)
        for user in {one, two}:
            ChannelMember.objects.get_or_create(channel=channel, user=user)
        return channel

    def together(self, *people, team="a"):
        """Their numbers in one count, after checking that each alone gets the same."""
        team_id = {"a": self.team_a.team_id, "b": self.team_b.team_id, None: None}[team]
        totals = unread_badge_totals([(user.id, team_id) for user in people])
        numbers = [totals[(str(user.id), str(team_id or ""))] for user in people]
        self.assertEqual(numbers, [unread_badge_total(user.id, team_id) for user in people])
        return numbers


@override_settings(CACHES=LOCMEM)
class EachGetsTheirOwnNumber(_Group):
    def test_each_persons_chats_and_requests(self):
        busy, reader, writer = (self.person(self.room) for _ in range(3))
        side = self.chat(me_in=False)
        ChannelMember.objects.create(channel=side, user=busy)
        self.say(side, 1)
        self.inbox(JOIN_TEAM, receiver=busy)
        first = self.say(self.room, 1)
        self.assertEqual(self.together(busy, reader, writer), [3, 1, 1])

        ReadCursor.objects.create(user=reader, channel=self.room, last_read_message=first)
        self.assertEqual(self.together(busy, reader, writer), [3, 0, 1])

        self.say(self.room, 2, sender=writer)
        self.assertEqual(self.together(busy, reader, writer), [3, 1, 0])

    def test_a_chat_one_of_them_marked_unread(self):
        marked, plain = self.person(self.room), self.person(self.room)
        last = self.say(self.room, 1)
        for user, when in ((marked, timezone.now()), (plain, None)):
            ReadCursor.objects.create(
                user=user, channel=self.room, last_read_message=last, marked_unread_at=when
            )
        self.assertEqual(self.together(marked, plain), [1, 0])

    def test_several_teams(self):
        both = self.person(self.room, teams=(self.team_a, self.team_b))
        one = self.person(self.room)
        for team in (self.team_b, self.team_b, self.team_a):
            self.inbox(JOIN_TEAM, receiver=both, team=team)
        self.say(self.room, 1)

        self.assertEqual(self.together(both, one, team="a"), [2, 1])
        self.assertEqual(self.together(both, one, team="b"), [2, 0])
        self.assertEqual(self.together(both, one, team=None), [4, 1])

    def test_one_count_for_people_of_different_teams(self):
        """The rows of one write can name several teams."""
        user = self.person(teams=(self.team_a, self.team_b))
        self.inbox(JOIN_TEAM, receiver=user, team=self.team_b)
        a, b = str(self.team_a.team_id), str(self.team_b.team_id)

        totals = unread_badge_totals([(user.id, a), (user.id, b), (user.id, None)])

        uid = str(user.id)
        self.assertEqual(totals, {(uid, a): 0, (uid, b): 1, (uid, ""): 1})

    def test_a_person_who_left_the_team_is_counted_in_the_one_they_are_on(self):
        """A direct chat goes on in the team they still share (MIP-3736)."""
        left = self.person(teams=(self.team_a, self.team_b))
        stayed = self.person(teams=(self.team_a, self.team_b))
        TeamMembers.objects.filter(team=self.team_a, attendee=left).update(is_deleted=True)
        self.say(self.direct(left, stayed, self.team_a), 1, sender=self.other)
        self.inbox(JOIN_TEAM, receiver=left, team=self.team_b)
        self.inbox(JOIN_TEAM, receiver=stayed, team=self.team_b)

        # The chat for both; the request, which is of team B, only where the icon is about team B.
        self.assertEqual(self.together(left, stayed), [2, 1])

    def test_a_chat_shared_with_the_team_counts_only_for_who_is_in_it(self):
        hosted = self.chat(team=self.team_b)
        guest, colleague = self.person(hosted), self.person()
        self.share(hosted)
        self.say(hosted, 1)
        self.assertEqual(self.together(guest, colleague), [1, 0])

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_each_ones_blocks_are_their_own(self):
        blocker, plain = self.person(self.room), self.person(self.room)
        bob = self.person(self.room)
        UserBlock.objects.create(blocker=blocker, blocked=bob)
        self.say(self.room, 1, sender=bob)
        for user in (blocker, plain):
            item = self.inbox(ACTIVITY_NOTICE, receiver=user)
            item.sender = bob
            item.save(update_fields=["sender"])
        self.assertEqual(self.together(blocker, plain), [0, 2])

    def test_each_ones_history_window_is_their_plans(self):
        free, paying = self.person(self.room), self.person(self.room)
        User.objects.filter(pk=paying.pk).update(tier="pro")
        old = self.say(self.room, 1)
        type(old).objects.filter(pk=old.pk).update(ts_sent_at=timezone.now() - timedelta(days=300))
        self.assertEqual(self.together(free, paying), [0, 1])

    def test_a_failure_costs_only_the_team_it_is_about(self):
        user = self.person()
        self.inbox(JOIN_TEAM, receiver=user, team=self.team_b)
        a, b = str(self.team_a.team_id), str(self.team_b.team_id)
        real = unread_badge._totals_for

        def broken(users, team_id):
            if team_id == a:
                raise RuntimeError("db down")
            return real(users, team_id)

        with mock.patch.object(unread_badge, "_totals_for", side_effect=broken):
            totals = unread_badge_totals([(user.id, a), (user.id, b)])

        self.assertEqual(totals, {(str(user.id), a): None, (str(user.id), b): 1})


@override_settings(CACHES=LOCMEM, AGENT_QUESTIONS=True, REPORT_AND_BLOCK_ENABLED=True)
class TheQueriesDoNotGrow(_Group, _Questions):
    def queries(self, people, team_id):
        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            unread_badge_totals([(user.id, team_id) for user in people])
        return len(ctx)

    def add(self, n):
        people = [self.person(self.room) for _ in range(n)]
        for user in people:
            self.inbox(JOIN_TEAM, receiver=user)
            question = self.question(self.task())
            type(question).objects.filter(pk=question.pk).update(decider=user)
            question.task.assignee = user
            question.task.save(update_fields=["assignee"])
        UserBlock.objects.create(blocker=people[0], blocked=self.other)
        return people

    def test_with_the_people(self):
        self.say(self.room, 1)
        few = self.add(2)
        many = few + self.add(10)
        for days in (None, 30):
            for team_id in (self.team_a.team_id, None):
                with self.subTest(days=days, team=bool(team_id)), _plans(days):
                    self.assertEqual(self.queries(few, team_id), self.queries(many, team_id))
        numbers = self.together(*many)
        self.assertEqual(numbers[3], 3)  # the chat, the request, the question

    def test_the_plans_of_many_are_each_ones_plan(self):
        people = [self.person() for _ in range(4)]
        User.objects.filter(pk=people[1].pk).update(tier="pro")
        self.team_b.plan = "max"
        self.team_b.save(update_fields=["plan"])
        TeamMembers.objects.create(team=self.team_b, attendee=people[2])
        TeamMembers.objects.create(team=self.team_b, attendee=people[3], is_deleted=True)

        together = get_effective_tiers([user.id for user in people])

        self.assertEqual([together[str(u.id)] for u in people], ["free", "pro", "max", "free"])
        alone = {str(user.id): get_effective_tier(str(user.id)) for user in people}
        self.assertEqual(alone, together)
        # Now from the cache, which the line above filled.
        with self.assertNumQueries(0):
            self.assertEqual(get_effective_tiers([user.id for user in people]), together)


@override_settings(CACHES=LOCMEM)
class OneMessageToMany(_Group):
    def send(self, fn, *args):
        """`{endpoint: badge_count}` of the browsers told, and how often a number was counted."""
        with (
            mock.patch.object(webpush_dispatch, "vapid_configured", return_value=True),
            mock.patch.object(webpush_dispatch, "send_web_push") as sent,
            mock.patch.object(
                webpush_dispatch._executor, "submit", side_effect=lambda f, **kw: f(**kw)
            ),
            mock.patch.object(
                unread_badge, "_totals_for", side_effect=unread_badge._totals_for
            ) as counted,
        ):
            fn(*args)
        return {
            c.kwargs["endpoint"]: c.kwargs["payload"].get("badge_count")
            for c in sent.call_args_list
        }, counted

    def endpoint(self, user):
        return PushSubscription.objects.filter(user=user).values_list("endpoint", flat=True)[0]

    def test_a_message(self):
        one, two = self.person(self.room, browsers=2), self.person(self.room, browsers=1)
        nowhere = self.person(self.room)
        self.inbox(JOIN_TEAM, receiver=two)
        message = self.say(self.room, 1)

        told, counted = self.send(
            webpush_dispatch.dispatch_push_for_message, message, [one.id, two.id, nowhere.id]
        )

        self.assertEqual(len(told), 3)
        self.assertEqual((told[self.endpoint(one)], told[self.endpoint(two)]), (1, 2))
        # Once, and not for the person with no browser.
        counted.assert_called_once()
        self.assertEqual(counted.call_args.args[0], {str(one.id), str(two.id)})

    def test_activities(self):
        one, two = self.person(self.room, browsers=1), self.person(self.room, browsers=1)
        self.inbox(JOIN_TEAM, receiver=one)
        message = self.say(self.room, 1)
        rows = [
            self.activity(ActivityType.MENTION, channel=self.room, message=message, recipient=user)
            for user in (one, two)
        ]

        told, counted = self.send(webpush_dispatch.dispatch_push_for_activities, rows)

        self.assertEqual(told, {self.endpoint(one): 2, self.endpoint(two): 1})
        counted.assert_called_once()

    def test_nothing_is_counted_when_nobody_has_a_browser(self):
        people = [self.person(self.room) for _ in range(3)]
        message = self.say(self.room, 1)

        _, counted = self.send(
            webpush_dispatch.dispatch_push_for_message, message, [user.id for user in people]
        )

        counted.assert_not_called()

    def test_a_failure_costs_nobody_their_notification(self):
        people = [self.person(self.room, browsers=1) for _ in range(2)]
        message = self.say(self.room, 1)

        with mock.patch.object(
            unread_badge.BadgeCounts, "_with_a_browser", side_effect=RuntimeError("timeout")
        ):
            told, _ = self.send(
                webpush_dispatch.dispatch_push_for_message, message, [user.id for user in people]
            )

        self.assertEqual(sorted(told.values()), [1, 1])
