"""A request one test left open does not reach the next test (the shard-2 failure of CI run 47992344575).

Task webhook events are held in `webhook_enqueue._held` while a request runs and queued when it ends
(`request_finished`). The agent "ask" views stream their answer, and a test that does not read the
whole stream never sees `request_finished`: the thread's context stays open. 56 tests of five
modules did exactly that, and the next test in the same worker then had its events held in the dead
context and never queued: `test_milestone_move_queries` saw no webhook event at all.

`BaseAPITestCase` now closes the context before and after every test. These tests pin both halves
and the case that failed.
"""

from origin.services import webhook_enqueue
from origin.tests import test_milestone_move_queries as milestone_moves
from origin.tests.test_base import BaseAPITestCase


class ARequestLeftOpenDoesNotReachTheNextTest(BaseAPITestCase):
    def setUp(self):
        # What the test BEFORE this one left behind: a request that started and never finished.
        webhook_enqueue._held.set({})
        super().setUp()

    def test_a_test_starts_outside_any_request(self):
        self.assertIsNone(webhook_enqueue._held.get())

    def test_a_test_that_leaves_one_open_is_cleaned_up_after(self):
        webhook_enqueue._held.set({})  # as a stream nobody read to the end leaves it

        self.doCleanups()

        self.assertIsNone(webhook_enqueue._held.get())


class TheMilestoneMoveTestThatFailedInCi(milestone_moves.MilestoneMoveBatchTests):
    """Its own tests again, each now run right after a test that left a request open."""

    def setUp(self):
        webhook_enqueue._held.set({})
        super().setUp()
