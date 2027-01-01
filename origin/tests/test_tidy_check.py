"""The weekly tidy report (MIP-4097): what each rule finds and leaves alone, who sees what, what an
answer changes, and that nothing of it is there while the switch is off.
"""

from __future__ import annotations

import json
import tracemalloc
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext, override_settings
from rest_framework.test import APIClient

from origin.models.common.inbox_models import InboxItems
from origin.models.project.prj_models import ProjectMaster, ProjectStatus
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.repeat_models import TaskRepeat
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.models.task.tidy_models import TaskNotSame
from origin.services import (
    project_tidy,
    report_words,
    schedule_defaults,
    schedule_delivery,
    schedules,
    tidy_meaning,
    tidy_pairs,
)
from origin.services.schedule_jobs import (
    EMOJI,
    JOBS,
    SHARED_KEY,
    TIDY_GROUPS,
    TIDY_RULES,
)
from origin.services.schedule_jobs.tidy_check import PER_GROUP
from origin.services.schedule_text import job_catalog
from origin.services.task_duplicates import find_same_work, same_work, title_key
from origin.tests.test_schedule_jobs import JobBase


@override_settings(TIDY_REPORT_ENABLED=True, TIDY_MEANING_MIN_SCORE=0)
class TidyBase(JobBase):
    def setUp(self):
        super().setUp()
        self.pid = self.project.project_id

    def touch(self, task, **ago):
        """Nothing happened on the task since `ago`."""
        at = self.now - timedelta(**ago)
        TaskMaster.objects.filter(pk=task.pk).update(ts_updated_at=at, last_progress_at=None)

    def milestone(self, title, *, project=None, status="Open", due_date=None):
        """A milestone and its backing task, as the app keeps them."""
        project = project or self.project
        stone = MilestoneMaster.objects.create(
            team=self.team, project=project, reporter=self.user, title=title, status=status
        )
        backing = self.make_task(
            title, project=project, is_milestone=True, status=status, due_date=due_date
        )
        TaskMaster.objects.filter(pk=backing.pk).update(milestone=stone)
        MilestoneMaster.objects.filter(pk=stone.pk).update(task=backing)
        backing.refresh_from_db()
        return stone, backing

    def found(self, *projects):
        """`{(rule, code, task title)}`; `no_place` is left out unless a test is about it."""
        check = project_tidy.check(
            projects or [self.pid],
            str(self.team.team_id),
            today=self.local_today(),
            now=self.now,
        )
        self.last = check
        return {(f.rule, f.code, f.task.title) for f in check.findings if f.rule != "no_place"}

    def run_tidy(self, **params):
        return self.run_job("tidy_check", **params)

    def rows(self, report):
        return [i for s in report["sections"] for i in s["items"]]


