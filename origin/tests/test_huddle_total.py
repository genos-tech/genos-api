"""The monthly minutes of all teams together, minutes by plan, and the warning to the operator."""

from __future__ import annotations

import io
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from origin.models.chat.huddle_models import Huddle, HuddleUsage
from origin.models.common.ops_models import OpsAlert, OpsAlertKind
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.trial_models import CoreTrial
from origin.search_engine import quota
from origin.services import huddle_repair, huddles, livekit, ops_alerts, team_purge
from origin.tests.huddle_support import HuddleMixin
from origin.tests.test_base import BaseAPITestCase


class TotalBase(HuddleMixin, BaseAPITestCase):
    total = 1_000_000

    def setUp(self):
        super().setUp()
        mine = override_settings(HUDDLES_TOTAL_MONTHLY_MINUTES=self.total)
        mine.enable()
        self.addCleanup(mine.disable)
        self.other_team = self.make_team(self.make_user("elsewhere"))

    def spend(self, minutes, team=None, month=None):
        HuddleUsage.objects.update_or_create(
            team=team or self.other_team,
            month=month or huddles.month_start().date(),
            defaults={"seconds": int(minutes * 60)},
        )

    def repair(self):
        self.asked.clear()
        with self.captureOnCommitCallbacks(execute=True):
            return huddle_repair.repair()

    def ended(self, huddle):
        return Huddle.objects.get(pk=huddle.pk).ended_at is not None

    def running(self, team=None, name="p"):
        """A call of two people that LiveKit has open, since a moment ago."""
        people = (self.make_user(f"{name}1"), self.make_user(f"{name}2"))
        chat = self.make_chat(*people, team=team)
        now = int(timezone.now().timestamp())
        rows = [self.enter(p, chat, at=now) for p in people]
        self.runs(rows[0].huddle, *((r, f"PA_{r.pk}", now) for r in rows))
        return rows[0].huddle

    def refusal(self, answer):
        return answer.status_code, answer.json().get("code")


class TotalAtAJoinTests(TotalBase):
    total = 100
    USED = (403, "huddle_total_minutes_used")

    def test_a_team_that_has_minutes_left_is_refused_when_the_total_is_reached(self):
        self.spend(100)
        answer = self.join(self.user)
        self.assertEqual(self.refusal(answer), self.USED)
        self.assertEqual(set(answer.json()), {"error", "code"})
        self.assertEqual(Huddle.objects.count(), 0)
        self.create_room.assert_not_called()

    def test_just_below_it_everybody_gets_in(self):
        self.spend(99.9)
        self.assertEqual(self.join(self.user).status_code, 200)

    def test_the_teams_are_added_up(self):
        self.spend(60)
        self.spend(40, team=self.make_team(self.user, name="Third"))
        self.assertEqual(self.refusal(self.join(self.user)), self.USED)

    def test_the_time_of_calls_that_run_counts(self):
        an_hour_ago = timezone.now() - timedelta(hours=1)
        with mock.patch.object(huddles, "month_start", return_value=an_hour_ago):
            self.spend(90, month=an_hour_ago.date())
            huddle = self.running(self.other_team)
            self.assertEqual(self.join(self.user).status_code, 200)
            huddle.participants.update(connected_at=timezone.now() - timedelta(minutes=6))
            self.assertAlmostEqual(huddles.total_seconds_this_month(), 102 * 60, delta=5)
            self.assertEqual(self.refusal(self.join(self.user)), self.USED)

    def test_last_months_minutes_do_not_count(self):
        last = (huddles.month_start() - timedelta(days=1)).date().replace(day=1)
        self.spend(5000, month=last)
        self.assertEqual(self.join(self.user).status_code, 200)

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES=10)
    def test_a_team_without_minutes_left_hears_that_first(self):
        self.spend(100, team=self.team)
        self.assertEqual(self.refusal(self.join(self.user)), (403, "huddle_minutes_used"))

    @override_settings(HUDDLES_TOTAL_MONTHLY_MINUTES=0)
    def test_a_total_of_zero_lets_nobody_in(self):
        self.assertEqual(self.refusal(self.join(self.user)), self.USED)

    def test_it_is_one_query_however_many_teams(self):
        for _ in range(3):
            self.spend(1, team=self.make_team(self.user, name=f"T{_}"))
        self.running(self.other_team)
        with self.assertNumQueries(1):
            huddles.total_seconds_this_month()

    def test_nothing_used_is_zero(self):
        self.assertEqual(huddles.total_seconds_this_month(), 0)


