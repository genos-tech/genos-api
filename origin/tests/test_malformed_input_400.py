"""Malformed input answers 400 (or 404), never a 500 (MIP-2690).

One test per route. The client does not re-raise server errors, so a 500 shows as a status.
"""

import json

from django.test import override_settings
from rest_framework.test import APIClient

from origin.models.chat.todo_models import ToDoCategory
from origin.models.common.user_models import ConnectedAccount
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase


class MalformedInputTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient(raise_request_exception=False)
        self.authenticate()
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="P", owner=self.user, project_system_user=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="T", status="Open", reporter=self.user
        )

    def _below_500(self, response):
        self.assertLess(response.status_code, 500, getattr(response, "data", response.content))
        self.assertGreaterEqual(response.status_code, 400)

    @override_settings(GITHUB_WEBHOOK_SECRET="s" * 24)
    def test_github_webhook_repository_that_is_not_an_object(self):
        for repository in ("x", ["x"], 5, True):
            with self.subTest(repository=repository):
                response = APIClient(raise_request_exception=False).post(
                    "/api/v2/github/webhook/",
                    data=json.dumps({"repository": repository}),
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 401)

    def test_payload_repo_ignores_a_repository_that_is_not_an_object(self):
        from origin.views.common.github_views import _payload_repo

        self.assertIsNone(_payload_repo({"repository": "x"}))
        self.assertIsNone(_payload_repo({"repository": ["a"]}))
        self.assertEqual(_payload_repo({"repository": {"full_name": "o/r"}}), ("o", "r"))

    def test_get_task_with_a_task_id_that_is_not_a_number(self):
        response = self.client.get(
            "/api/v2/task/getTask/",
            {
                "team_id": str(self.team.team_id),
                "project_id": self.project.project_id,
                "task_id": "abc",
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_get_task_with_a_project_id_that_is_not_a_number(self):
        response = self.client.get(
            "/api/v2/task/getTask/",
            {
                "team_id": str(self.team.team_id),
                "project_id": "abc",
                "task_id": self.task.task_id,
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_team_tasks_search_with_numbers_that_are_not_numbers(self):
        base = {"team_id": str(self.team.team_id), "statuses": "open", "top_n": "5"}
        for override in ({"project_id": "abc"}, {"top_n": "abc"}):
            with self.subTest(override=override):
                params = {"project_id": self.project.project_id, **base, **override}
                response = self.client.get("/api/v2/search/teamTasks/", params)
                self.assertEqual(response.status_code, 400)

    def test_todo_groups_with_dates_that_are_not_dates(self):
        for params in ({"from": "abc"}, {"to": "abc"}, {"from": "abc", "to": "abc"}):
            with self.subTest(params=params):
                response = self.client.get(
                    "/api/v2/todo/groups/", {"team_id": str(self.team.team_id), **params}
                )
                self.assertEqual(response.status_code, 400)

    def test_todo_category_patch_with_junk(self):
        category = ToDoCategory.objects.create(team=self.team, user=self.user, name="c")
        url = f"/api/v2/todo/categories/{category.category_id}/"
        for body in (
            {"sort_order": "abc"},
            {"sort_order": [1]},
            {"name": ["x"]},
            {"name": 5},
            {"name": "x" * 500},
        ):
            with self.subTest(body=body):
                self._below_500(self.client.patch(url, body, format="json"))
        self._below_500(self.client.patch(url, ["not", "an", "object"], format="json"))

    def _connect_google(self):
        ConnectedAccount.objects.create(
            user=self.user,
            provider="google",
            provider_user_id="sub-1",
            provider_email="a@example.com",
            scopes="https://www.googleapis.com/auth/calendar",
            access_token_encrypted="placeholder",
            is_login_identity=True,
        )

    def test_calendar_events_with_an_account_id_that_is_not_an_id(self):
        for connected in (False, True):
            if connected:
                self._connect_google()
            with self.subTest(connected=connected):
                self._below_500(
                    self.client.get("/api/v2/calendar/events/", {"account_id": "abc"})
                )
                self._below_500(
                    self.client.post(
                        "/api/v2/calendar/events/", {"account_id": "abc"}, format="json"
                    )
                )
                self._below_500(
                    self.client.get("/api/v2/calendar/events/e1/", {"account_id": "abc"})
                )
                self._below_500(
                    self.client.patch(
                        "/api/v2/calendar/events/e1/", {"account_id": "abc"}, format="json"
                    )
                )
                self._below_500(
                    self.client.delete("/api/v2/calendar/events/e1/", {"account_id": "abc"})
                )
                self._below_500(
                    self.client.post(
                        "/api/v2/calendar/events/", {"account_id": ["x"]}, format="json"
                    )
                )