class TestSameWork(TidyBase):
    def test_two_open_tasks_that_say_the_same_are_one_finding_about_the_newer(self):
        old = self.make_task("Fix the login page on Safari")
        new = self.make_task("Login page fix for Safari")
        self.assertEqual(self.found(), {("same", "same", new.title)})
        self.assertEqual(self.last.findings[0].other.task_id, old.task_id)

    def test_tasks_that_only_share_words_are_not_the_same_work(self):
        self.make_task("Fix the login page on Safari")
        self.make_task("Write the manual for the login page")
        self.make_task("Prices for 2026 on the web page")
        self.make_task("Prices for 2027 on the web page")
        self.assertEqual(self.found(), set())

    def test_two_tasks_of_which_one_waits_for_the_other_are_not_the_same_work(self):
        # Also the other way round, and through a task that says something else (MIP-4265).
        for chain in ((0, 1), (1, 0), (0, 2, 1), (1, 2, 0)):
            with self.subTest(chain=chain):
                TaskMaster.objects.filter(project=self.project).update(is_deleted=True)
                tasks = [
                    self.make_task("Final copy for the home page"),
                    self.make_task("Lay out the home page with the final copy"),
                    self.make_task("Legal read"),
                ]
                for first, then in zip(chain, chain[1:]):
                    TaskDependency.objects.create(
                        blocker_task=tasks[first], blocked_task=tasks[then]
                    )
                self.assertNotIn("same", {rule for rule, _code, _title in self.found()})

    def test_a_blocker_link_to_a_third_task_hides_no_duplicate(self):
        old = self.make_task("Fix the login page on Safari")
        new = self.make_task("Login page fix for Safari")
        third = self.make_task("Legal read")
        for task in (old, new):
            TaskDependency.objects.create(blocker_task=third, blocked_task=task)
        self.assertIn(("same", "same", new.title), self.found())

    def test_a_closed_task_that_was_waited_for_is_not_the_same_work(self):
        open_one = self.make_task("Fix the login page on Safari")
        done = self.make_task("Login page fix for Safari", status="Closed")
        self.activity(done, self.user, "status_changed", "WIP", "Closed", at=self.ago(days=3))
        TaskDependency.objects.create(blocker_task=done, blocked_task=open_one)
        self.assertEqual(self.found(), set())

    def test_one_closed_lately_counts_and_the_open_one_is_what_can_be_tidied(self):
        open_one = self.make_task("Fix the login page on Safari")
        done = self.make_task("Login page fix for Safari", status="Closed")
        self.activity(done, self.user, "status_changed", "WIP", "Closed", at=self.ago(days=3))
        self.assertEqual(self.found(), {("same", "same_closed", open_one.title)})

    def test_the_one_kept_when_a_duplicate_is_closed_is_left_alone(self):
        kept = self.make_task("Fix the login page on Safari")
        done = self.make_task("Login page fix for Safari", status="Closed")
        self.activity(done, self.user, "status_changed", "WIP", "Closed", at=self.ago(days=3))
        TaskMaster.objects.filter(pk=kept.pk).update(ts_created_at=self.ago(days=20))
        self.assertEqual(self.found(), set())

    def test_the_dates_of_one_repeating_task_are_not_the_same_work(self):
        repeat = TaskRepeat.objects.create(
            project=self.project, owner=self.user, frequency="weekly", time_zone="Asia/Tokyo"
        )
        for _ in range(3):
            self.make_task("Send the weekly numbers to the board", repeat=repeat)
        self.assertEqual(self.found(), set())

    def test_thousands_of_titles_of_one_pattern_are_not_all_compared(self):
        same = {n: title_key("Review the customer invoice") for n in range(3000)}
        numbered = {n: title_key(f"Review customer invoice {n}") for n in range(3000)}
        self.assertLess(len(list(project_tidy._candidate_pairs(same))), 5 * 3000)
        self.assertEqual(list(project_tidy._candidate_pairs(numbered)), [])

    def test_one_closed_long_ago_or_two_closed_ones_are_left_alone(self):
        self.make_task("Fix the login page on Safari")
        done = self.make_task("Login page fix for Safari", status="Closed")
        self.activity(done, self.user, "status_changed", "WIP", "Closed", at=self.ago(days=45))
        self.assertEqual(self.found(), set())

    def test_a_task_and_what_is_above_it_may_share_a_title(self):
        parent = self.make_task("Fix the login page on Safari")
        self.make_task("Fix the login page on Safari", parent_task_id=parent.task_id)
        stone, _ = self.milestone("Move the shop to the new servers")
        self.make_task("Move the shop to the new servers", milestone=stone)
        self.assertEqual(self.found(), set())

    def test_two_milestones_are_never_listed_there_is_nothing_to_press(self):
        self.milestone("Move the shop to the new servers")
        self.milestone("Move the shop to new servers")
        self.assertEqual(self.found(), set())

    def test_a_release_or_a_day_at_the_end_is_not_a_place_in_a_series(self):
        for one, other in [
            ("Fix the login screen crash on iOS 17", "Fix the login screen crash on iOS"),
            ("Support the signup page on Windows 11", "Support the signup page on Windows"),
            ("Send the board the weekly numbers Jan 5", "Send the board the weekly numbers"),
        ]:
            with self.subTest(one=one):
                self.assertTrue(same_work(title_key(one), title_key(other)))

    def test_a_numbered_follow_up_is_not_the_work_before_it(self):
        for first, later in (
            ("Release follow-ups for the shop", "Release follow-ups for the shop 3"),
            ("Move the shop to the new servers", "Move the shop to the new servers, phase 2"),
            ("Move the shop to the new servers (1)", "Move the shop to the new servers (2)"),
            ("決済画面のリリース後の対応", "決済画面のリリース後の対応2"),
            ("決済画面の移行", "決済画面の移行 第2弾"),
        ):
            with self.subTest(later=later):
                self.assertFalse(same_work(title_key(first), title_key(later)))
        self.make_task("Release follow-ups for the shop")
        self.make_task("Release follow-ups for the shop 3")
        self.assertEqual(self.found(), set())

    def test_the_same_work_said_in_other_words_still_matches(self):
        for one, two in (
            ("Release follow-ups for the shop 3", "Follow-ups for the shop release 3"),
            ("Move the shop to new servers, phase 2", "Phase 2: move the shop to new servers"),
            ("Move the shop to new servers, phase 1", "Move the shop to new servers"),
            ("Support iOS 26 in the shop app", "Shop app: support iOS 26"),
            ("Upgrade the shop to React 19", "Upgrade the shop app to React 19"),
        ):
            with self.subTest(two=two):
                self.assertTrue(same_work(title_key(one), title_key(two)))

    def test_the_title_hint_and_create_task_do_not_offer_the_one_before_either(self):
        self.make_task("Release follow-ups for the shop")
        second = self.make_task("Shop release follow-ups 2")
        (found,) = find_same_work(
            project_id=self.pid,
            team_id=str(self.team.team_id),
            titles=["Release follow-ups for the shop 2"],
            per_title=5,
        )
        self.assertEqual([match["task_id"] for match in found], [second.task_id])

    def test_short_steps_of_different_parents_are_not_the_same_work(self):
        for name in ("Invoices", "Calendar"):
            parent = self.make_task(name)
            self.make_task("Write the tests", parent_task_id=parent.task_id)
        self.assertEqual(self.found(), set())

    def test_tasks_of_two_projects_are_never_a_pair(self):
        other = ProjectMaster.objects.create(
            team=self.team,
            project_name="Other",
            code="OTH",
            owner=self.user,
            project_system_user=self.user,
        )
        self.make_task("Fix the login page on Safari")
        self.make_task("Fix the login page on Safari", project=other)
        self.assertEqual(self.found(self.pid, other.project_id), set())

    def test_not_the_same_is_remembered_whichever_way_round(self):
        a = self.make_task("Fix the login page on Safari")
        b = self.make_task("Login page fix for Safari")
        tidy_pairs.say_not_same(self.user.id, b.task_id, a.task_id)
        self.assertEqual(self.found(), set())
        tidy_pairs.take_back(self.user.id, a.task_id, b.task_id)
        self.assertEqual(len(self.found()), 1)


