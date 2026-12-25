"""A client that leaves while the answer is being written.

The request is settled after the worker's last event, so the model call in hand is on the request's
cost record.
"""

import threading
import uuid
from unittest import mock

from django.db import connections
from django.test import SimpleTestCase

from origin.search_engine import spend_recorder
from origin.search_engine.agent_views import _stream_ndjson
from origin.search_engine.llm import spend
from origin.search_engine.models import AiCreditEntry, AiRequestCost, AiSpendEvent
from origin.tests.test_credit_enforcement import SHADOW_ONLY
from origin.tests.transaction_support import CheapFlushTransactionTestCase

MODULE = "origin.search_engine.agent_views"


def _model_call():
    spend.record_llm_call(
        spend.CallUsage(
            provider="gemini", model="gemini-4-neon", prompt_tokens=10_000, output_tokens=2_000
        )
    )


@SHADOW_ONLY
class LeftDuringTheFinalAnswerCostTests(CheapFlushTransactionTestCase):
    def test_the_call_in_hand_is_on_the_cost_record(self):
        kwargs = {"surface": "ask", "request_id": str(uuid.uuid4()), "user_id": str(uuid.uuid4())}
        spend_recorder.open_request(spend.SpendContext(**kwargs))
        release = threading.Event()
        finished = threading.Event()
        self.addCleanup(release.set)

        def worker_target(emit, cancel_event):
            try:
                with spend.spend_context(**kwargs):
                    emit({"type": "answer_delta", "text": "Two "})
                    release.wait(5)
                    emit({"type": "answer_delta", "text": "tasks."})
                    _model_call()
                    emit({"type": "done"})
            finally:
                connections.close_all()
                finished.set()

        stream = _stream_ndjson(worker_target, spend_kwargs=kwargs)
        next(stream)
        threading.Timer(0.2, release.set).start()
        stream.close()  # what the server does when a write finds the client gone
        row = AiRequestCost.objects.get(request_id=kwargs["request_id"])
        self.assertTrue(finished.wait(5))

        self.assertEqual(AiSpendEvent.objects.filter(request_id=kwargs["request_id"]).count(), 1)
        self.assertEqual(row.call_count, 1)
        self.assertGreater(row.computed_usd_micro, 0)
        self.assertEqual(row.result, AiRequestCost.RESULT_USER_CANCELLATION)
        self.assertEqual((row.charged_usd_micro, row.shadow_credits_milli), (0, 0))
        self.assertFalse(AiCreditEntry.objects.filter(request_id=kwargs["request_id"]).exists())


class LeftDuringTheFinalAnswerStreamTests(SimpleTestCase):
    def setUp(self):
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def test_the_request_is_settled_once_after_the_worker_ends(self):
        order = []

        def worker_target(emit, cancel_event):
            emit({"type": "answer_delta", "text": "Two "})
            self.release.wait(5)
            emit({"type": "tool_call_start", "step": 1, "tool_name": "search", "arguments": {}})
            order.append("model call recorded")

        with (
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
            next(stream)
            threading.Timer(0.1, self.release.set).start()
            stream.close()
        self.assertEqual(order, ["model call recorded", "request settled"])
        counted.assert_called_once_with("u", "asks")

    def test_a_worker_that_ends_on_the_empty_line_is_settled_without_waiting(self):
        def worker_target(emit, cancel_event):
            self.release.wait(5)

        with (
            mock.patch(f"{MODULE}.STREAM_KEEPALIVE_SECONDS", 0.01),
            mock.patch(f"{MODULE}.spend.SpendContext"),
            mock.patch(f"{MODULE}.spend_recorder.finish_request") as settled,
        ):
            stream = _stream_ndjson(worker_target, spend_kwargs={"request_id": "r"})
            self.assertEqual(next(stream), b"\n")
            threading.Timer(0.1, self.release.set).start()
            closer = threading.Thread(target=stream.close, daemon=True)
            closer.start()
            closer.join(5)
        self.assertFalse(closer.is_alive())
        settled.assert_called_once()

    def _close_over_a_step_that_never_ends(self, keepalive):
        def worker_target(emit, cancel_event):
            if keepalive > 1:
                emit({"type": "answer_delta", "text": "Two "})
            self.release.wait(30)

        with (
            mock.patch(f"{MODULE}.STREAM_KEEPALIVE_SECONDS", keepalive),
            mock.patch(f"{MODULE}.SETTLE_WAIT_SECONDS", 0.1),
            mock.patch(f"{MODULE}.spend.SpendContext"),
            mock.patch(f"{MODULE}.spend_recorder.finish_request") as settled,
        ):
            stream = _stream_ndjson(worker_target, spend_kwargs={"request_id": "r"})
            next(stream)
            closer = threading.Thread(target=stream.close, daemon=True)
            closer.start()
            closer.join(5)
        self.assertFalse(closer.is_alive())
        settled.assert_called_once()

    def test_a_step_that_never_ends_is_waited_for_only_so_long(self):
        self._close_over_a_step_that_never_ends(keepalive=15)

    def test_the_same_when_the_reader_is_found_gone_on_an_empty_line(self):
        self._close_over_a_step_that_never_ends(keepalive=0.01)
