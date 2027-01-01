"""MIP-4098: `POST /api/v2/task/titleHint/`, the hint while somebody types the title of a new task."""

from __future__ import annotations

from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services import task_title_hint, throttles
from origin.services.milestone_service import create_milestone
from origin.tests.security_clock import MidMinute
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v2/task/titleHint/"
TYPED = "CSV export for the invoice list"


@override_settings(TASK_TITLE_HINT_ENABLED=True)
class TitleHint(MidMinute, BaseAPITestCase):
    clock_modules = (throttles,)  # the limit counts in fixed minutes

    def setUp(self):
        super().setUp()
        cache.clear()
        self.project = self._project("Office", "OFF", self.user)
        self.older = self._task("Export the invoice list as CSV")
        self.client.force_authenticate(user=self.user)

    def _project(self, name, code, owner):
        project = ProjectMaster.objects.create(
            team=self.team, project_name=name, code=code, owner=owner, project_system_user=owner
        )
        ProjectMembers.objects.get_or_create(team=self.team, project=project, attendee=owner)
        return project

    def _task(self, title, **extra):
        values = {"team": self.team, "project": self.project, "status": "Open"}
        return TaskMaster.objects.create(title=title, **{**values, **extra})

    def _post(self, title=TYPED, **more):
        body = {"projectId": self.project.project_id, "title": title, **more}
        return self.client.post(URL, body, format="json")

    def _hint(self, title=TYPED, **more):
        res = self._post(title, **more)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()["task"]

    def test_names_the_task_that_is_the_same_work(self):
        self.assertEqual(
            self._hint(),
            {
                "taskId": self.older.task_id,
                "displayId": self.older.display_id,
                "title": "Export the invoice list as CSV",
                "status": "Open",
                "customStatusId": None,
                "isMilestone": False,
            },
        )

    def test_says_nothing_without_a_strong_match(self):
        for title in ("Export the invoice", "Import the invoice list as CSV", "Dark mode", ""):
            with self.subTest(title=title):
                self.assertIsNone(self._hint(title))

    def test_the_unfinished_form_itself_is_not_named(self):
        self.older.delete()
        self._task(TYPED, is_init_task=True)
        self._task(TYPED, is_deleted=True)
        self.assertIsNone(self._hint())

    def test_where_the_new_task_goes_is_not_named(self):
        child = self._task("Billing", parent_task_id=self.older.task_id)
        for parent in (self.older, child):
            self.assertIsNone(self._hint(parentTaskId=parent.task_id))
        other = self._task("CSV export of the invoice list", status="WIP")
        self.assertEqual(self._hint(parentTaskId=child.task_id)["taskId"], other.task_id)

    def test_its_own_milestone_is_not_named_and_another_one_is(self):
        self.older.delete()
        milestone = create_milestone(
            self.project, reporter_id=self.user.id, title="Invoice list CSV export"
        )
        self.assertTrue(self._hint()["isMilestone"])
        self.assertIsNone(self._hint(milestoneId=milestone.milestone_id))

    def test_a_project_the_caller_is_not_on_reads_as_missing(self):
        theirs = self._project("Secret", "SEC", self.user2)
        self._task(TYPED, project=theirs)
        for project_id in (theirs.project_id, 987654321):
            res = self._post(projectId=project_id)
            self.assertEqual((res.status_code, res.json()), (404, {"error": "Project not found."}))
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assertEqual(self._post().status_code, 404)

    def test_a_task_of_another_project_is_not_named(self):
        theirs = self._project("Secret", "SEC", self.user2)
        TaskMaster.objects.filter(pk=self.older.pk).update(project=theirs)
        self.assertIsNone(self._hint())

    def test_signed_out(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(self._post().status_code, 401)

    def test_a_body_it_cannot_use(self):
        for more in (
            {"projectId": None},
            {"projectId": True},
            {"projectId": "1"},
            {"projectId": -1},
            {"projectId": 2**70},
            {"title": None},
            {"title": ["a"]},
        ):
            with self.subTest(more=more):
                self.assertEqual(self._post(**more).status_code, 400)
        # Where it goes only narrows the answer: one that is not an id is left out.
        self.assertIsNotNone(self._hint(parentTaskId="x", milestoneId=2**70))
        self.assertIsNone(self._hint("x" * 100_000))

    def test_what_a_pause_in_typing_costs(self):
        """No match: the membership, the team, the titles. A match adds one read of that task."""
        self._hint()  # what a first request alone reads
        for title, queries in (("Dark mode for reports", 3), (TYPED, 4), ("Add the", 2)):
            with self.subTest(title=title), CaptureQueriesContext(connection) as seen:
                self._hint(title)
            own = [q for q in seen.captured_queries if "origin_customuser" not in q["sql"][:40]]
            self.assertLessEqual(len(own), queries, [q["sql"][:200] for q in own])

    def test_the_limit_is_its_own(self):
        with mock.patch("origin.services.throttles.TitleHintThrottle.rate", "2/min"):
            self.assertEqual([self._post().status_code for _ in range(3)], [200, 200, 429])

    def test_the_config_names_it_only_while_it_is_on(self):
        config = "/api/v2/runtime-config/"
        self.assertIs(self.client.get(config).json()["task_title_hint"], True)
        with override_settings(TASK_TITLE_HINT_ENABLED=False):
            self.assertNotIn("task_title_hint", self.client.get(config).json())
            with mock.patch.object(task_title_hint, "hint_for_title") as asked:
                self.assertEqual(self._post().status_code, 404)
            asked.assert_not_called()