class TestMeaning(TidyBase):
    """The second lane: the values the search index stores. Nothing is embedded."""

    def index(self, values):
        def mget(index, body, params):
            ids = [int(i.split(":")[1]) for i in body["ids"]]
            return {
                "docs": [{"_source": {"embedding": values[i]}} if i in values else {} for i in ids]
            }

        client = mock.Mock()
        client.mget.side_effect = mget
        return mock.patch.object(tidy_meaning, "get_client", return_value=client)

    def test_like_values_make_a_pair_only_when_a_limit_is_set(self):
        a = self.make_task("Customers stuck at the password page")
        b = self.make_task("Login broken for shop users")
        c = self.make_task("Order new chairs")
        values = {a.task_id: [1.0, 0.0], b.task_id: [2.0, 0.1], c.task_id: [0.0, 1.0]}
        with self.index(values) as client:
            self.assertEqual(self.found(), set())
            client.assert_not_called()
            with override_settings(TIDY_MEANING_MIN_SCORE=0.95):
                self.assertEqual(self.found(), {("same", "same", b.title)})

    def test_like_values_do_not_join_two_titles_that_say_two_jobs(self):
        a = self.make_task("Release 1.4 checklist for the shop")
        b = self.make_task("Release 1.5 checklist for the shop")
        with (
            self.index({a.task_id: [1.0, 0.0], b.task_id: [1.0, 0.01]}),
            override_settings(TIDY_MEANING_MIN_SCORE=0.95),
        ):
            self.assertEqual(self.found(), set())

    def test_search_being_down_leaves_what_the_words_find(self):
        self.make_task("Fix the login page on Safari")
        self.make_task("Login page fix for Safari")
        with (
            override_settings(TIDY_MEANING_MIN_SCORE=0.95),
            mock.patch.object(tidy_meaning, "get_client", side_effect=OSError),
            self.assertLogs("origin.services.tidy_meaning", "WARNING"),
        ):
            self.assertEqual(len(self.found()), 1)

    def test_the_measuring_command_counts_and_writes_nothing(self):
        a = self.make_task("Customers stuck at the password page")
        b = self.make_task("Login broken for shop users")
        out = StringIO()
        with self.index({a.task_id: [1.0, 0.0], b.task_id: [1.0, 0.3]}):
            call_command("measure_tidy_pairs", project=self.pid, stdout=out)
        self.assertIn("words only: 0 pairs", out.getvalue())
        self.assertIn("meaning >= 0.95: 1 pairs, 1 not seen above", out.getvalue())
        self.assertNotIn("Customers", out.getvalue())


