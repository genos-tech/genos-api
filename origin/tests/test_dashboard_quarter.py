"""The look back at a calendar quarter (MIP-661): `this_quarter` and `last_quarter` of the
dashboard job. The clock stands on 2026-10-05, 15:00 in Tokyo: last quarter is Q3."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskMaster
from origin.services import dashboard_page, html_notes, schedules
from origin.services.milestone_rollup import milestone_shares, milestone_work_counts
from origin.services.schedule_jobs import AUDIENCE_KEY, ai_dashboard
from origin.services.schedule_jobs.quarter import quarter_of
from origin.tests.test_schedule_dashboard_readers import ReadersBase
from origin.tests.test_schedule_job_ai_dashboard import TIER_PATH
from origin.tests.test_schedule_jobs import JobBase

TOKYO = ZoneInfo("Asia/Tokyo")
NOW = datetime(2026, 10, 5, 15, tzinfo=TOKYO)


def at(month: int, day: int, hour: int = 12) -> datetime:
    return datetime(2026, month, day, hour, tzinfo=TOKYO)


class QuarterTests(SimpleTestCase):
    def test_each_period_in_the_persons_zone(self):
        # 2026-10-01 08:00 in Tokyo is still September, so still Q3, in UTC.
        now = datetime(2026, 9, 30, 23, tzinfo=UTC)
        tokyo, utc = (quarter_of("this_quarter", now, z) for z in (TOKYO, ZoneInfo("UTC")))
        self.assertEqual((tokyo.year, tokyo.number, tokyo.days), (2026, 4, 1))
        self.assertEqual((utc.year, utc.number, utc.days), (2026, 3, 92))
        self.assertEqual(tokyo.since, datetime(2026, 9, 30, 15, tzinfo=UTC))

    def test_last_quarter_is_whole_and_compared_with_the_whole_one_before(self):
        q = quarter_of("last_quarter", NOW, TOKYO)
        self.assertEqual((q.first, q.last, q.days), (date(2026, 7, 1), date(2026, 9, 30), 92))
        self.assertEqual((q.since, q.until), (at(7, 1, 0), at(10, 1, 0)))
        self.assertEqual((q.before, q.before_since), ((2026, 2), at(4, 1, 0)))
        self.assertEqual(q.before_until, q.since)

    def test_a_running_quarter_is_compared_with_as_many_days_of_the_one_before(self):
        q = quarter_of("this_quarter", NOW, TOKYO)
        self.assertEqual((q.number, q.running, q.until, q.days), (4, True, NOW, 5))
        self.assertEqual((q.before_since, q.before_until), (at(7, 1, 0), at(7, 5, 15)))
        # Q1 has 90 days: the last days of Q2 do not reach into Q2 itself.
        late = quarter_of("this_quarter", datetime(2026, 6, 30, 23, tzinfo=TOKYO), TOKYO)
        self.assertEqual(late.before_until, late.since)

    def test_the_year_turns(self):
        q = quarter_of("last_quarter", datetime(2027, 1, 2, tzinfo=TOKYO), TOKYO)
        self.assertEqual((q.year, q.number, q.last), (2026, 4, date(2026, 12, 31)))
        q = quarter_of("this_quarter", datetime(2027, 1, 2, tzinfo=TOKYO), TOKYO)
        self.assertEqual((q.year, q.number, q.before), (2027, 1, (2026, 4)))

    def test_midnight_is_the_zones_own_on_both_sides_of_a_clock_change(self):
        zone = ZoneInfo("America/New_York")  # the clocks change on 2026-03-08
        q = quarter_of("last_quarter", datetime(2026, 4, 2, tzinfo=zone), zone)
        self.assertEqual(q.since.astimezone(UTC).hour, 5)
        self.assertEqual(q.until.astimezone(UTC).hour, 4)


class RecapBase:
    def close(self, title, when, *, who=None, filed="app", **fields):
        """A task finished at `when`, filed through `filed`."""
        fields.setdefault("assignee", who or self.user)
        task = self.make_task(title, status="Closed", **fields)
        TaskActivity.objects.filter(task=task).delete()
        created = self.activity(task, self.user, "created", None, None, at=when)
        self._set(created, task, metadata={"via": {"kind": filed}})
        self.activity(task, None, "status_changed", "WIP", "Closed", at=when)
        return task

    @staticmethod
    def _set(row, task, **fields):
        TaskActivity.objects.filter(task=task, action_type="created").update(**fields)

    def goal(self, title, *, closed=None, due=None, project=None, **fields):
        project = project or self.project
        status = "Closed" if closed else "WIP"
        # Nobody's own row: only its people and its tasks say whose milestone it is.
        backing = self.make_task(
            f"{title} row", is_milestone=True, status=status, project=project, assignee=None
        )
        TaskActivity.objects.filter(task=backing).delete()
        if closed:
            self.activity(backing, self.user, "status_changed", "WIP", "Closed", at=closed)
        milestone = MilestoneMaster.objects.create(
            team=self.team,
            project=project,
            task=backing,
            title=title,
            status=status,
            due_date=due,
            **fields,
        )
        MilestoneMaster.objects.filter(pk=milestone.pk).update(ts_created_at=at(6, 1))
        return milestone

    def page(self, kind="mine", period="last_quarter", **params):
        if kind == "project":
            params.setdefault("project_id", self.project.project_id)
        return self.run_job("ai_dashboard", kind=kind, period=period, **params)["dashboard"]

    @staticmethod
    def blocks(dash):
        return {b["type"]: b for b in dash["blocks"]}


class LookBackTests(RecapBase, JobBase):
    def setUp(self):
        super().setUp()
        self.now = NOW
        TaskMaster.objects.all().delete()

    def test_the_numbers_of_my_quarter(self):
        self.close("Big", at(8, 3), effort_level="Extensive", filed="oauth")
        self.close("Small", at(9, 30, 23), effort_level="Low", filed="api_key")
        self.close("No effort", at(7, 1, 0))
        self.close("Theirs", at(8, 3), who=self.user2, effort_level="High")
        self.close("Before", at(6, 30, 23), effort_level="High")
        self.close("After", at(10, 1, 0), effort_level="High")
        recap = self.blocks(self.page())["recap"]
        self.assertEqual((recap["closed"], recap["large"], recap["by_ai"]), (3, 1, 2))
        self.assertEqual((recap["closed_before"], recap["large_before"]), (1, 1))

    def test_the_weeks_add_up_and_the_first_starts_with_the_quarter(self):
        self.close("On a Wednesday, day one", at(7, 1), effort_level="High")
        self.close("Last day", at(9, 30))
        points = self.blocks(self.page())["weeks"]["points"]
        self.assertEqual(points[0], {"label": "2026-07-01", "large": 1, "other": 0})
        self.assertEqual(points[-1], {"label": "2026-09-28", "large": 0, "other": 1})
        self.assertEqual(len(points), 14)

    def test_a_running_quarter_counts_to_now_against_the_same_days(self):
        self.close("Now", at(10, 2))
        self.close("Same days before", at(7, 2))
        self.close("Later in the one before", at(7, 20))
        dash = self.page(period="this_quarter")
        recap = self.blocks(dash)["recap"]
        self.assertEqual((recap["closed"], recap["closed_before"]), (1, 1))
        html = dashboard_page.render(dash)[0]
        self.assertIn("Q4 2026 so far · Oct 1 to Oct 5", html)
        self.assertIn("Compared with the same days of Q3 2026", html)

    def test_my_milestones_say_how_much_was_mine_largest_first(self):
        small, big = self.goal("Small", closed=at(8, 20)), self.goal("Big", closed=at(9, 12))
        self.close("s1", at(8, 1), milestone=small)
        for n in range(3):
            self.close(f"b{n}", at(9, 1), milestone=big)
        self.close("b theirs", at(9, 1), milestone=big, who=self.user2)
        self.make_task("b dropped", status="Rejected", milestone=big)
        not_mine = self.goal("Not mine", closed=at(9, 1))
        self.close("n1", at(9, 1), milestone=not_mine, who=self.user2)
        assigned = self.goal("I lead it", closed=at(9, 2))
        MilestoneAssignees.objects.create(team=self.team, milestone=assigned, user=self.user)
        dash = self.page()
        won = self.blocks(dash)["won"]
        self.assertEqual([r["text"] for r in won["rows"]], ["Big", "Small", "I lead it"])
        first = won["rows"][0]
        self.assertEqual((first["mine"], first["total"]), (3, 4))
        self.assertEqual((first["closed_on"], first["weeks"]), ("2026-09-12", 15))
        self.assertIn("/milestone/", first["href"])
        html = dashboard_page.render(dash)[0]
        self.assertIn("You did 3 of 4 tasks · 15 weeks · done Sep 12", html)
        self.assertNotIn("Not mine", html)

    def test_a_milestone_reopened_or_deleted_is_not_finished(self):
        for change in ({"status": "WIP"}, {"is_deleted": True}):
            goal = self.goal(f"Gone {change}", closed=at(8, 1))
            self.close("t", at(8, 1), milestone=goal)
            MilestoneMaster.objects.filter(pk=goal.pk).update(**change)
            if "status" in change:
                TaskMaster.objects.filter(pk=goal.task_id).update(status="WIP")
        self.assertEqual(self.blocks(self.page())["recap"]["milestones"], 0)

    def test_what_was_due_and_is_not_finished(self):
        goal = self.goal("Android release", due=date(2026, 9, 30))
        self.close("done part", at(9, 1), milestone=goal)
        self.make_task("open part", milestone=goal, status="Open")
        self.goal("Someone else's", due=date(2026, 9, 1))
        self.goal("Due later", due=date(2026, 10, 1))
        self.make_task("Slipped", due_date=date(2026, 8, 1), status="Blocked")
        self.make_task("Theirs", due_date=date(2026, 8, 1), assignee=self.user2)
        self.make_task("Dropped", due_date=date(2026, 8, 1), status="Rejected")
        self.make_task("Next quarter", due_date=date(2026, 10, 9))
        dash = self.page()
        missed = self.blocks(dash)["missed"]
        self.assertEqual(missed["count"], 2)
        self.assertEqual(missed["rows"][0]["text"], "Android release")
        self.assertIn("Slipped", missed["rows"][1]["text"])
        html = dashboard_page.render(dash)[0]
        self.assertIn("Due in Q3, not finished", html)
        self.assertIn("1 of 2 done", html)

    def test_a_running_quarter_lists_only_what_was_due_before_today(self):
        for title, due in (("Late", 4), ("Due today", 5), ("Ahead", 6)):
            self.make_task(title, due_date=date(2026, 10, due))
            self.goal(f"{title} goal", due=date(2026, 10, due))
        missed = self.blocks(self.page("project", "this_quarter"))["missed"]
        said = [r["text"] for r in missed["rows"]]
        self.assertEqual((missed["count"], said[0]), (2, "Late goal"))
        self.assertIn("Late", said[1])
        # On the first day of a quarter nothing in it can be late.
        self.now = at(10, 1)
        self.assertNotIn("missed", self.blocks(self.page("project", "this_quarter")))

    def test_an_open_task_under_a_finished_milestone_counts_as_on_the_progress_bar(self):
        goal = self.goal("Closed over open work", closed=at(9, 1))
        self.make_task("still WIP", milestone=goal, status="WIP")
        row = self.blocks(self.page())["won"]["rows"][0]
        self.assertEqual((row["mine"], row["total"]), (1, 1))

    def test_a_project_i_own_without_a_member_row_counts(self):
        project = self.secret_project()
        self.close("There", at(8, 1), project=project)
        ProjectMembers.objects.filter(project=project).delete()
        self.assertEqual(self.blocks(self.page())["recap"]["closed"], 1)

    def test_days_on_which_nothing_happens_cost_no_new_summary(self):
        self.close("Now", at(10, 2))
        for day in range(1, 20):
            self.close(f"before {day}", at(7, day), effort_level="High")
        first = self.page(period="this_quarter")
        self.now = NOW + timedelta(days=3)
        later = self.page(period="this_quarter")
        self.assertNotEqual(
            self.blocks(first)["recap"]["closed_before"],
            self.blocks(later)["recap"]["closed_before"],
        )
        self.assertEqual(ai_dashboard.data_fingerprint(first), ai_dashboard.data_fingerprint(later))

    def test_two_quiet_quarters_do_not_share_a_summary(self):
        self.assertNotEqual(
            ai_dashboard.data_fingerprint(self.page(period="last_quarter")),
            ai_dashboard.data_fingerprint(self.page(period="this_quarter")),
        )

    def test_large_tasks_the_biggest_first_with_the_rest_held_back(self):
        for n in range(6):
            self.close(f"High {n}", at(8, 1 + n), effort_level="High")
        self.close("Huge", at(7, 2), effort_level="Extensive")
        dash = self.page()
        large = self.blocks(dash)["large"]
        self.assertEqual(large["count"], 7)
        self.assertIn("Huge", large["rows"][0]["text"])
        html = dashboard_page.render(dash)[0]
        self.assertIn("+2 more", html)
        self.assertIn("data-gd-extra", html)

    def test_the_project_page_has_the_same_blocks_and_ranks_nobody(self):
        goal = self.goal("Launch", closed=at(9, 1))
        self.close("Mine", at(8, 1), milestone=goal, effort_level="High")
        self.close("Theirs", at(8, 1), milestone=goal, who=self.user2, effort_level="High")
        self.close("Nobody's", at(8, 1), assignee=None)
        self.make_task("Slipped", due_date=date(2026, 8, 1), assignee=self.user2)
        dash = self.page("project")
        self.assertEqual(
            [b["type"] for b in dash["blocks"]],
            ["recap", "won", "weeks", "large", "missed", "no_effort"],
        )
        recap = self.blocks(dash)["recap"]
        self.assertEqual((recap["milestones"], recap["large"], recap["closed"]), (1, 2, 3))
        html = dashboard_page.render(dash)[0]
        self.assertIn("2 tasks · ", html)
        for said in (json.dumps(dash), html):
            self.assertNotIn(self.user.username, said)
            self.assertNotIn(self.user2.username, said)

    def test_by_project_only_when_there_is_more_than_one(self):
        self.close("Here", at(8, 1), effort_level="High")
        self.assertNotIn("projects", self.blocks(self.page()))
        self.close("There", at(8, 1), project=self.secret_project())
        rows = self.blocks(self.page())["projects"]["rows"]
        self.assertEqual(rows[0]["text"], self.project.project_name)
        self.assertEqual([(r["large"], r["closed"]) for r in rows], [(1, 1), (0, 1)])
        self.assertIn("/workspace/tasks/project/", rows[0]["href"])

    def secret_project(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Zebra", owner=self.user, project_system_user=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return project

    def test_an_empty_quarter_still_makes_a_page(self):
        for kind in ("mine", "project"):
            dash = self.page(kind)
            html, title, summary = dashboard_page.render(dash)
            self.assertIn("No milestone was finished in this quarter.", html)
            self.assertIn("Nothing was closed in this period.", html)
            self.assertEqual(html_notes.scan_html(html).warnings, [])
            self.assertIn("Q3 2026", summary)

    def test_the_queries_do_not_grow_with_the_work(self):
        def queries():
            with CaptureQueriesContext(connection) as found:
                self.page()
            return len(found)

        goal = self.goal("One", closed=at(9, 1))
        self.close("a", at(8, 1), milestone=goal, effort_level="High")
        self.make_task("late", due_date=date(2026, 8, 1))
        few = queries()
        for n in range(8):
            self.close(f"more {n}", at(8, 2), milestone=goal, effort_level="High")
            self.make_task(f"late {n}", due_date=date(2026, 8, 2))
        self.assertEqual(queries(), few)

    def test_the_milestone_page_takes_a_quarter_too(self):
        goal = self.goal("Launch")
        self.close("In", at(8, 1), milestone=goal)
        self.close("Out", at(10, 2), milestone=goal)
        self.make_task("Open", milestone=goal)
        dash = self.page("milestone", milestone_id=goal.milestone_id)
        self.assertEqual(sum(p["closed"] for p in dash["series"]), 1)
        self.assertIn(
            {"label": "closed last quarter", "value": "1"}, [dict(s) for s in dash["stats"]]
        )
        html = dashboard_page.render(dash)[0]
        self.assertIn("1 closed in Q3 2026", html)
        self.assertNotIn("in the last", html)

    def test_every_language_draws_it(self):
        goal = self.goal("Launch", closed=at(9, 1))
        self.close("Mine", at(8, 1), milestone=goal, effort_level="High", filed="agent")
        self.close("Other", at(8, 1))
        self.make_task("Slipped", due_date=date(2026, 8, 1))
        for locale, said in (
            ("ja", "2026年第3四半期"),
            ("ar", "الربع 3 من 2026"),
            ("fr", "T3 2026"),
        ):
            self.user.language = locale
            self.user.save(update_fields=["language"])
            report = self.run_job("ai_dashboard", kind="mine", period="last_quarter")
            html, _title, summary = dashboard_page.render(report["dashboard"])
            self.assertIn(said, html, locale)
            self.assertIn(said, summary, locale)
            self.assertNotIn("Milestones finished", str(report["sections"]), locale)
            self.assertNotIn("Q3 2026", html, locale)

    def test_a_dashboard_saved_with_the_old_period_keeps_its_page(self):
        self.close("Recent", at(10, 2))
        dash = self.page(period="quarter")
        self.assertEqual(dash["blocks"][0]["type"], "headline")
        self.assertEqual(dash["days"], 91)
        self.assertNotIn("quarter", dash)
        self.assertIn("Last 91 days", dashboard_page.render(dash)[0])

    def test_the_new_periods_can_be_saved_and_a_wrong_one_cannot(self):
        def save(period):
            return schedules.create(
                self.ctx,
                name=period,
                job="ai_dashboard",
                params={"kind": "mine", "period": period},
                frequency="weekly",
                weekdays=[0],
                time_of_day="09:00",
            )

        with mock.patch(TIER_PATH, return_value="core"):
            for period in ("this_quarter", "last_quarter", "quarter"):
                self.assertEqual(save(period).params["period"], period)
            with self.assertRaises(schedules.ScheduleError):
                save("next_quarter")

    def test_a_hidden_task_is_not_named_and_the_page_says_so(self):
        self.close("Open to all", at(8, 1), effort_level="High")
        hidden = self.close("Hidden one", at(8, 2), effort_level="High")
        real = ai_dashboard.visible_tasks

        def without_it(ctx, ids, readers=None):
            return {i: t for i, t in real(ctx, ids, readers).items() if i != hidden.task_id}

        with mock.patch.object(ai_dashboard, "visible_tasks", without_it):
            dash = self.page("project")
        self.assertNotIn("Hidden one", json.dumps(dash))
        self.assertEqual(dash["note_key"], "note_hidden")

    def test_the_share_counts_are_the_progress_bars_own(self):
        goal = self.goal("Launch")
        self.close("a", at(8, 1), milestone=goal)
        self.make_task("child of the row", parent_task_id=goal.task_id, assignee=self.user2)
        self.make_task("gone", milestone=goal, status="Deleted")
        share = milestone_shares([goal], self.user.id)[goal.milestone_id]
        self.assertEqual(
            (share.total, share.closed),
            milestone_work_counts([goal], ancestor_rule=True)[goal.milestone_id],
        )
        self.assertEqual((share.mine, share.mine_closed), (1, 1))


class LookBackReaderTests(RecapBase, ReadersBase):
    def setUp(self):
        super().setUp()
        self.now = NOW

    def test_with_another_reader_only_shared_projects_count_and_are_named(self):
        shared = self.goal("Shared goal", closed=at(9, 1))
        self.close("Shared work", at(8, 1), milestone=shared, effort_level="High")
        secret = self.goal("Secret goal", closed=at(9, 1), project=self.secret)
        self.close(
            "Secret work", at(8, 1), project=self.secret, milestone=secret, effort_level="High"
        )
        self.goal("Secret slip", due=date(2026, 8, 1), project=self.secret)
        self.make_task("Secret late", project=self.secret, due_date=date(2026, 8, 2))
        alone = self.page()
        self.assertEqual(self.blocks(alone)["recap"]["milestones"], 2)
        dash = self.page(**{AUDIENCE_KEY: [str(self.user.id), str(self.user2.id)]})
        recap = self.blocks(dash)["recap"]
        self.assertEqual((recap["milestones"], recap["large"], recap["closed"]), (1, 1, 1))
        self.assertNotIn("Secret", json.dumps(dash))
        self.assertEqual(dash["note_key"], "note_common")

    def test_a_project_page_is_refused_to_someone_off_it(self):
        readers = {AUDIENCE_KEY: [str(self.user.id), str(self.user2.id)]}
        with self.assertRaises(schedules.ScheduleRunError):
            self.page("project", project_id=self.secret.project_id, **readers)
        with self.assertRaises(schedules.ScheduleRunError):
            self.page("project", project_id=999999)


class RenderTests(SimpleTestCase):
    EVIL = "<img src=x onerror=alert(1)>"

    def test_every_word_is_escaped(self):
        row = {"text": self.EVIL, "effort": self.EVIL, "due": "2026-08-01", "status": self.EVIL}
        dash = {
            "title": "My progress",
            "kind": "mine",
            "subtitle": "s",
            "stats": [],
            "today": "2026-10-05",
            "quarter": {
                "year": 2026,
                "number": 3,
                "first": "2026-07-01",
                "last": "2026-09-30",
                "before": [2026, 2],
                "running": False,
            },
            "blocks": [
                {"type": "recap", "milestones": self.EVIL, "large": 2, "closed": 3},
                {"type": "won", "rows": [{**row, "total": 3, "mine": 9, "closed_on": self.EVIL}]},
                {"type": "weeks", "points": [{"label": self.EVIL, "large": 1, "other": 1}]},
                {"type": "large", "rows": [row]},
                {"type": "projects", "rows": [row], "more": 2},
                {"type": "missed", "rows": [row]},
                {"type": "no_effort", "count": 1},
            ],
        }
        html = dashboard_page.render(dash)[0]
        self.assertNotIn("<img", html)
        self.assertIn("Q3 2026 · Jul 1 to Sep 30", html)
        self.assertIn("1 task had no effort set", html)
        self.assertEqual(html_notes.scan_html(html).warnings, [])

    def test_a_skill_page_cannot_ask_for_these_blocks(self):
        from origin.services.schedule_jobs import skill_dashboard

        answer = json.dumps(
            {
                "title": "T",
                "stats": [{"label": "a", "value": "1"}],
                "blocks": [{"type": "recap", "milestones": 1}, {"type": "won", "rows": ["x"]}],
            }
        )
        dash = skill_dashboard.parse_dashboard(answer, default_title="T")
        self.assertEqual([b["type"] for b in dash.get("blocks") or []], [])

    def test_the_first_columns_are_a_week_apart(self):
        q = quarter_of("last_quarter", NOW, TOKYO)
        self.assertEqual(q.first + timedelta(days=q.days - 1), q.last)
