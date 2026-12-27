"""The monthly minutes of huddles, by who started them, and what ends a call that runs (MIP-3552)."""

from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

from django.db import connections, transaction
from django.test import override_settings
from django.utils import timezone

from origin.models.chat.huddle_models import (
    Huddle,
    HuddleParticipant,
    HuddleStarterUsage,
    HuddleUsage,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services import huddle_repair, huddles, livekit, retention, team_purge
from origin.services.account_deletion import delete_account
from origin.services.channel_delete import HARD, delete_group_chat
from origin.tests.huddle_support import NOW, HuddleMixin, moment, plan_minutes, webhook
from origin.tests.test_base import BaseAPITestCase
from origin.tests.transaction_support import CheapFlushTransactionTestCase


def at_utc(*parts) -> int:
    return int(datetime(*parts, tzinfo=dt_timezone.utc).timestamp())


class MinutesBase(HuddleMixin, BaseAPITestCase):
    def used(self, team=None) -> dict:
        """`{month: seconds}` of the team's finished time."""
        rows = HuddleUsage.objects.filter(team=team or self.team).order_by("month")
        return dict(rows.values_list("month", "seconds"))

    def total(self, starter=None) -> int:
        """This month's seconds of the calls the person started, also the running ones."""
        user_id = (starter or self.user).id
        return huddles.seconds_this_month([user_id])[user_id]

    def spend(self, minutes, starter=None):
        HuddleStarterUsage.objects.update_or_create(
            starter=starter or self.user,
            month=huddles.month_start().date(),
            defaults={"seconds": int(minutes * 60)},
        )

    def repair(self):
        self.asked.clear()
        self.push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            return huddle_repair.repair()

    def ended(self, huddle):
        return Huddle.objects.get(pk=huddle.pk).ended_at is not None


class CountedInItsMonthTests(MinutesBase):
    def stay(self, start, end):
        """One person, in from `start` to `end` (seconds)."""
        row = self.enter(self.user, at=start)
        self.leave(row, joined=start, at=end)
        return row

    def test_time_is_counted_when_somebody_leaves(self):
        row = self.stay(at_utc(2026, 5, 10), at_utc(2026, 5, 10, 1))
        self.assertEqual(self.used(), {date(2026, 5, 1): 3600})
        self.assertEqual(Huddle.objects.get(pk=row.huddle_id).participant_seconds, 3600)

    def test_a_connection_over_midnight_of_the_first_is_split(self):
        self.stay(at_utc(2026, 5, 31, 22), at_utc(2026, 6, 1, 3))
        self.assertEqual(self.used(), {date(2026, 5, 1): 2 * 3600, date(2026, 6, 1): 3 * 3600})

    def test_the_end_of_the_year_and_a_connection_over_three_months(self):
        self.stay(at_utc(2025, 12, 31), at_utc(2026, 2, 1, 1))
        self.assertEqual(
            self.used(),
            {
                date(2025, 12, 1): 86400,
                date(2026, 1, 1): 31 * 86400,
                date(2026, 2, 1): 3600,
            },
        )

    def test_a_call_that_began_last_month_counts_this_months_part(self):
        start = huddles.month_start()
        rows = [self.enter(p, at=int(start.timestamp()) - 3600) for p in (self.user, self.user2)]
        Huddle.objects.update(created_at=start - timedelta(hours=1))
        for row in rows:
            self.leave(row, joined=int(start.timestamp()) - 3600, at=int(start.timestamp()) + 600)
        self.assertEqual(self.total(), 1200)

    def test_every_way_out_counts_the_time(self):
        now = int(time.time())

        def moves_to_another_device(row):
            body = webhook("participant_joined", row.huddle, row, sid="PA_n", joined=now)
            self.post_hook(body)

        for name, out, spent in (
            ("leaves", lambda row: self.leave(row, at=NOW + 60), 60),
            ("moves", moves_to_another_device, now - NOW),
            ("the room closes", lambda row: self.finish(row.huddle, at=NOW + 90), 90),
            ("signed out", lambda row: huddles.after_sessions_ended(row.user_id), now - NOW),
            ("deleted", lambda row: huddles.put_out_everywhere(row.user_id), now - NOW),
        ):
            with self.subTest(name):
                HuddleUsage.objects.all().delete()
                row = self.enter(self.user2, self.make_chat(self.user, self.user2))
                with self.captureOnCommitCallbacks(execute=True):
                    out(row)
                self.assertAlmostEqual(sum(self.used().values()), spent, delta=5)
                # The call has the same sum as the month.
                self.assertEqual(
                    Huddle.objects.get(pk=row.huddle_id).participant_seconds,
                    sum(self.used().values()),
                )
                self.finish(row.huddle)

    def test_the_same_news_twice_counts_once(self):
        row = self.enter(self.user)
        for _ in range(2):
            self.leave(row)
        self.finish(row.huddle)
        self.assertEqual(sum(self.used().values()), 60)

    def test_a_failure_later_in_the_transaction_counts_nothing(self):
        row = self.enter(self.user)
        with self.assertRaises(RuntimeError), transaction.atomic():
            huddles.end_huddle(row.huddle_id, at=timezone.now())
            raise RuntimeError
        self.assertEqual(self.used(), {})

    def test_everybodys_time_is_the_starters_in_all_their_teams(self):
        with mock.patch.object(huddles, "month_start", return_value=huddles._first_of(moment(NOW))):
            rows = [self.enter(self.user), self.enter(self.user2)]
            for row in rows:
                self.leave(row, at=NOW + 60)
            other = self.make_chat(self.user, team=self.make_team(self.user))
            self.leave(self.enter(self.user, other), at=NOW + 15)
            self.leave(self.enter(self.user2, self.make_chat(self.user2)), at=NOW + 20)
            self.assertEqual((self.total(self.user), self.total(self.user2)), (135, 20))

    def test_teams_are_counted_apart(self):
        other = self.make_team(self.user)
        self.leave(self.enter(self.user))
        self.leave(self.enter(self.user, self.make_chat(self.user, team=other)), at=NOW + 15)
        self.assertEqual(
            (sum(self.used().values()), sum(self.used(other).values())),
            (60, 15),
        )

    def test_finished_and_running_time_of_many_people_is_one_query(self):
        now = int(time.time())
        with mock.patch.object(
            huddles, "month_start", return_value=timezone.now() - timedelta(days=1)
        ):
            # The month is a day long here: the first hour of a real one must not matter.
            self.spend(100 / 60)
            self.enter(self.user, at=now - 300)
            ids = [self.user.id, self.user2.id]
            with self.assertNumQueries(1):
                found = huddles.seconds_this_month(ids)
        self.assertAlmostEqual(found[self.user.id], 400, delta=5)
        self.assertEqual(found[self.user2.id], 0)


class OutlivesTests(MinutesBase):
    """The months' counts name no chat. The team's names no person and goes only with the team; the
    person's goes with the person."""

    def test_what_a_row_holds(self):
        self.assertEqual(
            {f.name for f in HuddleUsage._meta.get_fields()}, {"id", "team", "month", "seconds"}
        )
        self.assertEqual(
            {f.name for f in HuddleStarterUsage._meta.get_fields()},
            {"id", "starter", "month", "seconds"},
        )

    @plan_minutes(5)
    def test_deleting_a_chat_for_good_keeps_it(self):
        self.spend(5)
        row = self.enter_directly(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            delete_group_chat(self.chat, mode=HARD)
        self.assertFalse(Huddle.objects.filter(pk=row.huddle_id).exists())
        self.assertGreaterEqual(self.total(), 5 * 60)
        answer = self.join(self.user, self.make_chat(self.user, self.user2))
        self.assertEqual((answer.status_code, answer.json().get("minutesOf")), (403, "you"))

    def enter_directly(self, person):
        huddle = Huddle.objects.create(channel=self.chat, team=self.team)
        return HuddleParticipant.objects.create(huddle=huddle, user=person)

    def test_a_call_that_runs_when_its_chat_is_deleted_is_counted_and_closed(self):
        row = self.enter(self.user)
        self.asked.clear()
        with self.captureOnCommitCallbacks(execute=True):
            delete_group_chat(self.chat, mode=HARD)
        self.assertAlmostEqual(sum(self.used().values()), time.time() - NOW, delta=5)
        self.assertEqual(self.asked, [("delete", f"huddle-{row.huddle_id}")])
        self.assertEqual(self.push.call_args.args[0], "huddle.ended")

    def test_deleting_an_account_keeps_the_teams_and_takes_the_persons(self):
        row = self.enter(self.user2)
        self.finish(row.huddle, at=NOW + 60)
        self.assertEqual(Huddle.objects.get().starter_id, self.user2.id)
        delete_account(self.user2)
        self.assertEqual(sum(self.used().values()), 60)
        self.assertFalse(HuddleStarterUsage.objects.exists())
        self.assertIsNone(Huddle.objects.get().starter_id)

    def test_deleting_the_starters_account_while_the_call_runs_leaves_nothing_of_them(self):
        self.enter(self.user2)
        row = self.enter(self.user)
        delete_account(self.user2)
        self.finish(row.huddle, at=NOW + 60)
        self.assertIsNone(Huddle.objects.get().starter_id)
        self.assertFalse(HuddleStarterUsage.objects.exists())
        self.assertGreaterEqual(sum(self.used().values()), 60)

    def test_a_new_month_takes_everybodys_earlier_ones(self):
        HuddleStarterUsage.objects.create(starter=self.user, month=date(2026, 5, 1), seconds=9)
        HuddleStarterUsage.objects.create(starter=self.user2, month=date(2026, 5, 1), seconds=9)
        now = int(time.time())
        with self.captureOnCommitCallbacks(execute=True):
            self.leave(self.enter(self.user, at=now), joined=now, at=now + 60)
        self.assertEqual(
            list(HuddleStarterUsage.objects.values_list("starter", "month")),
            [(self.user.id, huddles.month_start().date())],
        )

    def test_the_retention_period_of_huddles_keeps_it(self):
        row = self.enter(self.user)
        self.finish(row.huddle, at=NOW + 60)
        before = self.used()
        Huddle.objects.update(ended_at=timezone.now() - timedelta(days=2))
        with mock.patch.dict("os.environ", {"RETENTION_HUDDLES_DAYS": "1"}):
            self.assertEqual(retention.run_policy(retention.BY_NAME["huddles"]).changed, 1)
        self.assertEqual(self.used(), before)

    def test_purging_a_closed_team_takes_it(self):
        owner = self.make_user("lonely")
        team = self.make_team(owner)
        self.enter(owner, self.make_chat(owner, self.user2, team=team))
        HuddleUsage.objects.create(team=team, month=date(2026, 5, 1), seconds=9)
        TeamMembers.objects.filter(team=team).update(is_deleted=True)
        TeamMaster.objects.filter(pk=team.pk).update(is_deleted=True)
        with mock.patch("origin.services.demo_seeder._delete_demo_team_search_chunks"):
            self.assertTrue(team_purge.purge_team(team.team_id).purged)
        self.assertEqual(self.used(team), {})


class EndOfACallTests(MinutesBase):
    def running(self, *, hours=0.0, team=None, people=None):
        """A call of two people that LiveKit has open, since `hours` ago."""
        since = int(time.time() - hours * 3600)
        people = people or (self.user, self.user2)
        chat = self.make_chat(*people, team=team)
        rows = [self.enter(p, chat, at=since) for p in people]
        self.runs(rows[0].huddle, *((r, f"PA_{r.pk}", since) for r in rows))
        return rows[0].huddle

    def assert_ended(self, huddle):
        self.assertTrue(self.ended(huddle))
        self.assertIn(("delete", huddle.room_name), self.asked)
        self.assertFalse(HuddleParticipant.objects.filter(huddle=huddle, present=True).exists())

    def test_a_call_ends_after_its_longest_time_also_with_several_people_in_it(self):
        huddle = self.running(hours=12.01)
        self.assertEqual(self.repair().ended, 1)
        self.assert_ended(huddle)
        self.assertEqual(self.push.call_args.args[0], "huddle.ended")
        self.assertAlmostEqual(sum(self.used().values()), 2 * 12.01 * 3600, delta=10)

    def test_before_that_it_goes_on(self):
        huddle = self.running(hours=11.9)
        self.repair()
        self.assertFalse(self.ended(huddle))
        self.assertEqual(self.asked, [])

    @override_settings(HUDDLES_MAX_CALL_HOURS=1)
    def test_the_longest_time_is_a_setting(self):
        huddle = self.running(hours=1.01)
        self.repair()
        self.assert_ended(huddle)

    def test_people_who_come_and_go_do_not_make_it_longer(self):
        huddle = self.running(hours=12.01)
        row = huddle.participants.get(user=self.user)
        now = int(time.time())
        self.post_hook(webhook("participant_joined", huddle, row, sid="PA_new", joined=now))
        self.repair()
        self.assert_ended(huddle)

    @plan_minutes(100)
    def test_who_is_over_their_minutes_has_all_their_calls_ended_and_nobody_elses(self):
        other_team = self.make_team(self.user)
        mine = [self.running(), self.running(team=other_team)]
        people = (self.make_user("p1"), self.user2)
        theirs = self.running(people=people)
        nobodys = self.running(people=(self.make_user("p2"), self.make_user("p3")))
        Huddle.objects.filter(pk=nobodys.pk).update(starter=None)
        self.spend(110)
        self.assertEqual(self.repair().ended, 2)
        for huddle in mine:
            self.assert_ended(huddle)
        self.assertFalse(self.ended(theirs))
        self.assertFalse(self.ended(nobodys))

    @plan_minutes(100)
    def test_between_the_limit_and_the_end_nobody_new_gets_in_and_a_call_goes_on(self):
        huddle = self.running()
        self.spend(109)
        self.repair()
        self.assertFalse(self.ended(huddle))
        for person, whose in ((self.user, "you"), (self.user2, "starter")):
            self.assertEqual(self.join(person, huddle.channel).json()["minutesOf"], whose)

    @plan_minutes(100)
    @override_settings(HUDDLES_END_CALLS_AT_PERCENT=150)
    def test_the_percentage_is_a_setting(self):
        huddle = self.running()
        self.spend(149)
        self.repair()
        self.assertFalse(self.ended(huddle))
        self.spend(150)
        self.repair()
        self.assert_ended(huddle)

    @plan_minutes(100)
    def test_the_call_itself_can_reach_it(self):
        day_ago = timezone.now() - timedelta(days=1)
        with mock.patch.object(huddles, "month_start", return_value=day_ago):
            short, long = self.running(hours=0.9), None
            self.repair()
            self.assertFalse(self.ended(short))
            self.finish(short, at=int(time.time()))
            HuddleStarterUsage.objects.all().delete()
            long = self.running(hours=0.95)
            self.repair()
        self.assert_ended(long)

    @plan_minutes(0)
    def test_a_call_whose_starter_has_no_plan_for_it_any_more_ends(self):
        with plan_minutes(5):
            huddle = self.running()
        self.repair()
        self.assert_ended(huddle)

    @plan_minutes(None)
    def test_a_plan_can_be_without_a_limit(self):
        huddle = self.running()
        self.spend(999_999)
        self.repair()
        self.assertFalse(self.ended(huddle))
        self.assertEqual(self.join(self.user2, huddle.channel).status_code, 200)

    def test_a_room_livekit_did_not_close_is_closed_in_the_next_pass(self):
        huddle = self.running(hours=13)
        working = self.delete_room.side_effect
        self.delete_room.side_effect = livekit.LiveKitUnavailable
        with self.assertLogs("origin.services.huddle_repair", level="WARNING"):
            self.repair()
        self.assertTrue(self.ended(huddle))
        self.delete_room.side_effect = working
        self.repair()
        self.assertEqual(self.asked, [("delete", huddle.room_name)])


class OneCallAtATimeTests(MinutesBase):
    def come_in(self, person, chat, *, at, sid=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.enter(person, chat, at=at, sid=sid)

    def setUp(self):
        super().setUp()
        self.other_chat = self.make_chat(self.user, self.user2)

    def in_now(self, person) -> list:
        rows = HuddleParticipant.objects.filter(user=person, present=True)
        return [row.huddle.channel_id for row in rows]

    def test_coming_into_a_second_call_takes_the_person_out_of_the_first(self):
        first = self.come_in(self.user, self.chat, at=NOW)
        stays = self.come_in(self.user2, self.chat, at=NOW)
        self.come_in(self.user, self.other_chat, at=NOW + 60)
        self.assertEqual(self.in_now(self.user), [self.other_chat.id])
        self.assertEqual(self.asked, [("remove", first.huddle.room_name, str(first.pk))])
        self.assertEqual(self.in_now(self.user2), [self.chat.id])
        told = [c.args for c in self.push.call_args_list if c.args[1].pk == first.huddle_id]
        self.assertEqual([p["id"] for p in told[-1][2]], [str(stays.pk)])

    def test_asking_to_join_is_not_coming_in(self):
        self.come_in(self.user, self.chat, at=NOW)
        with self.captureOnCommitCallbacks(execute=True):
            self.join(self.user, self.other_chat)
        self.assertEqual(self.in_now(self.user), [self.chat.id])
        self.assertEqual(self.asked, [])

    def test_a_call_of_another_team_counts_too(self):
        chat = self.make_chat(self.user, self.user2, team=self.make_team(self.user))
        self.come_in(self.user, self.chat, at=NOW)
        self.come_in(self.user, chat, at=NOW + 60)
        self.assertEqual(self.in_now(self.user), [chat.id])

    def test_the_newest_stays_whatever_is_told_first(self):
        self.come_in(self.user, self.other_chat, at=NOW + 60)
        late = self.come_in(self.user, self.chat, at=NOW)
        self.assertEqual(self.in_now(self.user), [self.other_chat.id])
        self.assertEqual([a[:2] for a in self.asked], [("remove", late.huddle.room_name)])

    def test_a_reconnection_in_the_same_call_removes_nobody(self):
        self.come_in(self.user, self.chat, at=NOW)
        self.come_in(self.user, self.chat, at=NOW + 60, sid="PA_again")
        self.assertEqual(self.in_now(self.user), [self.chat.id])
        self.assertEqual(self.asked, [])

    def test_the_check_puts_right_what_was_missed(self):
        now = int(time.time())  # not `NOW`: one person alone for ten minutes ends a huddle
        first = self.enter(self.user, self.chat, at=now - 60)
        # Nothing runs after the commit here, as if the process had stopped.
        second = self.enter(self.user, self.other_chat, at=now - 30)
        self.assertEqual(len(self.in_now(self.user)), 2)
        for row, since in ((first, now - 60), (second, now - 30)):
            self.runs(row.huddle, (row, f"PA_{row.pk}", since))
        self.repair()
        self.assertEqual(self.in_now(self.user), [self.other_chat.id])
        self.assertIn(("remove", first.huddle.room_name, str(first.pk)), self.asked)

    def test_what_it_costs_somebody_in_one_call(self):
        self.come_in(self.user, self.chat, at=NOW)
        with self.assertNumQueries(1):
            huddles.keep_newest_call(self.user.id)


class SeveralAtOnceTests(HuddleMixin, CheapFlushTransactionTestCase):
    """Real commits on several connections: huddles of one team share the row of its month."""

    get_access_token = BaseAPITestCase.get_access_token

    def setUp(self):
        self.user, self.user2 = self.make_user("first"), self.make_user("second")
        self.team = self.make_team(self.user, "T")
        super().setUp()
        self.start = timezone.now() - timedelta(seconds=100)

    def calls(self, count) -> list:
        """`count` open huddles, each with one person who is in all of them."""
        out = []
        for _ in range(count):
            huddle = Huddle.objects.create(
                channel=self.make_chat(self.user), team=self.team, started_at=self.start
            )
            HuddleParticipant.objects.create(
                huddle=huddle,
                user=self.user,
                present=True,
                joined_at=self.start,
                connected_at=self.start,
                connection_sid="PA",
            )
            out.append(huddle.pk)
        return sorted(out)

    def at_once(self, *jobs):
        errors = []

        def run(job):
            try:
                job()
            except Exception as exc:  # noqa: BLE001 - reported by the test
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run, args=(job,)) for job in jobs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])

    def test_all_seconds_of_the_first_minute_of_a_month_are_added_up(self):
        until = self.start + timedelta(seconds=40)
        self.at_once(
            *(lambda pk=pk: huddles.end_huddle(pk, at=until) for pk in self.calls(6)),
        )
        self.assertEqual(sum(HuddleUsage.objects.values_list("seconds", flat=True)), 240)

    def test_taking_somebody_out_of_all_and_the_end_of_one_do_not_wait_for_each_other(self):
        _first, second = self.calls(2)
        added, real = threading.Event(), huddles._save_spent

        def slowly(spent):
            real(spent)
            added.set()
            time.sleep(0.4)  # the other one is under way now

        def end_the_second():
            added.wait(10)
            huddles.end_huddle(second, at=timezone.now())

        with mock.patch.object(huddles, "_save_spent", side_effect=slowly):
            self.at_once(lambda: huddles.put_out_everywhere(self.user.pk), end_the_second)
        self.assertFalse(HuddleParticipant.objects.filter(present=True).exists())
        self.assertAlmostEqual(
            sum(HuddleUsage.objects.values_list("seconds", flat=True)), 200, delta=5
        )