class TestStatus(TidyBase):
    def test_open_under_a_finished_parent_or_milestone(self):
        parent = self.make_task("Old plan", status="Closed")
        self.make_task("Left behind", parent_task_id=parent.task_id, status="WIP")
        stone, _ = self.milestone("Old stone", status="Closed")
        self.make_task("Forgotten", milestone=stone)
        self.assertEqual(
            self.found(),
            {
                ("status", "under_finished", "Left behind"),
                ("status", "under_finished", "Forgotten"),
            },
        )

    def test_blocked_by_nothing_open(self):
        done = self.make_task("Got the key", status="Closed")
        stuck = self.make_task("Call the API", status="Blocked")
        TaskDependency.objects.create(blocker_task=done, blocked_task=stuck, team=self.team)
        TaskMaster.objects.filter(pk=stuck.pk).update(status="Blocked")
        self.assertEqual(self.found(), {("status", "nothing_blocks", "Call the API")})

    def test_blocked_by_an_open_task_is_right_and_open_is_not(self):
        key = self.make_task("Get the key")
        right = self.make_task("Call the API", status="Blocked")
        wrong = self.make_task("Show the answer")
        for task in (right, wrong):
            TaskDependency.objects.create(blocker_task=key, blocked_task=task, team=self.team)
        TaskMaster.objects.filter(pk=wrong.pk).update(status="Open")
        self.assertEqual(self.found(), {("status", "still_waits", "Show the answer")})

    def test_a_blocker_of_another_project_is_a_reason_and_is_never_named(self):
        other = ProjectMaster.objects.create(
            team=self.team,
            project_name="Closed shop",
            code="CLS",
            owner=self.user2,
            project_system_user=self.user2,
        )
        secret = self.make_task("Secret work", project=other)
        for title, status in (("Waits rightly", "Blocked"), ("Waits as open", "Open")):
            task = self.make_task(title)
            TaskDependency.objects.create(blocker_task=secret, blocked_task=task, team=self.team)
            TaskMaster.objects.filter(pk=task.pk).update(status=status)
        self.assertEqual(self.found(), set())
        self.assertNotIn("Secret", json.dumps(self.run_tidy(), default=str))

    def test_a_parent_whose_tasks_are_all_finished_for_a_week(self):
        parent = self.make_task("Ship the page")
        for name in ("One", "Two"):
            self.make_task(name, parent_task_id=parent.task_id, status="Closed")
        self.touch(parent, days=3)
        self.assertEqual(self.found(), set())
        self.touch(parent, days=8)
        self.assertEqual(self.found(), {("status", "all_done", "Ship the page")})
        # A sub-task moved to another project keeps its parent.
        away = ProjectMaster.objects.create(
            team=self.team,
            project_name="Away",
            code="AWY",
            owner=self.user2,
            project_system_user=self.user2,
        )
        three = self.make_task("Three", parent_task_id=parent.task_id, project=away)
        self.assertEqual(self.found(), set())
        TaskMaster.objects.filter(pk=three.pk).update(status="Closed")
        self.assertEqual(len(self.found()), 1)


