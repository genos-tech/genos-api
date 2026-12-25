"""The PR column's batched endpoint also lists a task's recorded deliveries (MIP-3544).

The task page's Delivery section reads `TaskDelivery`, which is filled from a PR's branch name,
from "Closes" / "Part of" in its title or description, and by hand. The column must list the
same PRs, without one query or one GitHub call per row.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import ConnectedAccount
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_delivery_models import TaskDelivery
from origin.models.task.task_models import TaskMaster
from origin.services.task_delivery import sync_pull_request
from origin.tests.github_app_support import APP_SETTINGS, link_app_repo
from origin.tests.github_pull_fakes import pull, pulls_response
from origin.views.common.github_views import _tasks_for_pr

User = get_user_model()

GET = "origin.views.common.github_views._github_get"


@override_settings(**APP_SETTINGS)
class PullsForTasksDeliveriesTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.enterContext(
            patch("origin.views.common.github_views.get_valid_access_token", return_value="tok")
        )
        self.user = User.objects.create_user(
            username="pulls-delivery",
            email="pulls-delivery@test.com",
            password="testpass123",
            is_email_verified=True,
        )
        self.team = TeamMaster.objects.create(
            team_name="Delivery Team", team_email="delivery@team.com", owner=self.user
        )
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Genos Core",
            owner=self.user,
            project_system_user=self.user,
            code="GEN",
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.task = self._task(42)
        self.account = ConnectedAccount.objects.create(
            user=self.user,
            provider="github",
            provider_user_id="123",
            scopes=["repo"],
            access_token_encrypted="placeholder",
        )
        link_app_repo(self.team, "acme/rocket", linked_by=self.user)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _task(self, number, **extra):
        fields = {"team": self.team, "project": self.project, **extra}
        return TaskMaster.objects.create(
            assignee=self.user,
            reporter=self.user,
            title=f"Task {number}",
            status="Open",
            project_task_number=number,
            **fields,
        )

    def _delivery(self, task, number, state="open", **extra):
        fields = {
            "team": task.team,
            "repo_owner": "acme",
            "repo_name": "rocket",
            "branch": "some-fix",
            "pr_url": f"https://github.com/acme/rocket/pull/{number}",
            "pr_number": number,
            "pr_title": f"PR {number}",
            "source": "webhook",
            **extra,
        }
        return TaskDelivery.objects.create(task=task, state=state, **fields)

    def _pulls(self, *tasks):
        ids = ",".join(str(t.task_id) for t in tasks)
        resp = self.client.get(f"/api/v2/github/pulls/for-tasks/?task_ids={ids}")
        self.assertEqual(resp.status_code, 200)
        return resp.json()["pulls_by_task"]

    def _numbers(self, task):
        with patch(GET, return_value=pulls_response([])):
            return [p["number"] for p in self._pulls(task)[str(task.task_id)]]

    def test_a_pr_named_only_in_its_title_is_listed(self):
        pr = pull(7, "some-fix", owner="Acme", repo="Rocket", title="Part of GEN-42: a fix")
        sync_pull_request(
            owner="Acme",
            repo="Rocket",
            pr=pr,
            matched_tasks=_tasks_for_pr(pr, [self.team.team_id])[0],
            team_ids=[self.team.team_id],
        )
        with patch(GET, return_value=pulls_response([pr])):
            got = self._pulls(self.task)[str(self.task.task_id)]
        self.assertEqual(
            got,
            [
                {
                    "owner": "acme",
                    "repo": "rocket",
                    "branch": "some-fix",
                    "number": 7,
                    "html_url": "https://github.com/acme/rocket/pull/7",
                    "title": "Part of GEN-42: a fix",
                    "state": "open",
                    "draft": False,
                    "merged_at": None,
                }
            ],
        )

    def test_a_pr_found_both_ways_is_listed_once_with_the_live_answer(self):
        self._delivery(self.task, 7, branch="GEN-42-fix")
        live = pull(7, "GEN-42-fix", owner="Acme", repo="Rocket", draft=True)
        with patch(GET, return_value=pulls_response([live])):
            got = self._pulls(self.task)[str(self.task.task_id)]
        self.assertEqual([(p["number"], p["draft"]) for p in got], [(7, True)])

    def test_each_recorded_state_is_told_as_the_list_tells_it(self):
        when = timezone.now()
        self._delivery(self.task, 1, state="merged", merged_at=when)
        self._delivery(self.task, 2, state="merged")
        self._delivery(self.task, 3, state="closed")
        self._delivery(self.task, 4, state="unknown")
        with patch(GET, return_value=pulls_response([])):
            got = {p["number"]: p for p in self._pulls(self.task)[str(self.task.task_id)]}
        self.assertEqual(got[1]["state"], "closed")
        self.assertIsNotNone(got[1]["merged_at"])
        self.assertIsNotNone(got[2]["merged_at"])
        self.assertEqual((got[3]["state"], got[3]["merged_at"]), ("closed", None))
        self.assertEqual((got[4]["state"], got[4]["merged_at"]), ("unknown", None))

    def test_a_branch_with_no_pr_is_not_a_pr(self):
        self._delivery(self.task, 1, state="branch", pr_url=None, pr_number=None)
        self.assertEqual(self._numbers(self.task), [])

    def test_listed_without_a_github_connection_as_the_task_page_does(self):
        self.account.delete()
        self._delivery(self.task, 7)
        self.assertEqual(self._numbers(self.task), [7])

    def test_listed_for_a_task_without_a_display_id(self):
        orphan = self._task(None, project=None)
        self._delivery(orphan, 7)
        self.assertEqual(self._numbers(orphan), [7])

    def test_only_tasks_the_caller_can_open(self):
        owner = User.objects.create_user(
            username="other", email="other@test.com", password="testpass123"
        )
        team = TeamMaster.objects.create(
            team_name="Other", team_email="other@team.com", owner=owner
        )
        theirs = self._task(1, team=team, project=None)
        self._delivery(theirs, 7)
        self.assertEqual(self._numbers(theirs), [])

    def test_a_row_stamped_with_another_team_is_left_out(self):
        other = TeamMaster.objects.create(
            team_name="Other", team_email="other@team.com", owner=self.user
        )
        self._delivery(self.task, 7, team=other)
        self._delivery(self.task, 8, team=None)
        self.assertEqual(self._numbers(self.task), [8])

    def test_queries_and_github_calls_do_not_grow_with_rows(self):
        def cost(tasks):
            cache.clear()
            with patch(GET, return_value=pulls_response([])) as get:
                with CaptureQueriesContext(connection) as queries:
                    got = self._pulls(*tasks)
            self.assertTrue(all(len(v) == 2 for v in got.values()))
            return len(queries), get.call_count

        tasks = []
        for i in range(12):
            task = self._task(100 + i)
            self._delivery(task, 1000 + 2 * i)
            self._delivery(task, 1001 + 2 * i, state="merged")
            tasks.append(task)
        self.assertEqual(cost(tasks[:2]), cost(tasks))
