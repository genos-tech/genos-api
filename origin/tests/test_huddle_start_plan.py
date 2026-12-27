"""Starting a huddle needs Core or higher; joining one does not (MIP-4071, Ken 2026-12-27)."""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from origin.models.chat.huddle_models import Huddle, HuddleParticipant
from origin.models.chat.unified_models import ChannelKind
from origin.models.common.trial_models import CoreTrial
from origin.search_engine import quota
from origin.services import huddles
from origin.tests.huddle_support import LIVE_URL, HuddleMixin
from origin.tests.test_base import BaseAPITestCase


def production(**free) -> dict:
    """The live tier table, which the suite's own settings loosen."""
    table = {name: dict(cfg) for name, cfg in settings.PRODUCTION_TIER_QUOTAS.items()}
    table["free"].update(free)
    return {**settings.SEARCH_ENGINE, "TIER_QUOTAS": table}


class HuddleStartPlanTests(HuddleMixin, BaseAPITestCase):
    """`self.user` is on Core, `self.user2` on Free."""

    def setUp(self):
        super().setUp()
        table = override_settings(SEARCH_ENGINE=production())
        table.enable()
        self.addCleanup(table.disable)
        self.on_plan(self.user, "core")

    def on_plan(self, person, tier):
        person.tier = tier
        person.save(update_fields=["tier"])
        cache.clear()

    def assert_refused(self, answer):
        self.assertEqual(answer.status_code, 403, answer.content)
        body = answer.json()
        # What the apps from before this rule read as "not in the plan".
        self.assertEqual((body["code"], body["monthlyMinutes"]), ("huddle_minutes_used", 0))
        self.assertEqual(body["needsPlan"], "core")

    def test_free_cannot_start(self):
        self.assert_refused(self.join(self.user2))
        self.assertFalse(Huddle.objects.exists())
        self.assertFalse(HuddleParticipant.objects.exists())
        self.create_room.assert_not_called()

    def test_every_paid_plan_can_start(self):
        for tier in ("core", "pro", "max", "enterprise"):
            with self.subTest(tier):
                self.on_plan(self.user2, tier)
                chat = self.make_chat(self.user2, self.user)
                self.assertEqual(self.join(self.user2, chat).status_code, 200)

    def test_a_paying_team_and_a_running_trial_can_start(self):
        self.team.plan = "core"
        self.team.save(update_fields=["plan"])
        cache.clear()
        self.assertEqual(self.join(self.user2).status_code, 200)
        self.team.plan = "free"
        self.team.save(update_fields=["plan"])
        cache.clear()
        self.assert_refused(self.join(self.user2))
        trial = CoreTrial.objects.create(
            user=self.user2, ends_at=timezone.now() + timedelta(days=1)
        )
        cache.clear()
        self.assertEqual(self.join(self.user2).status_code, 200)
        CoreTrial.objects.filter(pk=trial.pk).update(ends_at=timezone.now() - timedelta(days=1))
        cache.clear()
        self.assert_refused(self.join(self.user2))

    def test_free_joins_a_running_one(self):
        self.enter(self.user)
        self.assertEqual(self.join(self.user2).status_code, 200)

    def test_a_caller_who_is_not_in_yet_is_not_a_running_huddle(self):
        self.assertEqual(self.join(self.user).status_code, 200)
        self.assert_refused(self.join(self.user2))

    def test_free_stays_and_comes_back_while_somebody_is_in(self):
        third = self.make_user("third")
        chat = self.make_chat(self.user, self.user2, third)
        caller = self.enter(self.user, chat)
        self.enter(self.user2, chat)
        self.leave(caller)
        self.assertEqual(self.join(third, chat).status_code, 200)
        self.assertEqual(self.join(self.user2, chat).status_code, 200)

    def test_free_cannot_start_again_after_everybody_left(self):
        for kind in (ChannelKind.GM, ChannelKind.DM):
            with self.subTest(kind):
                chat = self.make_chat(self.user, self.user2, kind=kind)
                caller, receiver = self.enter(self.user, chat), self.enter(self.user2, chat)
                self.leave(caller)
                self.leave(receiver)
                HuddleParticipant.objects.update(left_at=timezone.now() - timedelta(seconds=61))
                before = Huddle.objects.count()
                self.assert_refused(self.join(self.user2, chat))
                self.assertEqual(Huddle.objects.count(), before)
                self.assertEqual(self.join(self.user, chat).status_code, 200)

    def test_a_break_that_took_everybody_out_lets_free_back_in_first(self):
        for kind in (ChannelKind.GM, ChannelKind.DM):
            with self.subTest(kind):
                chat = self.make_chat(self.user, self.user2, kind=kind)
                for row in [self.enter(self.user, chat), self.enter(self.user2, chat)]:
                    self.leave(row)
                HuddleParticipant.objects.update(left_at=timezone.now() - timedelta(seconds=5))
                self.assertEqual(self.join(self.user2, chat).status_code, 200)

    def test_free_cannot_reopen_a_call_they_were_last_alone_in(self):
        caller, receiver = self.enter(self.user), self.enter(self.user2)
        self.leave(caller)
        self.leave(receiver)
        rows = HuddleParticipant.objects
        rows.filter(pk=caller.pk).update(left_at=timezone.now() - timedelta(seconds=61))
        rows.filter(pk=receiver.pk).update(left_at=timezone.now() - timedelta(seconds=5))
        self.assert_refused(self.join(self.user2))

    def test_free_does_not_start_one_when_the_call_they_join_ends_meanwhile(self):
        running = self.enter(self.user).huddle

        def ends_it(name):
            huddles.end_huddle(running.pk, at=timezone.now())
            return self.room_sid

        self.create_room.side_effect = ends_it
        self.assert_refused(self.join(self.user2))
        self.assertEqual(Huddle.objects.count(), 1)
        self.assertFalse(HuddleParticipant.objects.filter(user=self.user2).exists())

    def test_one_running_in_another_chat_does_not_count(self):
        self.enter(self.user)
        other = self.make_chat(self.user, self.user2)
        self.assert_refused(self.join(self.user2, other))

    def test_the_plans_page_is_told_only_while_huddles_are_on(self):
        def shown():
            tiers = self.client.get("/api/v2/billing/plans/").json()["tiers"]
            return [tier["limits"].get("huddle_start_enabled") for tier in tiers]

        self.assertEqual(shown(), [False, True, True, True, True])
        with override_settings(HUDDLES_ENABLED=False):
            self.assertEqual(shown(), [None] * 5)

    def test_the_live_list_says_who_can_start(self):
        for person, can in ((self.user, True), (self.user2, False)):
            self.assertIs(self.as_user(person).get(LIVE_URL).json()["canStart"], can)


class TierCanStartHuddlesTests(SimpleTestCase):
    TIERS = ("free", "core", "pro", "max", "enterprise")

    def can(self):
        return [quota.tier_can_start_huddles(tier) for tier in self.TIERS]

    def test_core_and_up(self):
        with override_settings(SEARCH_ENGINE=production()):
            self.assertEqual(self.can(), [False, True, True, True, True])
            self.assertFalse(quota.tier_can_start_huddles("platinum"))

    def test_a_missing_or_malformed_value_is_the_plans_own_default(self):
        # `TIER_QUOTAS_JSON` replaces the whole table: one from before this key must not open Free.
        for bad in ({}, {"huddle_start_enabled": "yes"}, {"huddle_start_enabled": None}):
            table = {tier: dict(bad) for tier in self.TIERS}
            with override_settings(SEARCH_ENGINE={**settings.SEARCH_ENGINE, "TIER_QUOTAS": table}):
                self.assertEqual(self.can(), [False, True, True, True, True], bad)
