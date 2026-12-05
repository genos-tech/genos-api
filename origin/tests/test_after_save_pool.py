"""The after-save thread pool (MIP-2731): order per key, bounded queues, and which pushes use it.

The pool is switched on here only; every other test runs after-save work on its own thread.
No database rows and no network: the jobs are plain functions.
"""

import os
import threading
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from apis.request_id import bind_request_id, current_request_id, reset_request_id
from origin.services import after_save, realtime_push

WAIT_S = 5


@override_settings(AFTER_SAVE_THREADS=True)
class PoolTests(SimpleTestCase):
    def setUp(self):
        after_save._reset()
        # The workers close their own connections; no database is involved here.
        patcher = mock.patch.object(after_save, "connections")
        self.connections = patcher.start()
        self.addCleanup(patcher.stop)
        self.gate = threading.Event()
        # Cleanups run last first: release held jobs, let them finish, forget the threads.
        self.addCleanup(after_save._reset)
        self.addCleanup(after_save.drain, WAIT_S)
        self.addCleanup(self.gate.set)

    def _hold(self, lane, key):
        """Occupy the worker of `key` until `self.gate` is set."""
        running = threading.Event()

        def job():
            running.set()
            self.gate.wait(WAIT_S)

        after_save.submit(lane, key, job)
        self.assertTrue(running.wait(WAIT_S))

    def test_submit_does_not_wait_for_the_job(self):
        done = []
        self._hold(after_save.CALENDAR, "a")
        after_save.submit(after_save.CALENDAR, "a", done.append, 1)
        self.assertEqual(done, [])
        self.assertFalse(after_save.drain(0.05))
        self.gate.set()
        self.assertTrue(after_save.drain(WAIT_S))
        self.assertEqual(done, [1])

    def test_one_key_runs_in_order(self):
        done = []
        for n in range(200):
            after_save.submit(after_save.LIVE, "chat:1", done.append, n)
        self.assertTrue(after_save.drain(WAIT_S))
        self.assertEqual(done, list(range(200)))

    def test_a_busy_lane_does_not_hold_up_another(self):
        ran = threading.Event()
        self._hold(after_save.CALENDAR, "a")
        after_save.submit(after_save.LIVE, "a", ran.set)
        self.assertTrue(ran.wait(WAIT_S))

    def test_a_full_queue_drops_the_job(self):
        done = []
        small = after_save.Lane(threads=1, queue_size=1, max_age_s=None)
        with mock.patch.dict(after_save.LANES, {after_save.CALENDAR: small}):
            self._hold(after_save.CALENDAR, "a")
            after_save.submit(after_save.CALENDAR, "a", done.append, 1)
            with self.assertLogs("origin.services.after_save", "WARNING") as logs:
                after_save.submit(after_save.CALENDAR, "a", done.append, 2)
            self.gate.set()
            self.assertTrue(after_save.drain(WAIT_S))
        self.assertEqual(done, [1])
        self.assertIn("queue full", logs.output[0])

    def test_a_live_update_that_waited_too_long_is_dropped(self):
        done = []
        stale = after_save.Lane(threads=1, queue_size=10, max_age_s=-1.0)
        with mock.patch.dict(after_save.LANES, {after_save.LIVE: stale}):
            with self.assertLogs("origin.services.after_save", "WARNING"):
                after_save.submit(after_save.LIVE, "a", done.append, 1)
                self.assertTrue(after_save.drain(WAIT_S))
        self.assertEqual(done, [])

    def test_a_removal_is_never_dropped(self):
        done = []
        tight = after_save.Lane(threads=1, queue_size=0, max_age_s=-1.0)
        with mock.patch.dict(after_save.LANES, {after_save.LIVE: tight}):
            after_save.submit_removal(after_save.LIVE, "a", done.append, 1)
            self.assertTrue(after_save.drain(WAIT_S))
        self.assertEqual(done, [1])

    def test_a_failing_job_is_logged_and_the_worker_goes_on(self):
        done = []

        def fail():
            raise ValueError("private text")

        with self.assertLogs("origin.services.after_save", "WARNING") as logs:
            after_save.submit(after_save.CALENDAR, "a", fail)
            after_save.submit(after_save.CALENDAR, "a", done.append, 1)
            self.assertTrue(after_save.drain(WAIT_S))
        self.assertEqual(done, [1])
        self.assertIn("ValueError", logs.output[0])
        self.assertNotIn("private text", logs.output[0])

    def test_connections_are_closed_after_each_job(self):
        for n in range(3):
            after_save.submit(after_save.CALENDAR, "a", lambda: None)
        self.assertTrue(after_save.drain(WAIT_S))
        self.assertEqual(self.connections.close_all.call_count, 3)

    def test_a_job_keeps_the_request_id(self):
        seen = []
        token = bind_request_id("req-1")
        try:
            after_save.submit(after_save.CALENDAR, "a", lambda: seen.append(current_request_id()))
        finally:
            reset_request_id(token)
        self.assertTrue(after_save.drain(WAIT_S))
        self.assertEqual(seen, ["req-1"])

    def test_another_process_starts_its_own_threads(self):
        after_save.submit(after_save.CALENDAR, "a", lambda: None)
        first = after_save._queues[after_save.CALENDAR]
        with mock.patch.object(after_save.os, "getpid", return_value=os.getpid() + 1):
            after_save.submit(after_save.CALENDAR, "a", lambda: None)
            self.assertIsNot(after_save._queues[after_save.CALENDAR], first)

    def test_without_threads_the_job_runs_at_once(self):
        done = []
        with override_settings(AFTER_SAVE_THREADS=False):
            after_save.submit(after_save.CALENDAR, "a", done.append, threading.get_ident())
        self.assertEqual(done, [threading.get_ident()])


@override_settings(SOCKETS_INTERNAL_URL="http://sockets.test", SOCKETS_INTERNAL_SECRET="s" * 32)
class WhichPushesWaitTests(TestCase):
    def _submitted(self, push):
        with mock.patch.object(after_save, "submit") as submit:
            with mock.patch.object(realtime_push, "_post", return_value=True) as post:
                with self.captureOnCommitCallbacks(execute=True):
                    push()
        return submit, post

    def test_a_live_update_goes_to_the_pool(self):
        submit, post = self._submitted(lambda: realtime_push.push_todo_changed("u1"))
        post.assert_not_called()
        self.assertEqual(submit.call_args.args[:3], (after_save.LIVE, "user:u1", post))

    def test_cutting_off_access_stays_on_the_request(self):
        submit, post = self._submitted(lambda: realtime_push.push_user_disconnect("u1"))
        submit.assert_not_called()
        post.assert_called_once()
