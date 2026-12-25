"""A task's branch / PR lookup: how many queries it makes, and how long it waits for GitHub
in all (MIP-2989)."""

from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.common.team_models import TeamMembers
from origin.models.task.task_models import TaskMaster
from origin.tests import test_github_pulls_for_task as _single
from origin.tests.github_app_support import APP_SETTINGS
from origin.tests.github_pull_fakes import pulls_response
from origin.views.common import github_views


@override_settings(**APP_SETTINGS)
class TestGithubLinkQueries(TestCase):
    setUp = _single.TestPullsForTaskView.setUp
    tearDown = _single.TestPullsForTaskView.tearDown

    def queries(self, url: str) -> int:
        with patch.object(github_views, "_github_get", return_value=pulls_response([])):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(url).status_code, 200)
        return len(ctx)

    def test_one_task(self):
        # The task (access checked in the same query), the accounts, the person's teams, the
        # repositories the App lists for them.
        self.assertEqual(self.queries(self.url), 4)
        self.assertEqual(
            self.queries(f"/api/v2/github/branches/for-task/?task_id={self.task.task_id}"), 4
        )

    def test_a_batch_does_not_grow_with_the_number_of_tasks(self):
        TeamMembers.objects.create(team=self.team, attendee=self.user)
        ids = [self.task.task_id]
        ids += [
            TaskMaster.objects.create(
                team=self.team,
                project=self.project,
                assignee=self.user,
                reporter=self.user,
                title=f"Task {n}",
                status="Open",
                project_task_number=100 + n,
            ).task_id
            for n in range(10)
        ]
        url = f"/api/v2/github/pulls/for-tasks/?task_ids={','.join(map(str, ids))}"
        # As above, and one for all the tasks' recorded PRs (MIP-3544).
        self.assertEqual(self.queries(url), 5)

    def test_the_calls_of_one_request_share_one_wait(self):
        credentials = github_views._CredentialSet(self.user)
        credential = credentials.for_repo("acme", "rocket")
        credential.link_timeout = github_views._LINK_TIMEOUT_SECONDS
        clock = [1000.0]
        with (
            patch.object(github_views.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(github_views, "_github_get_with_token") as call,
        ):
            credential.resolve()
            for expected in (4, 3.0):
                github_views._github_get(credential, "/x")
                self.assertEqual(call.call_args.kwargs["timeout"], expected)
                clock[0] += 3
            answer = github_views._github_get(credential, "/x")
        self.assertEqual(call.call_count, 2)  # the third is not started
        self.assertIsInstance(answer, github_views._TimedOut)
        self.assertTrue(credential.gave_up)
