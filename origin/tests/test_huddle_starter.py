"""Whose minutes a huddle uses: the person who started it (MIP-4074, Ken 2026-12-27)."""

from __future__ import annotations

import time
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from origin.models.chat.huddle_models import Huddle, HuddleParticipant, HuddleStarterUsage
from origin.models.chat.unified_models import ChannelKind
from origin.models.common.team_models import TeamMaster
from origin.models.common.trial_models import CoreTrial
from origin.services import huddle_repair, huddles
from origin.tests.huddle_support import NOW, HuddleMixin, plan_minutes, webhook
from origin.tests.test_base import BaseAPITestCase

BOTH = (ChannelKind.GM, ChannelKind.DM)


class StarterBase(HuddleMixin, BaseAPITestCase):
    """`self.user` and `self.core` are on Core with 100 minutes, `self.user2` is on Free with none."""

    def setUp(self):
        super().setUp()
        table = plan_minutes(100, free=0)
        table.enable()
        self.addCleanup(table.disable)
        self.core = self.make_user("core")
        for person in (self.user, self.core):
            self.on_plan(person, "core")

    def on_plan(self, person, tier):
        person.tier = tier
        person.save(update_fields=["tier"])
        cache.clear()

    def spend(self, minutes, starter=None):
        HuddleStarterUsage.objects.update_or_create(
            starter=starter or self.user,
            month=huddles.month_start().date(),
            defaults={"seconds": int(minutes * 60)},
        )

    def starter(self, chat=None):
        """Who started the newest call of the chat."""
        return Huddle.objects.filter(channel=chat or self.chat).latest("created_at").starter_id

    def everybody_left(self, *rows, seconds_ago):
        for row in rows:
            self.leave(row)
        at = timezone.now() - timedelta(seconds=seconds_ago)
        HuddleParticipant.objects.filter(pk__in=[row.pk for row in rows]).update(left_at=at)


