"""The worker recycle waits for a long request, up to a cap (MIP-2900)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from django.urls import reverse

from apis import gunicorn_conf as conf

THREADS = 16
LIMIT = 300


class TestRecycleDefer(SimpleTestCase):
    def setUp(self):
        conf._running.clear()
        conf._first_limit = None
        conf._waiting_since = None
        self.now = 1000.0
        patcher = mock.patch.object(conf.time, "monotonic", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.worker = SimpleNamespace(
            alive=True,
            nr=0,
            max_requests=LIMIT,
            cfg=SimpleNamespace(threads=THREADS),
            log=mock.Mock(),
        )

    def _request(self, path="/api/v2/health/"):
        """One request that starts and ends, counted the way gthread counts it."""
        conf.pre_request(self.worker, SimpleNamespace(path=path))
        self.worker.nr += 1
        if self.worker.nr >= self.worker.max_requests:
            self.worker.alive = False
        conf.post_request(self.worker, None, {}, None)

    def _hold(self, path):
        """A request that stays in flight, on its own thread id."""
        ident = object()
        with mock.patch.object(conf.threading, "get_ident", lambda: ident):
            conf.pre_request(self.worker, SimpleNamespace(path=path))
        self.worker.nr += 1
        return ident

    def _release(self, ident):
        with mock.patch.object(conf.threading, "get_ident", lambda: ident):
            conf.post_request(self.worker, None, {}, None)

    def _serve_until_recycle(self, at_most=5000):
        for _ in range(at_most):
            if not self.worker.alive:
                break
            self._request()
        return self.worker.nr

    def test_with_nothing_long_the_limit_is_unchanged(self):
        self.assertEqual(self._serve_until_recycle(), LIMIT)

    def test_a_running_answer_puts_the_recycle_off_until_it_ends(self):
        answer = self._hold("/api/v2/agent/ask/")
        for _ in range(LIMIT + 100):
            self._request()
        self.assertTrue(self.worker.alive)
        self._release(answer)
        served = self.worker.nr
        self.assertLessEqual(self._serve_until_recycle() - served, THREADS + 2)
        self.assertFalse(self.worker.alive)

    def test_the_answer_that_reaches_the_limit_is_not_cut(self):
        self.worker.nr = LIMIT - 1
        self._hold("/api/v2/agent/decide/")
        self.assertTrue(self.worker.nr < self.worker.max_requests)

    def test_any_other_request_counts_once_it_has_run_long_enough(self):
        self._hold("/api/v2/task/getTask/")
        self.now += conf.LONG_AFTER_S
        for _ in range(LIMIT + 50):
            self._request()
        self.assertTrue(self.worker.alive)

    def test_the_wait_ends_after_the_time_cap(self):
        self._hold("/api/v2/agent/ask/")
        for _ in range(LIMIT):
            self._request()
        self.now += conf.MAX_DEFER_S
        served = self.worker.nr
        self.assertLessEqual(self._serve_until_recycle() - served, THREADS + 2)
        self.assertFalse(self.worker.alive)

    def test_the_wait_ends_after_the_request_cap(self):
        self._hold("/api/v2/agent/ask/")
        served = self._serve_until_recycle()
        self.assertFalse(self.worker.alive)
        self.assertGreater(served, LIMIT + conf.MAX_EXTRA_REQUESTS - 2 * THREADS)
        self.assertLessEqual(served, LIMIT + conf.MAX_EXTRA_REQUESTS)

    def test_a_finished_request_is_forgotten(self):
        self._request("/api/v2/agent/ask/")
        self.assertEqual(conf._running, {})

    def test_the_stream_paths_are_the_real_routes(self):
        self.assertEqual(conf.STREAM_PATHS, {reverse("agent_ask"), reverse("agent_decide")})

    def test_production_loads_the_hooks(self):
        dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text()
        self.assertIn("--config python:apis.gunicorn_conf", dockerfile)
