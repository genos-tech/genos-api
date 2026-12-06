"""GitHub calls share one pooled session, not a new connection each (MIP-2754)."""

from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase

from origin.views.common import github_views


class PooledSessionTests(SimpleTestCase):
    def test_calls_go_through_the_shared_session(self):
        with patch.object(github_views._GITHUB_SESSION, "get", MagicMock()) as session_get:
            github_views._github_get_with_token("tok", "/user", {"a": 1}, timeout=4)
        session_get.assert_called_once()
        args, kwargs = session_get.call_args
        self.assertEqual(args[0], f"{github_views.GITHUB_API_BASE}/user")
        self.assertEqual(kwargs["timeout"], 4)
        self.assertEqual(kwargs["params"], {"a": 1})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tok")

    def test_a_replaced_requests_get_is_still_the_one_called(self):
        fake = MagicMock()
        with patch.object(requests, "get", fake):
            github_views._github_get_with_token("tok", "/user")
        fake.assert_called_once()

    def test_the_pool_keeps_enough_connections_for_the_fetch_workers(self):
        adapter = github_views._GITHUB_SESSION.get_adapter("https://api.github.com")
        self.assertGreaterEqual(adapter._pool_maxsize, github_views._FETCH_MAX_WORKERS)
