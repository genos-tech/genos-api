"""`GET /api/v2/briefing/today/` (MIP-1005, MIP-1696): the MCP briefing, for a page.

Pinned here: it is the briefing's own data (overdue, due today, what others changed, requests),
across projects, only the caller's, never moves the connected-app stamp, refuses a bad `since`
and a stranger's team, links need the project id, and the query count does not grow with the
number of projects.
"""

from __future__ import annotations

import json
from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.common.briefing_models import MemberBriefingState
from origin.models.project.prj_models import ProjectMaster, ProjectMembers, ProjectStatus
from origin.models.task.task_models import TaskMaster
from origin.tests.test_briefing import BriefingBase

URL = "/api/v2/briefing/today/"


class BriefingTodayViewTests(BriefingBase):
    def setUp(self):
        super().setUp()
        # The MCP key set up by the base is not what the page uses: JWT only.
        self.client.credentials()
        self.client.force_authenticate(user=self.user)
        self.user.timezone = "UTC"
        self.user.save(update_fields=["timezone"])

    def get(self, **params):
        params.setdefault("team_id", str(self.team.team_id))
        return self.client.get(URL, params)

    def other_project(self, code):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name=f"Project {code}",
            code=code,
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return project

    def test_due_overdue_and_changed_across_projects(self):
        today = timezone.now().date()
        other = self.other_project("OTH")
        late = self.make_task("Late one", due_date=today - timedelta(days=2))
        due = self.make_task("Due today", project=other, due_date=today)
        self.activity(due, self.user2, at=self.ago(minutes=5))

        res = self.get(since=self.ago(hours=1).isoformat())

        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual([t["taskId"] for t in body["overdue"]], [late.task_id])
        self.assertEqual([t["taskId"] for t in body["dueToday"]], [due.task_id])
        # A link in the app needs the project: the second project's id is on the row.
        self.assertEqual(body["dueToday"][0]["projectId"], other.project_id)
        self.assertEqual(body["overdue"][0]["title"], "Late one")  # the words, no fence
        self.assertEqual([c["taskId"] for c in body["changed"]["items"]], [due.task_id])
        self.assertEqual(body["changed"]["items"][0]["projectId"], other.project_id)
        self.assertNotIn("calendar", body)

    def test_never_moves_the_connected_app_stamp(self):
        before = timezone.now() - timedelta(days=3)
        MemberBriefingState.objects.create(user=self.user, team=self.team, last_briefing_at=before)
        self.assertEqual(self.get().status_code, 200)
        self.assertEqual(self.get(since=self.ago(hours=2).isoformat()).status_code, 200)
        state = MemberBriefingState.objects.get(user=self.user, team=self.team)
        self.assertEqual(state.last_briefing_at, before)

    def test_only_my_things_and_not_a_project_i_am_not_in(self):
        hidden = ProjectMaster.objects.create(
            team=self.team,
            project_name="Private",
            code="PRV",
            owner=self.user2,
            project_system_user=self.user2,
        )
        ProjectMembers.objects.create(team=self.team, project=hidden, attendee=self.user2)
        today = timezone.now().date()
        TaskMaster.objects.create(
            team=self.team,
            project=hidden,
            reporter=self.user2,
            assignee=self.user,
            title="Secret",
            status="Open",
            project_task_number=900,
            due_date=today - timedelta(days=1),
        )
        body = self.get().json()
        self.assertEqual(body["overdue"], [])

    def test_bad_since_and_missing_or_foreign_team(self):
        future = (timezone.now() + timedelta(days=1)).isoformat()
        self.assertEqual(self.get(since=future).status_code, 400)
        self.assertEqual(self.get(since="not a date").status_code, 400)
        self.assertEqual(self.get(since=self.ago(days=40).isoformat()).status_code, 400)
        self.assertEqual(self.client.get(URL).status_code, 400)
        self.assertEqual(
            self.client.get(URL, {"team_id": "00000000-0000-0000-0000-000000000000"}).status_code,
            404,
        )

    def test_needs_a_login(self):
        self.client.force_authenticate(user=None)
        self.assertIn(self.get().status_code, (401, 403))

    def test_query_count_does_not_grow_with_projects(self):
        today = timezone.now().date()

        def seed(n):
            for i in range(n):
                project = self.other_project(f"P{n}{i}")
                task = self.make_task(
                    f"T{n}{i}", project=project, due_date=today - timedelta(days=1)
                )
                self.activity(task, self.user2, at=self.ago(minutes=3))

        seed(2)
        self.get()  # warm the per-day table and caches
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(self.get().status_code, 200)
        seed(10)
        with CaptureQueriesContext(connection) as large:
            res = self.get()
        self.assertEqual(res.status_code, 200)
        self.assertGreaterEqual(len(res.json()["overdue"]), 8)
        # 5x the projects, tasks and events: a few queries more at most, never one per row.
        self.assertLessEqual(len(large), len(small) + 6, (len(small), len(large)))

    def test_warm_query_count_is_a_small_constant(self):
        """MIP-1005: the page skips what it never shows (calendar, what you did, stale items,
        chat answers, me/team), so a warm call is a fixed ~50 queries: 5x the items add few."""
        today = timezone.now().date()
        for i in range(3):
            project = self.other_project(f"Q{i}")
            task = self.make_task(f"Q{i}", project=project, due_date=today - timedelta(days=1))
            self.activity(task, self.user2, at=self.ago(minutes=3))
        self.get()  # the per-day table is filled once per day (up to a week on the first call)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.get().status_code, 200)
        self.assertLessEqual(len(ctx), 55, len(ctx))

    def test_mcp_briefing_still_has_every_section(self):
        """The page-only switch must not change the MCP tool: the default keeps all sections."""
        from origin.search_engine.agent.tools.base import ToolContext
        from origin.services import briefing

        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        full = briefing.build_briefing(ctx, window="today")
        page = briefing.build_briefing(ctx, window="today", page_only=True)
        self.assertIsNotNone(full["agenda"]["calendar"])
        self.assertIn("today", full["what_you_did"])
        self.assertTrue(full["me"]["user_id"])
        self.assertIsNone(page["agenda"]["calendar"])
        self.assertEqual(page["what_you_did"], {})
        for key in ("overdue", "due_today", "overdue_count"):
            self.assertEqual(page["agenda"][key], full["agenda"][key])


