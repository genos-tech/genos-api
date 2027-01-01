"""MIP-4231, MIP-4232: which other AI sessions are on the work in an MCP answer.

Pinned: a milestone's summary and its own task name at most 5 of its tasks and count the rest; a
search result, a task list and a duplicate of a new task carry a short `recent_agent`; nothing is
added when there is nothing to say; a teammate's agent shows from writes only; a task the caller
may not open is neither named nor counted; the caller's own session is left out; the number of
queries does not grow with the number of items; a task filed minutes ago is found as a duplicate.
"""

from __future__ import annotations

import os
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.utils import timezone

from origin.models.common.agent_call_models import AgentCall
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext
from origin.services import agent_calls
from origin.services import task_duplicates as duplicates
from origin.services.milestone_service import create_milestone
from origin.tests.test_mcp_endpoint import McpBase
from origin.tests.test_mcp_task_organize_suggestions import _Board
from origin.tests.test_task_presence import RUN_A, RUN_B, TaskPresenceBase
from origin.views.public.mcp import task_presence as mcp_presence


class _Marks(TaskPresenceBase):
    def setUp(self):
        super().setUp()
        self.milestone = create_milestone(
            self.project,
            title="Launch",
            reporter_id=self.user.id,
        )
        for task in (self.task, self.other_task):
            self._file(task)
        self.ctx = ToolContext(team_id=self.team_id, user_id=str(self.user.id), surface="mcp")

    def _file(self, task):
        TaskMaster.objects.filter(task_id=task.task_id).update(
            milestone=self.milestone, parent_task_id=self.milestone.task_id
        )
        task.refresh_from_db()
        return task

    def _on_milestone(self, user, *, op="write", run=RUN_B, minutes_ago=1):
        row = self._call(user, self.task, op=op, run=run, minutes_ago=minutes_ago)
        row.targets = [{"type": "milestone", "id": str(self.milestone.milestone_id)}]
        row.save(update_fields=["targets"])

    def _summary(self):
        payload = {"milestone_id": self.milestone.milestone_id}
        return mcp_presence.with_agents_on_milestone(payload, {}, {}, self.ctx)

    def _rows(self, *rows, key="tasks"):
        out = mcp_presence.with_recent_agent_marks({key: list(rows)}, {}, {}, self.ctx)
        return [row.get("recent_agent") for row in out[key]]


class MilestoneSummary(_Marks):
    def test_nothing_when_nobody(self):
        self.assertEqual(self._summary(), {"milestone_id": self.milestone.milestone_id})

    def test_its_tasks_newest_first(self):
        self._call(self.user2, self.task, op="write", run=RUN_B, minutes_ago=9)
        self._call(self.user, self.other_task, op="read", run=RUN_A, minutes_ago=3, app="chatgpt")
        self.assertEqual(
            self._summary()["recent_agents_on_tasks"],
            [
                f"{self.other_task.display_id}: chatgpt, you (other session), read 3 min ago",
                f"{self.task.display_id}: claude, otheruser, wrote 9 min ago",
            ],
        )

    def test_a_teammates_read_and_a_deleted_task_are_not_counted(self):
        self._call(self.user2, self.task, op="read", run=RUN_B)
        self._call(self.user2, self.other_task, op="write", run=RUN_B)
        TaskMaster.objects.filter(task_id=self.other_task.task_id).update(is_deleted=True)
        self.assertNotIn("recent_agents_on_tasks", self._summary())

    def test_five_tasks_then_a_count(self):
        for i in range(8):
            task = self._file(self._task(f"M{i}"))
            self._call(self.user2, task, op="write", run=RUN_B, minutes_ago=i + 1)
        lines = self._summary()["recent_agents_on_tasks"]
        self.assertEqual(len(lines), 6)
        self.assertEqual(lines[-1], "+3 more task(s)")

    def test_the_milestone_itself(self):
        self._on_milestone(self.user2)
        out = self._summary()
        self.assertEqual(out["recent_agent"], "claude, otheruser, 1 min ago")
        self.assertNotIn("recent_agents_on_tasks", out)

    def test_a_fixed_number_of_queries(self):
        self._call(self.user2, self.task, op="write", run=RUN_B)
        with self.assertNumQueries(3):  # the milestone, its tasks, the calls
            self._summary()
        for i in range(12):
            task = self._file(self._task(f"Q{i}"))
            self._call(self.user2, task, op="write", run=RUN_B)
        with self.assertNumQueries(3):
            self._summary()

    def test_its_own_task_says_the_same(self):
        self._call(self.user2, self.task, op="write", run=RUN_B, minutes_ago=2)
        backing = TaskMaster.objects.get(task_id=self.milestone.task_id)
        out = mcp_presence.with_agents_recently_on_it(
            {"task_id": backing.task_id, "backs_milestone_id": self.milestone.milestone_id},
            {},
            {},
            self.ctx,
        )
        self.assertEqual(out["recent_agents_on_tasks"], self._summary()["recent_agents_on_tasks"])
        self.assertNotIn("agents_recently_on_it", out)
        self.assertNotIn("recent_agent", out)
        self._on_milestone(self.user2)
        out = mcp_presence.with_agents_recently_on_it(
            {"task_id": backing.task_id, "backs_milestone_id": self.milestone.milestone_id},
            {},
            {},
            self.ctx,
        )
        self.assertEqual(out["recent_agent"], self._summary()["recent_agent"])