class TestDates(TidyBase):
    def test_due_before_it_starts_after_its_milestone_or_before_its_blocker(self):
        today = self.local_today()
        day = lambda n: today + timedelta(days=n)  # noqa: E731
        self.make_task("Backwards", start_date=day(9), due_date=day(5))
        stone, _ = self.milestone("Beta", due_date=day(10))
        self.make_task("Too late", milestone=stone, due_date=day(12))
        self.make_task("In time", milestone=stone, due_date=day(10))
        key = self.make_task("Get the key", due_date=day(20))
        waits = self.make_task("Call the API", status="Blocked", due_date=day(15))
        TaskDependency.objects.create(blocker_task=key, blocked_task=waits, team=self.team)
        self.assertEqual(
            self.found(),
            {
                ("dates", "due_before_start", "Backwards"),
                ("dates", "due_after_milestone", "Too late"),
                ("dates", "due_before_blocker", "Call the API"),
            },
        )

    def test_overdue_alone_is_for_the_other_reports(self):
        self.make_task("Late", due_date=self.local_today() - timedelta(days=3))
        self.assertEqual(self.found(), set())


class TestQuiet(TidyBase):
    def test_two_weeks_in_progress_a_month_otherwise(self):
        for title, status, days in (
            ("Stalled work", "WIP", 14),
            ("Fresh work", "WIP", 13),
            ("Forgotten idea", "Open", 30),
            ("Recent idea", "Open", 29),
            ("Waiting answer", "Pending", 31),
        ):
            self.touch(self.make_task(title, status=status), days=days, minutes=1)
        self.assertEqual(
            {f[2] for f in self.found()}, {"Stalled work", "Forgotten idea", "Waiting answer"}
        )

    def test_a_comment_counts_and_a_task_that_starts_later_is_not_quiet(self):
        talked = self.make_task("Talked about", status="WIP")
        self.touch(talked, days=40)
        TaskMaster.objects.filter(pk=talked.pk).update(last_progress_at=self.ago(days=2))
        later = self.make_task("Next year", start_date=self.local_today() + timedelta(days=9))
        self.touch(later, days=60)
        self.assertEqual(self.found(), set())


class TestNoPlace(TidyBase):
    def loose(self):
        self.found()
        return {f.task.title for f in self.last.findings if f.rule == "no_place"}

    def test_only_in_a_project_that_gives_a_third_of_its_tasks_a_place(self):
        TaskMaster.objects.all().delete()  # the base makes one of its own
        parent = self.make_task("Website")
        self.make_task("Alpha step", parent_task_id=parent.task_id)
        self.make_task("Loose end")
        self.make_task("Stray thought")
        self.assertEqual(self.loose(), {"Loose end", "Stray thought"})
        for name in ("Another orphan", "Fifth wheel", "Lone wolf"):
            self.make_task(name)
        self.assertEqual(self.loose(), set())