class TotalEndsCallsTests(TotalBase):
    total = 100

    def test_clearly_over_it_the_calls_of_all_teams_end(self):
        calls = [self.running(self.team, "a"), self.running(self.other_team, "b")]
        self.spend(110)
        self.assertEqual(self.repair().ended, 2)
        for huddle in calls:
            self.assertTrue(self.ended(huddle))
            self.assertIn(("delete", huddle.room_name), self.asked)

    def test_between_the_total_and_the_end_a_call_goes_on(self):
        huddle = self.running()
        self.spend(109)
        self.repair()
        self.assertFalse(self.ended(huddle))
        self.assertEqual(self.asked, [])

    @override_settings(HUDDLES_END_CALLS_AT_PERCENT=150)
    def test_the_percentage_is_the_one_of_teams(self):
        huddle = self.running()
        self.spend(149)
        self.repair()
        self.assertFalse(self.ended(huddle))
        self.spend(150)
        self.repair()
        self.assertTrue(self.ended(huddle))


class TotalOutlivesTeamsTests(TotalBase):
    def purge(self, team):
        TeamMembers.objects.filter(team=team).update(is_deleted=True)
        TeamMaster.objects.filter(pk=team.pk).update(is_deleted=True)
        with mock.patch("origin.services.demo_seeder._delete_demo_team_search_chunks"):
            self.assertTrue(team_purge.purge_team(team.team_id).purged)

    def test_a_purged_team_leaves_its_minutes_of_this_month_in_the_total(self):
        self.spend(7)
        self.spend(5, team=self.team)
        third = self.make_team(self.make_user("third"), name="Third")
        self.spend(3, team=third)
        for team in (self.other_team, third):
            self.purge(team)
        self.assertEqual(huddles.total_seconds_this_month(), 15 * 60)
        # What is left names no team.
        kept = HuddleUsage.objects.get(team=None)
        self.assertEqual((kept.month, kept.seconds), (huddles.month_start().date(), 600))

    def test_its_earlier_months_go(self):
        last = (huddles.month_start() - timedelta(days=1)).date().replace(day=1)
        self.spend(7, month=last)
        self.purge(self.other_team)
        self.assertFalse(HuddleUsage.objects.exists())

    def test_a_closed_team_still_counts(self):
        self.spend(7)
        TeamMaster.objects.filter(pk=self.other_team.pk).update(is_deleted=True)
        self.assertEqual(huddles.total_seconds_this_month(), 7 * 60)


class MinutesByPlanTests(TotalBase):
    def set_plan(self, plan):
        TeamMaster.objects.filter(pk=self.team.pk).update(plan=plan)
        quota.invalidate_effective_tier([self.team.owner_id])

    def minutes(self) -> int:
        return huddles.minutes_of(TeamMaster.objects.get(pk=self.team.pk))

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES=30)
    def test_by_default_every_plan_has_the_same_and_no_plan_is_read(self):
        self.set_plan("max")
        team = TeamMaster.objects.get(pk=self.team.pk)
        with self.assertNumQueries(0):
            self.assertEqual(huddles.minutes_of(team), 30)

    @override_settings(
        HUDDLES_TEAM_MONTHLY_MINUTES=30,
        HUDDLES_TEAM_MONTHLY_MINUTES_BY_PLAN={"free": 10, "pro": 50},
    )
    def test_a_plan_with_its_own_number_and_one_without(self):
        for plan, minutes in (("free", 10), ("core", 30), ("pro", 50)):
            with self.subTest(plan):
                self.set_plan(plan)
                self.assertEqual(self.minutes(), minutes)

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES_BY_PLAN={"free": 10, "core": 20, "pro": 50})
    def test_the_owners_own_plan_and_trial_count_as_they_do_elsewhere(self):
        owner = self.team.owner
        CoreTrial.objects.create(user=owner, ends_at=timezone.now() + timedelta(days=3))
        self.set_plan("free")
        self.assertEqual(self.minutes(), 20)
        type(owner).objects.filter(pk=owner.pk).update(tier="pro")
        self.set_plan("free")
        self.assertEqual(self.minutes(), 50)

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES_BY_PLAN={"free": 10})
    def test_a_team_without_an_owner_has_its_own_plan(self):
        TeamMaster.objects.filter(pk=self.team.pk).update(owner=None)
        self.assertEqual(self.minutes(), 10)

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES_BY_PLAN={"free": 10})
    def test_a_join_is_refused_at_the_plans_number(self):
        self.spend(9.9, team=self.team)
        self.assertEqual(self.join(self.user).status_code, 200)
        self.spend(10, team=self.team)
        answer = self.join(self.user)
        self.assertEqual(self.refusal(answer), (403, "huddle_minutes_used"))
        self.assertEqual(answer.json()["monthlyMinutes"], 10)
        self.set_plan("core")
        self.assertEqual(self.join(self.user).status_code, 200)

    @override_settings(HUDDLES_TEAM_MONTHLY_MINUTES_BY_PLAN={"free": 0})
    def test_a_plan_can_have_none(self):
        answer = self.join(self.user)
        self.assertEqual(self.refusal(answer), (403, "huddle_minutes_used"))
        self.assertEqual(answer.json()["monthlyMinutes"], 0)
        self.assertEqual(answer.json()["error"], "This team's plan has no huddle minutes.")

    def test_running_calls_end_by_the_plans_number(self):
        mine, theirs = self.running(self.team, "a"), self.running(self.other_team, "b")
        TeamMaster.objects.filter(pk=self.other_team.pk).update(plan="core")
        for team in (self.team, self.other_team):
            self.spend(11, team=team)
        with override_settings(HUDDLES_TEAM_MONTHLY_MINUTES_BY_PLAN={"free": 10, "core": 20}):
            self.repair()
        self.assertTrue(self.ended(mine))
        self.assertFalse(self.ended(theirs))