class Marks(_Marks):
    def test_a_row_with_a_session_and_one_without(self):
        self._call(self.user2, self.task, op="write", run=RUN_B, minutes_ago=4)
        self.assertEqual(
            self._rows({"task_id": self.task.task_id}, {"task_id": self.other_task.task_id}),
            ["claude, otheruser, 4 min ago", None],
        )
        out = self._rows({"task_id": self.other_task.task_id})
        self.assertEqual(out, [None])

    def test_search_hits(self):
        self._call(self.user2, self.task, op="write", run=RUN_B)
        self._on_milestone(self.user2, run=RUN_A)
        task_id = str(self.task.task_id)  # the index holds ids as text
        marks = self._rows(
            {"entity_type": "task", "task_id": task_id},
            {"entity_type": "milestone", "milestone_id": self.milestone.milestone_id},
            {"entity_type": "note", "task_id": task_id},
            key="matches",
        )
        self.assertEqual([bool(m) for m in marks], [True, True, False])

    def test_a_milestones_own_row_has_the_milestones_sessions(self):
        self._on_milestone(self.user2)
        self.assertEqual(
            self._rows({"task_id": self.milestone.task_id, "is_milestone": True}),
            ["claude, otheruser, 1 min ago"],
        )

    def test_a_task_the_caller_may_not_open_gets_no_mark(self):
        closed = ProjectMaster.objects.create(
            team=self.team,
            project_name="Closed",
            code="CLS",
            owner=self.user2,
            project_system_user=self.user2,
        )
        hidden = TaskMaster.objects.create(
            team=self.team, project=closed, reporter=self.user2, title="H", status="Open"
        )
        self._call(self.user2, hidden, op="write", run=RUN_B)
        self.assertEqual(self._rows({"task_id": hidden.task_id}), [None])

    def test_queries_do_not_grow_with_the_rows(self):
        tasks = [self._task(f"R{i}") for i in range(20)]
        with self.assertNumQueries(2):  # no session: which are milestones' own, the calls
            self._rows(*({"task_id": t.task_id} for t in tasks))
        for task in tasks:
            self._call(self.user2, task, op="write", run=RUN_B)
        with self.assertNumQueries(3):
            self._rows({"task_id": tasks[0].task_id})
        with self.assertNumQueries(3):
            self.assertTrue(all(self._rows(*({"task_id": t.task_id} for t in tasks))))
        with self.assertNumQueries(0):
            self._rows()


