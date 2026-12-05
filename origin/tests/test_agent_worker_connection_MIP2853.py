"""MIP-2853: the agent stream's worker thread closes the database connection it opened.

Left open, it stayed until a garbage collection happened to reach it. At the end of a test run
that could be after the test database was dropped, so a run with every test passing failed.
"""

from unittest import mock

from django.db import connections

from origin.search_engine.agent_views import _stream_ndjson
from origin.tests.test_base import BaseAPITestCase


class AgentWorkerConnectionTests(BaseAPITestCase):
    def _run(self, then):
        opened = []

        def worker_target(emit, cancel_event):
            connection = connections["default"]
            connection.ensure_connection()
            # Held here, so no garbage collection can close it for the code under test.
            opened.append((connection, connection.connection))
            then()

        list(_stream_ndjson(worker_target))
        self.assertEqual(len(opened), 1)
        return opened[0][1]

    def test_closed_once_the_stream_has_ended(self):
        self.assertTrue(self._run(lambda: None).closed)

    def test_closed_when_the_worker_fails(self):
        def fail():
            raise RuntimeError("boom")

        with mock.patch("origin.search_engine.agent_views.log_failure", return_value="ref") as log:
            raw = self._run(fail)
        log.assert_called_once()
        self.assertTrue(raw.closed)