class WarningTests(TotalBase):
    total = 1000

    def alerts(self):
        return OpsAlert.objects.filter(kind=OpsAlertKind.HUDDLE_MINUTES)

    def test_below_it_there_is_none(self):
        self.spend(799)
        self.repair()
        self.assertFalse(self.alerts().exists())

    def test_at_eighty_percent_there_is_one(self):
        self.spend(801)
        self.repair()
        alert = self.alerts().get()
        self.assertEqual(
            alert.summary,
            "Huddles have used 80% of this month's minutes of all teams (801 of 1,000)",
        )
        self.assertIsNone(alert.notified_at)

    def test_once_a_month_also_after_it_was_sent_and_closed(self):
        self.spend(850)
        for _ in range(2):
            self.repair()
        self.assertEqual(self.alerts().get().occurrences, 1)
        long_ago = timezone.now() - timedelta(days=2)
        self.alerts().update(notified_at=long_ago, last_seen_at=long_ago)
        ops_alerts.resolve_quiet()
        self.assertIsNotNone(self.alerts().get().resolved_at)
        self.spend(990)
        self.repair()
        self.assertEqual(self.alerts().count(), 1)

    def test_the_next_month_has_its_own(self):
        self.spend(850)
        self.repair()
        following = (huddles.month_start() + timedelta(days=32)).replace(day=1)
        with mock.patch.object(huddles, "month_start", return_value=following):
            self.repair()
            self.assertEqual(self.alerts().count(), 1)
            self.spend(850, month=following.date())
            self.repair()
        self.assertEqual(self.alerts().count(), 2)

    def test_a_new_total_has_its_own(self):
        self.spend(850)
        self.repair()
        with override_settings(HUDDLES_TOTAL_MONTHLY_MINUTES=2000):
            self.repair()
            self.assertEqual(self.alerts().count(), 1)
            self.spend(1700)
            self.repair()
        self.assertEqual(self.alerts().count(), 2)

    @override_settings(HUDDLES_WARN_AT_PERCENT=50)
    def test_the_percentage_is_a_setting(self):
        self.spend(500)
        self.repair()
        self.assertEqual(self.alerts().count(), 1)

    @override_settings(HUDDLES_TOTAL_MONTHLY_MINUTES=0)
    def test_a_total_of_zero_warns_of_nothing(self):
        self.repair()
        self.assertFalse(self.alerts().exists())

    def test_livekit_being_away_does_not_hold_it_up(self):
        self.spend(850)
        self.list_rooms.side_effect = livekit.LiveKitUnavailable
        with self.assertLogs("origin.services.huddle_repair", level="WARNING"):
            self.repair()
        self.assertEqual(self.alerts().count(), 1)

    @override_settings(HUDDLES_ENABLED=False)
    def test_with_huddles_off_nothing_is_counted(self):
        self.spend(850)
        self.repair()
        self.assertFalse(self.alerts().exists())
        self.list_rooms.assert_not_called()

    @override_settings(OPS_ALERT_EMAIL="ops@example.com", FRONTEND_BASE_URL="https://x.test")
    def test_the_alert_job_sends_it_once(self):
        self.spend(850)
        self.repair()
        with (
            mock.patch.object(ops_alerts, "check_crons", return_value=[]),
            mock.patch.object(ops_alerts, "check_opensearch_certs", return_value=[]),
            mock.patch.object(ops_alerts, "check_opensearch_capacity", return_value=[]),
            mock.patch("origin.services.email.send_templated_email") as send,
        ):
            for _ in range(2):
                call_command("ops_alert_tick", stdout=io.StringIO())
                self.repair()
        send.assert_called_once()
        self.assertEqual(
            send.call_args.kwargs["subject"],
            "[Genos alert] Huddles have used 85% of this month's minutes of all teams "
            "(850 of 1,000)",
        )
        facts = send.call_args.kwargs["context"]["alerts"][0]["facts"]
        self.assertEqual(facts, [("Threshold", "80"), ("Percent used", "85")])
