"""A task's PR / branch lookup does not wait long for GitHub (MIP-2754)."""

from unittest.mock import patch

import requests

from origin.tests.test_github_link_fetch import FleetBase
from origin.views.common import github_views


class SlowGithubTests(FleetBase):
    def setUp(self):
        super().setUp()
        self.refreshes = []
        patcher = patch.object(github_views, "_spawn", self.refreshes.append)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.timeouts = []
        # A captured refresh holds one of the process's refresh slots until it runs.
        self.addCleanup(self.run_refreshes)

    def run_refreshes(self):
        while self.refreshes:
            self.refreshes.pop()()

    def slow(self, url, headers=None, params=None, timeout=None):
        self.timeouts.append(timeout)
        raise requests.Timeout

    def test_a_lookup_waits_only_the_short_timeout_and_answers(self):
        with patch.object(requests, "get", self.slow):
            self.assertEqual(self.pulls(self.client_a), [])
        self.assertEqual(self.timeouts, [github_views._LINK_TIMEOUT_SECONDS])

    def test_the_slow_list_is_fetched_again_off_the_request_with_the_long_timeout(self):
        with patch.object(requests, "get", self.slow):
            self.pulls(self.client_a)
        self.assertEqual(len(self.refreshes), 1)
        timeouts = []

        def answer(url, headers=None, params=None, timeout=None):
            timeouts.append(timeout)
            return self.world(url, headers=headers, params=params, timeout=timeout)

        with patch.object(requests, "get", answer):
            self.refreshes.pop()()
        self.assertEqual(timeouts, [github_views._GITHUB_TIMEOUT_SECONDS])
        before = len(self.world.threads)
        self.assertEqual(len(self.pulls(self.client_a)), 1)
        self.assertEqual(len(self.world.threads), before)

    def test_after_one_silence_old_prs_are_not_asked_for_one_by_one(self):
        self.link_old_pr()
        with patch.object(requests, "get", self.slow):
            self.pulls(self.client_a)
        self.assertEqual(len(self.timeouts), 1)

    def test_the_branch_list_is_an_error_not_an_empty_answer(self):
        with patch.object(requests, "get", self.slow):
            resp = self.client_a.get(
                "/api/v2/github/branches/for-task/", {"task_id": self.task.task_id}
            )
        self.assertEqual(resp.status_code, 504)

    def test_the_batch_names_the_tasks_it_could_not_look_at(self):
        with patch.object(requests, "get", self.slow):
            resp = self.client_a.get(
                "/api/v2/github/pulls/for-tasks/", {"task_ids": str(self.task.task_id)}
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["incomplete"], [str(self.task.task_id)])
