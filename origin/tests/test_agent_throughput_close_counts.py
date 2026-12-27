"""The three throughput tools must count closes from STATUS rows.

`TaskActivityActionType.CLOSED` is declared in the enum but **no emitter
writes it**: closing a task goes through the generic field-diff loop in
`task_signals.py`, which records `action_type='status_changed'` with the
new status in `new_value`. Filtering on `action_type=CLOSED` therefore
reports zero closes forever, which is what `get_task_throughput_stats`,
`get_my_throughput` and `get_top_task_closers` all used to do — while
`TaskVelocityView`, reading the same rows, reported the real number.

So the tests here deliberately seed closes the way the *signal* does,
never the way the old code read them. Each one would pass trivially
against a `CLOSED`-filtering implementation only if it also seeded
`CLOSED` rows — so every close below goes in as a STATUS row, and a
regression to `action_type=CLOSED` turns these red.

What's pinned (the rule is in `task_closes.py`, MIP-4094):
  * a status transition into Closed counts as a close;
  * one into Deleted does not, and a task deleted after its close stops
    counting; a milestone's own row never counts;
  * a transition to a NON-closed status (WIP / Blocked / Open) does not,
    and does not leak into bucketed output as a spurious empty bucket;
  * close, reopen, close is ONE finished task, on the day of its last
    close; a task that is open again is none;
  * a dead `action_type='closed'` row is NOT counted;
  * `get_my_throughput`'s `recently_closed` list resolves real tasks;
  * a close is the assignee's, also when nobody pressed Close (a merged
    pull request writes no actor).

`ts_created_at` is `auto_now_add`, so it's forced afterwards with a
queryset `.update()`, same approach as `test_task_velocity_view`. Task
creation emits its own signal rows, so the audit table is cleared before
each test seeds its own.
"""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.get_my_throughput import GET_MY_THROUGHPUT
from origin.search_engine.agent.tools.get_task_throughput_stats import GET_TASK_THROUGHPUT_STATS
from origin.search_engine.agent.tools.get_top_task_closers import GET_TOP_TASK_CLOSERS

from .test_base import BaseAPITestCase


class ThroughputCloseCountTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Throughput Project",
            owner=self.user,
            project_system_user=self.user,
        )
        # All three tools scope to the caller's ProjectMembers rows.
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.task_a = TaskMaster.objects.create(
            team=self.team, project=self.project, title="A", status="Open", assignee=self.user
        )
        self.task_b = TaskMaster.objects.create(
            team=self.team, project=self.project, title="B", status="Open", assignee=self.user
        )
        # Drop the signal-generated CREATED rows so each test controls
        # its own audit trail.
        TaskActivity.objects.all().delete()
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _activity(self, task, action, *, days_ago=1, new_value=None, actor=None):
        row = TaskActivity.objects.create(
            team=self.team,
            project=self.project,
            task=task,
            actor=self.user if actor is None else actor,
            action_type=action,
            field_name="status" if action == TaskActivityActionType.STATUS else None,
            new_value=new_value,
        )
        TaskActivity.objects.filter(pk=row.pk).update(
            ts_created_at=timezone.now() - timedelta(days=days_ago)
        )
        return row

    def _close(self, task, *, days_ago=1, status="Closed", actor=None):
        """Seed a status change the way `task_signals` records one, the task's own status too."""
        TaskMaster.objects.filter(pk=task.pk).update(status=status)
        return self._activity(
            task,
            TaskActivityActionType.STATUS,
            days_ago=days_ago,
            new_value=status,
            actor=actor,
        )

    def _stats(self, **args):
        return GET_TASK_THROUGHPUT_STATS.run({"days": 30, **args}, self.ctx)

    def _mine(self, **args):
        return GET_MY_THROUGHPUT.run({"days": 30, **args}, self.ctx)

    def _closers(self, **args):
        return GET_TOP_TASK_CLOSERS.run({"days": 30, **args}, self.ctx)

    # ------------------------------------------------------------------
    # the bug: a real close must be counted
    # ------------------------------------------------------------------
    def test_status_change_to_closed_counts_as_a_close(self):
        self._close(self.task_a)

        self.assertEqual(self._stats()["closed_total"], 1)
        self.assertEqual(self._mine()["closed_total"], 1)
        self.assertEqual(self._closers()["closers"][0]["closed_count"], 1)

    def test_a_deleted_task_is_neither_closed_nor_created(self):
        """ "Delete task" writes the status `Deleted` with `is_deleted` still off."""
        self._activity(self.task_a, TaskActivityActionType.CREATED, days_ago=9)
        self._close(self.task_a, status="Deleted")
        # Finished first, deleted later: gone from the count as well.
        self._close(self.task_b, days_ago=5)
        self._close(self.task_b, status="Deleted")

        for numbers in (self._stats(), self._mine()):
            self.assertEqual((numbers["created_total"], numbers["closed_total"]), (0, 0))
        self.assertEqual(self._closers()["closers"], [])

    def test_a_milestones_own_row_is_not_a_task(self):
        TaskMaster.objects.filter(pk=self.task_a.pk).update(is_milestone=True)
        self._activity(self.task_a, TaskActivityActionType.CREATED, days_ago=9)
        self._close(self.task_a)

        for numbers in (self._stats(), self._mine()):
            self.assertEqual((numbers["created_total"], numbers["closed_total"]), (0, 0))
        self.assertEqual(self._closers()["closers"], [])

    def test_dead_closed_action_type_is_not_counted(self):
        """No emitter writes `action_type='closed'`.

        Counting it as well would double-count the day someone wires an
        emitter up, since that emitter would still write the STATUS row.
        """
        self._activity(self.task_a, TaskActivityActionType.CLOSED, new_value="Closed")

        self.assertEqual(self._stats()["closed_total"], 0)
        self.assertEqual(self._mine()["closed_total"], 0)
        self.assertEqual(self._closers()["closers"], [])

    # ------------------------------------------------------------------
    # non-closes must stay out
    # ------------------------------------------------------------------
    def test_non_closing_status_changes_are_not_closes(self):
        self._close(self.task_a, status="WIP")
        self._close(self.task_a, status="Blocked")
        self._close(self.task_b, status="Open")

        self.assertEqual(self._stats()["closed_total"], 0)
        self.assertEqual(self._mine()["closed_total"], 0)
        self.assertEqual(self._closers()["closers"], [])

    def test_non_closing_status_changes_do_not_create_empty_buckets(self):
        """A WIP transition is neither a creation nor a close.

        It must not widen the base queryset, or a bucketed response grows
        `created: 0, closed: 0` buckets on days when nothing happened —
        which reads to the model as "we looked, and that day was empty".
        """
        self._close(self.task_a, days_ago=5, status="WIP")
        self._activity(self.task_b, TaskActivityActionType.CREATED, days_ago=2)

        buckets = self._stats(bucket="day")["buckets"]

        self.assertEqual(len(buckets), 1)
        self.assertEqual(buckets[0]["created"], 1)
        self.assertEqual(buckets[0]["closed"], 0)

    def test_other_action_types_are_ignored(self):
        self._activity(self.task_a, TaskActivityActionType.PRIORITY, new_value="High")
        self._activity(self.task_a, TaskActivityActionType.ASSIGNEE)
        self._activity(self.task_a, TaskActivityActionType.COMMENT_ADDED)

        stats = self._stats()
        self.assertEqual(stats["created_total"], 0)
        self.assertEqual(stats["closed_total"], 0)

    # ------------------------------------------------------------------
    # the property these tools read the audit log FOR
    # ------------------------------------------------------------------
    def test_a_task_closed_twice_counts_once_on_its_last_close(self):
        self._close(self.task_a, days_ago=10)
        self._close(self.task_a, days_ago=5, status="Open")  # reopened
        self._close(self.task_a, days_ago=1)

        self.assertEqual(self._stats()["closed_total"], 1)
        mine = self._mine(bucket="day")
        self.assertEqual(mine["closed_total"], 1)
        # The buckets add up to the total, and the list names the task once.
        self.assertEqual([b["closed"] for b in mine["buckets"]], [1])
        self.assertEqual(len(mine["recently_closed"]), 1)
        self.assertEqual(self._closers()["closers"][0]["closed_count"], 1)

    def test_a_task_that_is_open_again_is_not_finished(self):
        self._close(self.task_a, days_ago=5)
        self._close(self.task_a, days_ago=1, status="Open")

        self.assertEqual(self._stats()["closed_total"], 0)
        self.assertEqual(self._mine()["closed_total"], 0)

    # ------------------------------------------------------------------
    # created vs closed stay distinguishable
    # ------------------------------------------------------------------
    def test_created_and_closed_are_counted_separately(self):
        self._activity(self.task_a, TaskActivityActionType.CREATED, days_ago=9)
        self._activity(self.task_b, TaskActivityActionType.CREATED, days_ago=8)
        self._close(self.task_a, days_ago=2)

        stats = self._stats()
        self.assertEqual(stats["created_total"], 2)
        self.assertEqual(stats["closed_total"], 1)
        self.assertIn("2 created, 1 closed (net +1)", stats["__summary__"])

    # ------------------------------------------------------------------
    # per-tool specifics
    # ------------------------------------------------------------------
    def test_my_throughput_lists_recently_closed_tasks(self):
        self._close(self.task_a, days_ago=3)
        self._close(self.task_b, days_ago=1)

        recent = self._mine()["recently_closed"]

        self.assertEqual([r["title"] for r in recent], ["B", "A"])  # newest first
        self.assertEqual(recent[0]["display_id"], self.task_b.display_id)
        self.assertEqual(recent[0]["project_name"], "Throughput Project")

    def test_a_close_is_the_assignees_whoever_made_it(self):
        other = self._other_member()
        TaskMaster.objects.filter(pk=self.task_b.pk).update(assignee=other)
        self._close(self.task_a, actor=other)  # mine, closed by someone else
        self._close(self.task_b)  # theirs, closed by me

        self.assertEqual([r["title"] for r in self._mine()["recently_closed"]], ["A"])
        self.assertEqual(self._mine()["closed_total"], 1)
        self.assertEqual(self._stats()["closed_total"], 2)  # workspace-wide
        self.assertEqual(
            {c["username"]: c["closed_count"] for c in self._closers()["closers"]},
            {self.user.username: 1, other.username: 1},
        )

    def test_a_close_by_a_merged_pull_request_is_the_assignees(self):
        """The webhook closes the task with no signed-in user, so the row has no actor."""
        row = self._close(self.task_a)
        TaskActivity.objects.filter(pk=row.pk).update(actor=None)

        self.assertEqual(self._mine()["closed_total"], 1)
        self.assertEqual(self._closers()["closers"][0]["username"], self.user.username)

    def test_a_task_of_nobody_counts_in_the_total_only(self):
        TaskMaster.objects.filter(pk=self.task_a.pk).update(assignee=None)
        self._close(self.task_a)

        self.assertEqual(self._stats()["closed_total"], 1)
        self.assertEqual(self._mine()["closed_total"], 0)
        self.assertEqual(self._closers()["closers"], [])

    def test_created_is_still_who_created_it(self):
        other = self._other_member()
        self._activity(self.task_a, TaskActivityActionType.CREATED, actor=other)
        self._activity(self.task_b, TaskActivityActionType.CREATED)

        self.assertEqual(self._mine()["created_total"], 1)

    def test_one_query_per_number(self):
        """The rule costs no extra query: totals, buckets, the list (and what the scope reads)."""
        self._close(self.task_a)
        with CaptureQueriesContext(connection) as captured:
            self._mine(bucket="day")
        reads = [q for q in captured.captured_queries if "origin_taskactivity" in q["sql"]]
        self.assertEqual(len(reads), 3)

    # ------------------------------------------------------------------
    # window
    # ------------------------------------------------------------------
    def test_closes_outside_the_window_are_excluded(self):
        self._close(self.task_a, days_ago=40)
        self._close(self.task_b, days_ago=2)

        self.assertEqual(GET_TASK_THROUGHPUT_STATS.run({"days": 7}, self.ctx)["closed_total"], 1)
        self.assertEqual(GET_MY_THROUGHPUT.run({"days": 7}, self.ctx)["closed_total"], 1)

    # ------------------------------------------------------------------
    def _other_member(self):
        from django.contrib.auth import get_user_model

        other = get_user_model().objects.create_user(
            email="closer2@example.com", username="Closer Two", password="x"
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=other)
        return other