class TestTheReport(TidyBase):
    def test_it_says_how_many_and_asks_one_question_a_section(self):
        today = self.local_today()
        old = self.make_task("Fix the login page on Safari")
        twin = self.make_task("Login page fix for Safari")
        self.make_task("Backwards", start_date=today + timedelta(9), due_date=today)
        for n in range(2):
            self.touch(self.make_task(f"Silence {'ab'[n]}", status="WIP"), days=20 + n)
        quiet = self.make_task("Forgotten idea", status="Pending")
        self.touch(quiet, days=146)
        self.make_task("Stuck", status="Blocked")

        report = self.run_tidy(project_id=self.pid)

        self.assertEqual(report["title"], f"Tidy check: {self.project.project_name}")
        self.assertEqual(report["summary"], "6 things to decide. Start anywhere; the rest waits.")
        self.assertFalse(report["quiet"])
        self.assertNotIn("stats", report)
        self.assertEqual(
            [(s["key"], s["heading"], s["total"]) for s in report["sections"]],
            [
                (
                    "tidy_q_still_needed",
                    "Nothing has happened for a long time. Still needed?",
                    1,
                ),
                ("tidy_q_in_progress", "Marked in progress, but quiet. Is someone still on it?", 2),
                (
                    "tidy_q_nothing_blocks",
                    "Marked Blocked, but nothing blocks them. Can they start?",
                    1,
                ),
                ("tidy_q_dates", "These dates cannot both be true. Which one moves?", 1),
                ("tidy_q_same", "Same work twice?", 1),
            ],
        )
        self.assertEqual(
            self.row(report, self.task_link(quiet))["detail"], "No change for 146 days"
        )
        same = self.row(report, self.task_link(twin))
        self.assertEqual(
            same["other"],
            {
                "task_id": old.task_id,
                "display_id": old.display_id,
                "title": old.title,
                "status": "Open",
                "link": self.task_link(old),
            },
        )
        self.assertEqual(same["detail"], f"Reads like {old.display_id} {old.title}")
        # Every line has its own two answers, never the reports' "On it" and "Not important".
        for item in self.rows(report):
            self.assertNotIn("can_answer", item)
            self.assertIn("fix", item)

    def test_the_second_task_keeps_its_custom_status(self):
        old = self.make_task("Fix the login page on Safari")
        custom = ProjectStatus.objects.create(
            team=self.team, project=self.project, name="In QA", category="WIP"
        )
        TaskMaster.objects.filter(pk=old.pk).update(status="WIP", custom_status=custom)
        self.make_task("Login page fix for Safari")
        body = schedule_delivery.clean_report(self.run_tidy(project_id=self.pid), "tidy_check")
        other = body["sections"][0]["items"][0]["other"]
        self.assertEqual((other["status"], other["custom_status_id"]), ("WIP", custom.pk))

    def test_a_very_long_chain_of_parents_takes_little_memory(self):
        n = 6000
        chain = [(i, None, i - 1 if i > 1 else None, False, "Open") for i in range(1, n + 1)]
        tracemalloc.start()
        try:
            parents = project_tidy.parent_links(chain)
            near = project_tidy.is_above(n - 50, n, parents)
            far = project_tidy.is_above(n, 1, parents)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual((near, far), (True, False))
        self.assertLess(peak, 20_000_000)

    def test_a_loop_of_parents_ends(self):
        parents = project_tidy.parent_links(
            [(1, None, 2, False, "Open"), (2, None, 1, False, "Open")]
        )
        self.assertTrue(project_tidy.is_above(1, 2, parents))
        self.assertFalse(project_tidy.is_above(3, 2, parents))

    def test_the_stored_report_keeps_what_the_card_needs(self):
        self.make_task("Fix the login page on Safari")
        self.make_task("Login page fix for Safari")
        body = schedule_delivery.clean_report(self.run_tidy(project_id=self.pid), "tidy_check")
        item = body["sections"][0]["items"][0]
        self.assertEqual(item["tidy"], "same")
        self.assertEqual(set(item["other"]), {"task_id", "display_id", "title", "status", "link"})
        self.assertEqual(body["tidy"]["total"], 1)
        self.assertEqual(body["tidy"]["project"]["id"], self.pid)

    def test_nothing_to_tidy_is_quiet_and_files_nothing(self):
        self.make_task("Fine", status="WIP")
        report = self.run_tidy()
        self.assertTrue(report["quiet"])
        self.assertEqual((report["sections"], report["summary"]), ([], "Nothing to tidy."))

    def test_a_long_list_is_cut_and_says_so(self):
        for n in range(PER_GROUP + 4):
            self.touch(self.make_task(f"{n} x", status="WIP"), days=20)
        report = self.run_tidy()
        (section,) = report["sections"]
        self.assertEqual((section["total"], len(section["items"])), (PER_GROUP + 4, PER_GROUP + 1))
        self.assertIn("4 more tasks", self.texts(report)[-1])
        stored = schedule_delivery.clean_report(report, "tidy_check")
        self.assertEqual(stored["sections"][0]["total"], PER_GROUP + 4)

    def test_look_deeper_names_the_skill_and_its_cost_only_with_skills_on(self):
        self.make_task("Stuck", status="Blocked")
        with override_settings(GENOS_SKILLS=True):
            deeper = self.run_tidy()["tidy"]["deeper"]
        self.assertEqual(deeper["skill"], "tidy-board")
        self.assertLess(0, deeper["from"])
        # The most one request is charged, from the credit rules (MIP-4159).
        self.assertEqual(deeper["to"], settings.CREDIT_POLICY.request_max_credits_milli)
        with override_settings(GENOS_SKILLS=False):
            self.assertNotIn("deeper", self.run_tidy()["tidy"])

    def test_the_cost_of_a_run_does_not_grow_with_the_tasks(self):
        def make(n):
            parent = self.make_task(f"Parent {n}")
            self.touch(self.make_task(f"Step {n}", parent_task_id=parent.task_id), days=50)
            self.make_task(f"Stuck {n}", status="Blocked")

        def cost():
            with CaptureQueriesContext(
                connection,
            ) as queries:
                self.run_tidy()
            return len(queries)

        make(1)
        few = cost()
        for n in range(2, 12):
            make(n)
        self.assertLessEqual(cost(), few + 1)

    def test_no_model_is_called_and_nothing_is_written(self):
        self.make_task("Fix the login page on Safari")
        self.make_task("Login page fix for Safari")
        self.assertFalse(JOBS["tidy_check"].uses_ai)
        before = (TaskActivity.objects.count(), InboxItems.objects.count())
        with CaptureQueriesContext(connection) as queries:
            self.run_tidy()
        self.assertEqual([q["sql"] for q in queries if not q["sql"].startswith("SELECT")], [])
        self.assertEqual((TaskActivity.objects.count(), InboxItems.objects.count()), before)