class WhoStartedTests(StarterBase):
    def test_the_first_one_in_not_the_first_one_to_ask(self):
        chat = self.make_chat(self.user, self.core)
        asked = self.join(self.user, chat)
        self.assertIsNone(self.starter(chat))
        self.enter(self.core, chat)
        self.assertEqual(self.starter(chat), self.core.id)
        # The one who asked first comes in second: it stays the other's call.
        row = HuddleParticipant.objects.get(pk=asked.json()["participantId"])
        self.post_hook(webhook("participant_joined", row.huddle, row, sid="PA_late"))
        self.assertEqual(self.starter(chat), self.core.id)

    def test_who_joins_a_running_one_does_not_become_the_starter(self):
        chat = self.make_chat(self.user, self.user2, self.core)
        caller = self.enter(self.user, chat)
        for person in (self.user2, self.core):
            self.enter(person, chat)
        self.leave(caller)
        self.assertEqual(self.starter(chat), self.user.id)

    def test_a_free_person_who_comes_in_after_the_starter_left_is_not_the_starter(self):
        caller = self.enter(self.user)
        answer = self.join(self.user2)
        self.leave(caller)
        row = HuddleParticipant.objects.get(pk=answer.json()["participantId"])
        self.post_hook(webhook("participant_joined", row.huddle, row, sid="PA_late"))
        self.assertEqual(self.starter(), self.user.id)

    def test_after_a_break_it_is_still_the_starters_call_whoever_is_back_first(self):
        for kind in BOTH:
            for back in (self.user, self.core):
                with self.subTest(kind=kind, back=back.username):
                    chat = self.make_chat(self.user, self.core, kind=kind)
                    rows = self.enter(self.user, chat), self.enter(self.core, chat)
                    self.everybody_left(*rows, seconds_ago=5)
                    self.enter(back, chat, sid="PA_back", at=int(time.time()))
                    self.assertEqual(self.starter(chat), self.user.id)
                    self.assertEqual(
                        Huddle.objects.filter(channel=chat).count(), 1 + (kind == ChannelKind.DM)
                    )

    def test_a_free_person_is_never_the_first_one_back(self):
        for kind in BOTH:
            with self.subTest(kind):
                chat = self.make_chat(self.user, self.user2, kind=kind)
                rows = self.enter(self.user, chat), self.enter(self.user2, chat)
                self.everybody_left(*rows, seconds_ago=5)
                self.assertEqual(self.join(self.user2, chat).json()["needsPlan"], "core")
                self.enter(self.user, chat, sid="PA_back", at=int(time.time()))
                self.assertEqual(self.join(self.user2, chat).status_code, 200)
                self.assertEqual(self.starter(chat), self.user.id)

    def test_when_the_call_ends_while_they_join_it_they_start_one_on_their_own_minutes(self):
        chat = self.make_chat(self.user, self.core)
        running = self.enter(self.user, chat).huddle

        def ends_it(name):
            huddles.end_huddle(running.pk, at=timezone.now())
            return self.room_sid

        self.create_room.side_effect = ends_it
        self.spend(100, self.core)
        self.assert_code(self.join(self.core, chat), "you")
        self.spend(0, self.core)
        self.create_room.side_effect = lambda name: self.room_sid
        self.enter(self.core, chat)
        self.assertEqual(self.starter(chat), self.core.id)

    def assert_code(self, answer, whose):
        self.assertEqual(answer.status_code, 403, answer.content)
        self.assertEqual(answer.json()["minutesOf"], whose)

    def test_an_app_that_reconnects_by_itself_does_not_take_the_call_over(self):
        chat = self.make_chat(self.user, self.core)
        rows = self.enter(self.user, chat), self.enter(self.core, chat)
        self.everybody_left(*rows, seconds_ago=5)
        # With the token it has, so without asking to join.
        self.post_hook(webhook("participant_joined", rows[1].huddle, rows[1], sid="PA_again"))
        self.assertEqual(self.starter(chat), self.user.id)

    def test_the_news_that_they_left_can_be_the_first_that_comes(self):
        chat = self.make_chat(self.user, self.core)
        answer = self.join(self.user, chat)
        row = HuddleParticipant.objects.get(pk=answer.json()["participantId"])
        now = int(time.time())
        self.leave(row, joined=now - 20, at=now)
        self.assertEqual(self.starter(chat), self.user.id)
        self.assertEqual(HuddleStarterUsage.objects.get().seconds, 20)

    def test_a_call_that_nobody_is_known_to_have_started_is_not_continued(self):
        chat = self.make_chat(self.user, self.core)
        self.everybody_left(self.enter(self.user, chat), self.enter(self.core, chat), seconds_ago=5)
        Huddle.objects.filter(channel=chat).update(starter=None)
        self.enter(self.core, chat, sid="PA_back", at=int(time.time()))
        self.assertEqual(self.starter(chat), self.core.id)

    def test_after_a_minute_who_starts_again_is_the_starter(self):
        for kind in BOTH:
            with self.subTest(kind):
                chat = self.make_chat(self.user, self.core, kind=kind)
                rows = self.enter(self.user, chat), self.enter(self.core, chat)
                self.everybody_left(*rows, seconds_ago=61)
                self.enter(self.core, chat, sid="PA_back", at=int(time.time()))
                self.assertEqual(self.starter(chat), self.core.id)

    def test_the_time_before_a_new_starter_stays_with_the_old_one(self):
        chat = self.make_chat(self.user, self.core)
        self.everybody_left(self.enter(self.user, chat), seconds_ago=61)
        now = int(time.time())
        row = self.enter(self.core, chat, at=now)
        self.leave(row, joined=now, at=now + 20)
        seconds = dict(HuddleStarterUsage.objects.values_list("starter", "seconds"))
        self.assertEqual(seconds, {self.user.id: 60, self.core.id: 20})