class JustMade(_Marks):
    """The two titles two sessions filed for one bug on 2027-01-01, minutes apart."""

    FIRST = "An AI app cannot open pictures pasted into a task comment or a task body"
    SECOND = "AI apps cannot open the pictures in a task, a comment or a note (401)"

    def _found(self, **kwargs):
        return duplicates.find_same_work(
            project_id=self.project.project_id,
            team_id=self.team_id,
            titles=[self.SECOND],
            **kwargs,
        )[0]

    def test_found_while_new_and_only_when_asked(self):
        first = self._task(self.FIRST)
        self.assertEqual(self._found(), [])
        self.assertEqual([m["task_id"] for m in self._found(just_made=True)], [first.task_id])
        TaskMaster.objects.filter(task_id=first.task_id).update(
            ts_created_at=timezone.now() - timedelta(minutes=31)
        )
        self.assertEqual(self._found(just_made=True), [])

    def test_one_word_swapped_for_one_is_still_two_jobs(self):
        """A series of sibling tasks filed minutes apart is not a list of duplicates."""
        for one, other in (
            ("Add dark mode to the settings screen", "Add dark mode to the calendar screen"),
            (
                "Add dark mode to the calendar screen in the phone app",
                "Add dark mode to the settings screen in the phone app",
            ),
            (
                "Push notification opens the wrong chat on iPhone",
                "Push notification opens the wrong chat on Android",
            ),
            (
                "Show the task count on the milestone page header",
                "Show the task count on the project page header",
            ),
        ):
            with self.subTest(one=one):
                a, b = duplicates.title_key(one), duplicates.title_key(other)
                self.assertEqual(duplicates.same_work(a, b, just_made=True), 0.0)


class CreateTaskDuplicate(_Board):
    def test_the_duplicate_says_another_session_is_on_it(self):
        older = self._task("Export the invoice list as CSV")
        AgentCall.objects.create(
            user=self.user2,
            team=self.team,
            credential_kind="oauth",
            credential_id="theirs",
            app_family="claude",
            run_id=RUN_B,
            tool="update_task",
            op="write",
            targets=[{"type": "task", "id": str(older.task_id)}],
        )
        # The very same title: nothing else in the answer is another person's text.
        result = self._result(
            self._call(
                "create_task",
                {"project_id": self.project.project_id, "title": older.title},
            )
        )
        out = result["structuredContent"]
        self.assertTrue(TaskMaster.objects.filter(task_id=out["task_id"]).exists())
        entry = next(s for s in out["suggestions"] if s["kind"] == "duplicate")
        self.assertEqual(entry["candidates"][0]["recent_agent"], "claude, otheruser, just now")
        self.assertTrue(result["_meta"]["genos/untrustedContent"])


class OverMcp(McpBase):
    """The real stack, with the call log on: the caller's own session is left out, another of the
    same person's connections shows."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {agent_calls.FLAG_ENV: "1"})
        env.start()
        self.addCleanup(env.stop)
        cache.clear()
        self.addCleanup(cache.clear)
        self.milestone = create_milestone(self.project, title="Launch", reporter_id=self.user.id)
        TaskMaster.objects.filter(task_id=self.task.task_id).update(
            milestone=self.milestone, parent_task_id=self.milestone.task_id
        )
        self._key()

    def _tool(self, name, **arguments):
        return self._result(self._call(name, arguments))["structuredContent"]

    def _read_all(self):
        summary = self._tool("get_milestone_summary", milestone_id=self.milestone.milestone_id)
        listed = self._tool("list_tasks", milestone_id=self.milestone.milestone_id)["tasks"]
        mine = [
            r for r in self._tool("list_my_tasks")["tasks"] if r["task_id"] == self.task.task_id
        ]
        backing = self._tool("get_task", task_id=str(self.milestone.task_id))
        return (
            summary.get("recent_agents_on_tasks"),
            [r.get("recent_agent") for r in listed],
            [r.get("recent_agent") for r in mine],
            backing.get("recent_agents_on_tasks"),
        )

    def test_my_own_session_is_left_out_and_another_connection_shows(self):
        self._tool("add_comment", task_id="WRD-7", body_text="hello")
        self.assertEqual(self._read_all(), (None, [None], [None], None))
        self._key()  # a second key for the same person: another app or machine
        summary, listed, mine, backing = self._read_all()
        line = f"{self.task.display_id}: AI app, you (other session), wrote just now"
        self.assertEqual((summary, backing), ([line], [line]))
        self.assertEqual(listed, ["AI app, you (other session), just now"])
        self.assertEqual(mine, listed)