class TestWhoSeesWhat(TidyBase):
    def elsewhere(self):
        return ProjectMaster.objects.create(
            team=self.team,
            project_name="Closed shop",
            code="CLS",
            owner=self.user2,
            project_system_user=self.user2,
        )

    def test_a_project_i_cannot_open_is_refused_in_words_and_never_in_my_report(self):
        other = self.elsewhere()
        self.touch(self.make_task("Secret work", project=other, status="WIP"), days=30)
        with self.assertRaises(schedules.ScheduleRunError):
            self.run_tidy(project_id=other.project_id)
        self.assertNotIn("Secret", json.dumps(self.run_tidy(), default=str))
        self.assertIn("Secret", json.dumps(self.as_user2("tidy_check"), default=str))

    def test_an_archived_project_is_left_out(self):
        self.touch(self.make_task("Stalled", status="WIP"), days=30)
        ProjectMaster.objects.filter(pk=self.pid).update(archived_at=self.now)
        self.assertTrue(self.run_tidy()["quiet"])
        self.assertTrue(self.run_tidy(project_id=self.pid)["quiet"])

    def test_a_finished_parent_in_a_project_i_cannot_open_is_not_named(self):
        parent = self.make_task("Secret plan", project=self.elsewhere(), status="Closed")
        self.make_task("Mine", parent_task_id=parent.task_id)
        self.assertNotIn("Secret", json.dumps(self.run_tidy(), default=str))

    def test_an_answered_task_is_left_out(self):
        from origin.services import report_memory

        task = self.make_task("Stalled", status="WIP")
        self.touch(task, days=20)
        with (
            mock.patch("origin.services.importance.enabled", return_value=True),
            mock.patch.object(report_memory, "_answer_holds", return_value=True),
            mock.patch(
                "origin.services.importance.load",
                return_value=mock.Mock(info={task.task_id: ("on_it", self.now)}, marks={}),
            ),
        ):
            self.assertTrue(self.run_tidy()["quiet"])
            # A chat is read by others too: nobody's private answer hides a line there.
            shared = self.run_tidy(project_id=self.pid, **{SHARED_KEY: True})
        self.assertEqual(len(self.rows(shared)), 1)
        self.assertNotIn("can_answer", self.rows(shared)[0])


class TestOffering(TidyBase):
    def test_it_is_offered_weekly_never_made_and_gone_once_there_is_one(self):
        offered = [s["key"] for s in schedule_defaults.offers_for([])]
        self.assertEqual(offered, ["morning_plan", "evening_recap", "tidy_check"])
        self.assertNotIn("tidy_check", [s["key"] for s in schedule_defaults.suggestions_for([])])
        mine = schedules.create(
            self.ctx,
            name="My tidy",
            job="tidy_check",
            params={"project_id": self.pid},
            frequency="weekly",
            weekdays=[4],
            time_of_day="10:00",
        )
        self.assertNotIn("tidy_check", [s["key"] for s in schedule_defaults.offers_for([mine])])

    def test_the_offer_can_be_accepted_as_it_is(self):
        offer = schedule_defaults.OFFERED[0]
        fields = {k: v for k, v in offer.items() if k != "key"}
        made = schedules.create(self.ctx, **fields)
        self.assertEqual((made.frequency, made.weekdays), ("weekly", [0]))

    def test_the_page_says_the_day(self):
        client = APIClient()
        client.force_authenticate(self.user)
        with mock.patch("origin.services.schedules.plan_allows", return_value=True):
            res = client.get(f"/api/v2/schedules/?team_id={self.team.team_id}")
        offer = [s for s in res.data["suggestions"] if s["key"] == "tidy_check"][0]
        self.assertEqual((offer["frequency"], offer["weekdays"]), ("weekly", [0]))
        # The two others are made for the member by this same call, this one is not.
        self.assertEqual([s["key"] for s in res.data["suggestions"]], ["tidy_check"])

    @override_settings(TIDY_REPORT_ENABLED=False)
    def test_with_the_switch_off_there_is_no_trace_of_it(self):
        self.assertNotIn("tidy_check", [s["key"] for s in schedule_defaults.offers_for([])])
        self.assertNotIn("tidy_check", [j["job"] for j in job_catalog()])
        with self.assertRaises(schedules.ScheduleError):
            schedules.create(
                self.ctx,
                name="x",
                job="tidy_check",
                params={},
                frequency="daily",
                time_of_day="9:00",
            )
        with self.assertRaises(schedules.ScheduleRunError):
            self.run_tidy()
        client = APIClient()
        client.force_authenticate(self.user)
        self.assertNotIn("tidy_report", client.get("/api/v2/runtime-config/").data)