class LimitTests(StarterBase):
    def assert_used(self, answer, whose, sentence):
        self.assertEqual(answer.status_code, 403, answer.content)
        # The apps from before this read the code, and say that the minutes are used up until the 1st.
        self.assertEqual(
            answer.json(),
            {
                "code": "huddle_total_minutes_used",
                "minutesOf": whose,
                "error": f"{sentence} huddle minutes for this month. New ones come on the 1st (UTC).",
            },
        )

    def assert_mine_used(self, answer):
        self.assert_used(answer, "you", "You have used your")

    def assert_starters_used(self, answer):
        self.assert_used(answer, "starter", "The person who started this huddle has used their")

    def test_who_has_used_theirs_starts_no_call_in_any_team(self):
        self.spend(100)
        self.assert_mine_used(self.join(self.user))
        other = self.make_chat(self.user, team=self.make_team(self.user))
        self.assert_mine_used(self.join(self.user, other))
        self.assertFalse(Huddle.objects.exists())
        self.create_room.assert_not_called()

    def test_just_below_it_they_do(self):
        self.spend(99.9)
        self.assertEqual(self.join(self.user).status_code, 200)

    def test_they_can_still_join_what_somebody_else_started(self):
        self.enter(self.core, chat := self.make_chat(self.user, self.core))
        self.spend(100)
        self.assertEqual(self.join(self.user, chat).status_code, 200)

    def test_nobody_new_gets_into_a_call_whose_starter_has_used_theirs(self):
        chat = self.make_chat(self.user, self.user2, self.core)
        self.enter(self.user, chat)
        self.spend(100)
        for person in (self.user2, self.core):
            self.assert_starters_used(self.join(person, chat))

    def test_last_months_minutes_do_not_count(self):
        last = (huddles.month_start() - timedelta(days=1)).date().replace(day=1)
        HuddleStarterUsage.objects.create(starter=self.user, month=last, seconds=99_999)
        self.assertEqual(self.join(self.user).status_code, 200)

    def test_after_the_call_ended_for_it_another_paid_plan_can_go_on_at_once(self):
        for kind in BOTH:
            for back, status in ((self.user, 403), (self.user2, 403), (self.core, 200)):
                with self.subTest(kind=kind, back=back.username):
                    self.spend(0)
                    other = self.core if back == self.user else back
                    chat = self.make_chat(self.user, other, kind=kind)
                    rows = self.enter(self.user, chat), self.enter(other, chat)
                    self.everybody_left(*rows, seconds_ago=5)
                    self.spend(110)
                    answer = self.join(back, chat)
                    self.assertEqual(answer.status_code, status)
                    if back == self.user:
                        self.assert_mine_used(answer)
                    elif back == self.user2:
                        self.assertEqual(answer.json()["needsPlan"], "core")
                    else:
                        self.enter(back, chat, sid="PA_back", at=int(time.time()))
                        self.assertEqual(self.starter(chat), back.id)

    def test_a_starter_whose_plan_ended_is_told_about_the_plan_and_others_about_the_minutes(self):
        self.enter(self.user)
        self.on_plan(self.user, "free")
        self.assertEqual(self.join(self.user).json()["needsPlan"], "core")
        self.assert_starters_used(self.join(self.user2))

    def test_a_call_from_before_this_counts_for_nobody(self):
        self.enter(self.user)
        self.enter(self.core, chat := self.make_chat(self.core))
        Huddle.objects.filter(channel=self.chat).update(starter=None)
        self.spend(110)
        self.spend(110, self.core)
        row = self.enter(self.user2)
        self.assertIsNone(self.starter())
        for huddle in Huddle.objects.all():
            self.runs(huddle, *((p, p.connection_sid, NOW) for p in huddle.participants.all()))
        with self.captureOnCommitCallbacks(execute=True):
            huddle_repair.repair()
        self.assertTrue(self.open_huddles(self.chat).exists())
        self.assertFalse(self.open_huddles(chat).exists())
        self.leave(row)
        self.assertEqual(HuddleStarterUsage.objects.filter(starter=self.user2).count(), 0)

    def test_a_call_somebody_else_started_again_during_the_pass_goes_on(self):
        huddle = self.enter(self.user).huddle
        self.spend(110)
        self.runs(huddle, *((p, p.connection_sid, NOW) for p in huddle.participants.all()))
        over = huddles.huddles_over_their_minutes

        def then_another_starts_it(starters):
            found = over(starters)
            Huddle.objects.filter(pk=huddle.pk).update(starter=self.core)
            return found

        with mock.patch.object(
            huddles, "huddles_over_their_minutes", side_effect=then_another_starts_it
        ):
            huddle_repair.repair()
        self.assertTrue(self.open_huddles(self.chat).exists())
        Huddle.objects.filter(pk=huddle.pk).update(starter=self.user)
        huddle_repair.repair()
        self.assertFalse(self.open_huddles(self.chat).exists())

    @override_settings(HUDDLES_TOTAL_MONTHLY_MINUTES=0)
    def test_the_total_is_still_the_last_limit(self):
        answer = self.join(self.user).json()
        self.assertEqual(
            (answer["code"], "minutesOf" in answer), ("huddle_total_minutes_used", False)
        )

    def test_a_better_plan_counts_from_the_next_try(self):
        with plan_minutes(0, core=100, pro=200):
            self.spend(150)
            self.assert_mine_used(self.join(self.user))
            self.on_plan(self.user, "pro")
            self.assertEqual(self.join(self.user).status_code, 200)

    def test_a_paying_team_and_a_running_trial_give_minutes(self):
        self.assertEqual(huddles.minutes_of(self.user2.id), 0)
        TeamMaster.objects.filter(pk=self.team.pk).update(plan="core")
        cache.clear()
        self.assertEqual(huddles.minutes_of(self.user2.id), 100)
        TeamMaster.objects.filter(pk=self.team.pk).update(plan="free")
        CoreTrial.objects.create(user=self.user2, ends_at=timezone.now() + timedelta(days=1))
        cache.clear()
        self.assertEqual(huddles.minutes_of(self.user2.id), 100)
