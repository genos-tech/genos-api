"""The Today page gets "Look at these first" after the rest (MIP-3854).

The ranking is the slowest part of the answer, so the page asks the rest with `suggested=later`
and then asks `.../today/next/` for the list. Pinned here: the two requests give what the one
request gave, the first one does not rank, an app that sends no parameter gets the whole answer
as before, and the second request checks who asks exactly as the first does.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.common.briefing_models import MemberBriefingState
from origin.models.common.member_importance_models import MemberImportanceMark
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services import briefing
from origin.tests.test_importance import Base
from origin.tests.test_item_lines import JST

URL = "/api/v2/briefing/today/"
NEXT = "/api/v2/briefing/today/next/"


class _Page(Base):
    def setUp(self):
        super().setUp()
        self.client.credentials()
        self.client.force_authenticate(user=self.user)
        # The zone the shared fixtures are dated in: any other one moves days at some hours.
        self.user.timezone = "Asia/Tokyo"
        self.user.save(update_fields=["timezone"])
        self.since = (timezone.now() - timedelta(days=2)).isoformat()

    def today(self):
        return timezone.now().astimezone(JST).date()

    def get(self, url=URL, **params):
        params.setdefault("team_id", str(self.team.team_id))
        return self.client.get(url, params)

    def ok(self, url=URL, **params):
        res = self.get(url, **params)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def assertSameAsOneRequest(self):
        """The two requests together are the one request, field for field."""
        whole = self.ok(since=self.since)
        first = self.ok(since=self.since, suggested="later")
        rest = self.ok(NEXT, since=self.since)
        self.assertEqual(first["suggestedNext"], [])
        self.assertIs(first["suggestedNextLater"], True)
        self.assertEqual(rest["suggestedNext"], whole["suggestedNext"])
        self.assertEqual(set(rest), {"suggestedNext"})
        self.assertEqual(set(first) - {"suggestedNextLater"}, set(whole))
        for key in set(whole) - {"suggestedNext", "window"}:
            self.assertEqual(first[key], whole[key], key)
        return whole["suggestedNext"]


class TheTwoRequestsAreTheOne(_Page):
    def test_with_the_plain_ranking(self):
        today = self.today()
        late = self.make_task("Late", due_date=today - timedelta(days=2), priority="High")
        due = self.make_task("Due", due_date=today)
        self.comment(due, self.user2, self.day_minutes(3, 30))

        rows = self.assertSameAsOneRequest()

        self.assertLessEqual({late.task_id, due.task_id}, {r["taskId"] for r in rows})
        # What a row draws is on it: the project for its link, the tags, the reasons as data.
        for row in rows:
            self.assertEqual(row["projectId"], self.project.project_id)
            self.assertIn("tags", row)
            self.assertTrue(row["reasonCodes"])

    def test_with_the_ranking_by_what_matters(self):
        hot = self.busy("Hot", priority="Low", per_day=3)
        warm = self.busy("Warm", priority="Low", per_day=1, days=(-3, -2, -1, 0))

        rows = self.assertSameAsOneRequest()

        self.assertEqual([r["taskId"] for r in rows], [hot.task_id, warm.task_id])

    def test_a_task_marked_not_important_is_in_neither(self):
        hidden = self.busy("Hidden", per_day=3)
        shown = self.busy("Shown", per_day=1)
        MemberImportanceMark.objects.create(
            user=self.user, team=self.team, task_id=hidden.task_id, mark="not_important"
        )

        rows = self.assertSameAsOneRequest()

        self.assertEqual([r["taskId"] for r in rows], [shown.task_id])


class TheFirstRequest(_Page):
    def test_does_not_rank(self):
        self.busy("Hot")
        with (
            mock.patch.object(briefing, "important_next") as important,
            mock.patch.object(briefing, "suggested_next") as plain,
        ):
            body = self.ok(suggested="later")
        important.assert_not_called()
        plain.assert_not_called()
        self.assertIs(body["suggestedNextLater"], True)

    def test_asks_for_no_second_request_with_nothing_open(self):
        # The base fixtures give the member one open task: nothing of theirs is open now.
        TaskMaster.objects.filter(assignee=self.user).update(status="Closed")

        body = self.ok(suggested="later")

        self.assertEqual(body["suggestedNext"], [])
        self.assertIs(body["suggestedNextLater"], False)

    def test_an_app_that_sends_no_parameter_gets_the_whole_answer(self):
        task = self.make_task("Due", due_date=self.today())
        for params in ({}, {"suggested": "no such thing"}):
            body = self.ok(**params)
            self.assertNotIn("suggestedNextLater", body)
            self.assertEqual([r["taskId"] for r in body["suggestedNext"]], [task.task_id])


class TheSecondRequest(_Page):
    def test_refuses_what_the_first_refuses(self):
        future = (timezone.now() + timedelta(days=1)).isoformat()
        self.assertEqual(self.get(NEXT, since=future).status_code, 400)
        self.assertEqual(self.get(NEXT, since="not a date").status_code, 400)
        self.assertEqual(self.client.get(NEXT).status_code, 400)
        self.assertEqual(
            self.get(NEXT, team_id="00000000-0000-0000-0000-000000000000").status_code, 404
        )
        self.client.force_authenticate(user=None)
        self.assertIn(self.get(NEXT).status_code, (401, 403))

    def test_lists_nothing_from_a_project_i_am_not_in(self):
        private = ProjectMaster.objects.create(
            team=self.team,
            project_name="Private",
            code="PRV",
            owner=self.user2,
            project_system_user=self.user2,
        )
        ProjectMembers.objects.create(team=self.team, project=private, attendee=self.user2)
        self.make_task(
            "Secret",
            project=private,
            due_date=self.today() - timedelta(days=1),
        )
        self.assertEqual(self.ok(NEXT)["suggestedNext"], [])
        self.assertEqual(self.get(NEXT, project_id=private.project_id).status_code, 400)

    def test_never_moves_the_connected_app_stamp(self):
        before = timezone.now() - timedelta(days=3)
        MemberBriefingState.objects.create(user=self.user, team=self.team, last_briefing_at=before)
        self.ok(suggested="later")
        self.ok(NEXT)
        state = MemberBriefingState.objects.get(user=self.user, team=self.team)
        self.assertEqual(state.last_briefing_at, before)

    def test_query_count_does_not_grow_with_the_tasks(self):
        def seed(n):
            for i in range(n):
                self.busy(f"T{n}-{i}", per_day=1)

        seed(2)
        self.ok(NEXT)  # fills the per-day table
        with CaptureQueriesContext(connection) as small:
            self.ok(NEXT)
        seed(12)
        with CaptureQueriesContext(connection) as large:
            self.ok(NEXT)
        self.assertLessEqual(len(large), len(small) + 6, (len(small), len(large)))
