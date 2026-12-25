"""The answer stream says it is alive while a step takes long.

One empty line after `STREAM_KEEPALIVE_SECONDS` of silence: no event, and every NDJSON reader
skips it. A client found gone by it is acted on at the next event, so the step in hand is counted
and settled with its request.
"""

import json
import threading
from unittest import mock

from django.test import SimpleTestCase

from origin.search_engine.agent_views import _stream_ndjson

MODULE = "origin.search_engine.agent_views"


class StreamKeepaliveTests(SimpleTestCase):
    def setUp(self):
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def _events(self, chunks):
        return [json.loads(line) for line in b"".join(chunks).decode().splitlines() if line]

    def test_a_long_step_is_filled_with_empty_lines_and_the_events_are_unchanged(self):
        def worker_target(emit, cancel_event):
            self.release.wait(5)
            emit({"type": "answer_delta", "text": "Two tasks."})
            emit({"type": "done"})

        with mock.patch(f"{MODULE}.STREAM_KEEPALIVE_SECONDS", 0.01):
            stream = _stream_ndjson(worker_target)
            self.assertEqual([next(stream), next(stream)], [b"\n", b"\n"])
            self.release.set()
            events = self._events(stream)
        self.assertEqual([e["type"] for e in events], ["answer_delta", "done"])

    def test_events_that_keep_coming_need_no_empty_line(self):
        def worker_target(emit, cancel_event):
            emit({"type": "done"})

        chunks = list(_stream_ndjson(worker_target))
        self.assertEqual(len(chunks), 1)
        self.assertEqual(self._events(chunks)[0]["type"], "done")

    def test_a_client_gone_during_a_step_is_settled_after_it(self):
        order = []
        seen = {}

        def worker_target(emit, cancel_event):
            self.release.wait(5)
            seen["cancel"] = cancel_event
            seen["cancelled_during_the_step"] = cancel_event.is_set()
            order.append("model call recorded")
            emit({"type": "tool_call_start", "step": 1, "tool_name": "search", "arguments": {}})

        with (
            mock.patch(f"{MODULE}.STREAM_KEEPALIVE_SECONDS", 0.01),
            mock.patch(f"{MODULE}.spend.SpendContext"),
            mock.patch(
                f"{MODULE}.spend_recorder.finish_request",
                side_effect=lambda *a, **k: order.append("request settled"),
            ),
            mock.patch(f"{MODULE}.increment_usage") as counted,
        ):
            stream = _stream_ndjson(
                worker_target,
                spend_kwargs={"request_id": "r"},
                user_id_for_quota="u",
                quota_keys=["asks"],
            )
            self.assertEqual(next(stream), b"\n")
            threading.Timer(0.1, self.release.set).start()
            stream.close()  # what the server does when a write finds the client gone
        self.assertEqual(order, ["model call recorded", "request settled"])
        self.assertFalse(seen["cancelled_during_the_step"])
        self.assertTrue(seen["cancel"].is_set())
        counted.assert_called_once_with("u", "asks")