class TestNotTheSame(TidyBase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.make_task("One"), self.make_task("Two")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def url(self, a, b):
        return f"/api/v2/task/{a.task_id}/not-same/{b.task_id}/"

    def test_said_once_or_twice_it_is_one_pair_and_can_be_taken_back(self):
        for pair in ((self.b, self.a), (self.a, self.b)):
            self.assertEqual(self.client.post(self.url(*pair)).status_code, 204)
        row = TaskNotSame.objects.get()
        self.assertEqual((row.task_low_id, row.task_high_id), (self.a.task_id, self.b.task_id))
        self.assertEqual(row.said_by_id, self.user.id)
        self.assertEqual(self.client.delete(self.url(self.b, self.a)).status_code, 204)
        self.assertFalse(TaskNotSame.objects.exists())

    def test_a_task_i_cannot_open_the_same_task_twice_and_a_missing_one_answer_alike(self):
        other = ProjectMaster.objects.create(
            team=self.team,
            project_name="Closed shop",
            code="CLS",
            owner=self.user2,
            project_system_user=self.user2,
        )
        hidden = self.make_task("Hidden", project=other, reporter=self.user2, assignee=self.user2)
        missing = mock.Mock(task_id=hidden.task_id + 1000)
        for pair in ((self.a, hidden), (hidden, self.a), (self.a, self.a), (self.a, missing)):
            for call in (self.client.post, self.client.delete):
                res = call(self.url(*pair))
                self.assertEqual((res.status_code, res.data), (404, {"error": "Task not found."}))
        self.assertFalse(TaskNotSame.objects.exists())

    @override_settings(TIDY_REPORT_ENABLED=False)
    def test_with_the_switch_off_the_route_is_not_there(self):
        self.assertEqual(self.client.post(self.url(self.a, self.b)).status_code, 404)
        self.assertFalse(TaskNotSame.objects.exists())


class TestWords(TidyBase):
    def test_every_question_has_its_words_in_every_language_and_its_sign(self):
        self.assertEqual(TIDY_RULES, project_tidy.RULES)
        for group in TIDY_GROUPS:
            self.assertIn(f"tidy_q_{group}", EMOJI)
            for locale in report_words.LOCALES:
                heading = report_words.Words(locale)(f"h_tidy_{group}")
                self.assertLessEqual(len(heading), schedule_delivery.MAX_HEADING_CHARS)
        self.assertLessEqual(len(TIDY_GROUPS), schedule_delivery.MAX_SECTIONS)
        self.assertLessEqual(PER_GROUP + 1, schedule_delivery.MAX_ITEMS)

    def test_no_report_is_longer_than_the_card_takes_in_any_language(self):
        task = self.make_task("Long " + "word " * 40, status="Blocked")
        self.make_task("Backwards", start_date=self.local_today(), due_date=self.ago(days=3).date())
        for locale in report_words.LOCALES:
            with mock.patch.object(report_words, "owner", return_value=report_words.Words(locale)):
                body = schedule_delivery.clean_report(self.run_tidy(), "tidy_check")
            self.assertLessEqual(len(body["text"]), 280)
            self.assertIn(
                task.task_id, [i["task_id"] for s in body["sections"] for i in s["items"]]
            )