class BriefingTodayStructuredTests(BriefingBase):
    """MIP-1936: the page words come from locale keys, so the answer carries the same facts as
    data (`latest.data`, `reasonCodes`) next to the English sentence; the MCP briefing does not."""

    def setUp(self):
        super().setUp()
        self.client.credentials()
        self.client.force_authenticate(user=self.user)
        self.user.timezone = "UTC"
        self.user.save(update_fields=["timezone"])

    def get(self, **params):
        params.setdefault("team_id", str(self.team.team_id))
        return self.client.get(URL, params)

    def test_status_change_comes_as_field_old_new(self):
        task = self.make_task("Moves")
        self.activity(task, self.user2, old="Open", new="Review", at=self.ago(minutes=5))
        item = self.get(since=self.ago(hours=1).isoformat()).json()["changed"]["items"][0]
        self.assertEqual(item["latest"]["summary"], "status: Open → Review")  # the sentence stays
        self.assertEqual(
            item["latest"]["data"],
            {"code": "field_changed", "field": "status", "old": "Open", "new": "Review"},
        )

    def test_comment_and_assignment_codes(self):
        task = self.make_task("Talks")
        self.comment(task, self.user2, "Looks good", at=self.ago(minutes=5))
        item = self.get(since=self.ago(hours=1).isoformat()).json()["changed"]["items"][0]
        self.assertEqual(item["latest"]["data"], {"code": "comment"})
        self.assertEqual(item["latest"]["text"], "Looks good")

    def test_reason_codes_overdue_activity_priority(self):
        today = timezone.now().date()
        task = self.make_task("Late", due_date=today - timedelta(days=4), priority="High")
        self.activity(task, self.user2, at=self.ago(minutes=5))
        self.comment(task, self.user2, at=self.ago(minutes=4))
        row = self.get(since=self.ago(hours=1).isoformat()).json()["suggestedNext"][0]
        self.assertIn("overdue by 4 days", row["reasons"][0])  # the sentence stays
        codes = {c["code"]: c for c in row["reasonCodes"]}
        self.assertEqual(codes["overdue"]["days"], 4)
        self.assertEqual(codes["activity"]["comments"], 1)
        self.assertEqual(codes["activity"]["changes"], 1)
        self.assertEqual(codes["priority"]["priority"], "High")
        self.assertEqual(len(row["reasonCodes"]), len(row["reasons"]))

    def test_rows_carry_what_the_page_draws(self):
        today = timezone.now().date()
        task = self.make_task(
            "Launch",
            due_date=today,
            is_milestone=True,
            tags=[{"tagName": "ux", "tagColor": "#111", "tagTextColor": "#fff", "extra": 1}],
        )
        row = self.get().json()["dueToday"][0]
        self.assertEqual(row["taskId"], task.task_id)
        self.assertIs(row["isMilestone"], True)
        self.assertEqual(row["assigneeId"], str(self.user.id))
        self.assertEqual(row["assigneeName"], self.user.username)
        self.assertEqual(
            row["tags"], [{"tagName": "ux", "tagColor": "#111", "tagTextColor": "#fff"}]
        )

    def test_rows_carry_the_projects_own_status(self):
        today = timezone.now().date()
        ready = ProjectStatus.objects.create(
            team=self.team, project=self.project, name="Next up", category="Open"
        )
        own = self.make_task("Own status", due_date=today, custom_status=ready)
        plain = self.make_task("Plain", due_date=today)

        rows = {r["taskId"]: r for r in self.get().json()["dueToday"]}

        self.assertEqual(rows[own.task_id]["customStatusId"], ready.status_id)
        self.assertIsNone(rows[plain.task_id]["customStatusId"])

    def test_done_today_counts_my_tasks_closed_today_that_stay_closed(self):
        mine = self.make_task("Done now", status="Closed")
        self.activity(mine, self.user, old="Open", new="Closed", at=timezone.now())
        reopened = self.make_task("Reopened", status="Open")
        self.activity(reopened, self.user, old="Open", new="Closed", at=timezone.now())
        old = self.make_task("Two days ago", status="Closed")
        self.activity(old, self.user, old="Open", new="Closed", at=self.ago(days=2))
        theirs = self.make_task("Theirs", status="Closed", assignee=self.user2)
        self.activity(theirs, self.user2, old="Open", new="Closed", at=timezone.now())
        self.assertEqual(self.get().json()["doneToday"], {"count": 1})

    def test_done_today_is_zero_on_a_quiet_day(self):
        self.assertEqual(self.get().json()["doneToday"], {"count": 0})


class BriefingMcpUnchangedTests(BriefingBase):
    def test_mcp_briefing_is_unchanged(self):
        today = timezone.now().date()
        task = self.make_task("Late", due_date=today - timedelta(days=4))
        self.activity(task, self.user2, at=self.ago(minutes=5))
        body = self.brief(since=self.ago(hours=1).isoformat())
        text = json.dumps(body)
        self.assertNotIn("reason_codes", text)
        self.assertNotIn("reasonCodes", text)
        event = body["changed_for_me"]["items"][0]["events"][0]
        self.assertEqual(set(event), {"at", "what", "summary", "by"})
