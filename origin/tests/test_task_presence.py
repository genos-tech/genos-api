"""MIP-3283: which AI sessions worked on a task in the last 30 minutes (a hint, never a lock).

Pinned: the viewer's own agents show from reads and writes; a teammate's agent shows from its
writes only; the 30-minute window (inside / outside); a viewer who cannot open the task gets
nothing; another team's calls never show; a failed call never shows; one row per session; the
current MCP session is left out; `get_task` over MCP and the web routes carry the field; the batch
costs a fixed number of queries.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from origin.models.common.agent_call_models import AgentCall
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext
from origin.services import task_presence
from origin.tests.test_base import BaseAPITestCase
from origin.views.public.mcp import task_presence as mcp_presence

User = get_user_model()
RUN_A, RUN_B, RUN_C = "a" * 32, "b" * 32, "c" * 32


class TaskPresenceBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="P",
            code="PRJ",
            owner=self.user,
            project_system_user=self.user,
        )
        for user in (self.user, self.user2):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=user)
        self.task = self._task("T1")
        self.other_task = self._task("T2")
        self.team_id = str(self.team.team_id)

    def _task(self, title):
        return TaskMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title=title, status="Open"
        )

    def _call(
        self,
        user,
        task,
        *,
        op="read",
        minutes_ago=1,
        run=RUN_A,
        app="claude",
        outcome="ok",
        team=None,
    ):
        row = AgentCall.objects.create(
            user=user,
            team=team or self.team,
            credential_kind="oauth",
            credential_id="cred",
            app_family=app,
            run_id=run,
            tool="get_task" if op == "read" else "update_task",
            op=op,
            outcome=outcome,
            targets=[{"type": "task", "id": str(task.task_id)}],
        )
        AgentCall.objects.filter(pk=row.pk).update(
            ts=timezone.now() - timedelta(minutes=minutes_ago)
        )
        return row

    def _on(self, task, viewer, **kwargs):
        return task_presence.presence_for_task(task.task_id, viewer.id, self.team_id, **kwargs)


class TaskPresence(TaskPresenceBase):
    def test_own_read_and_write_show(self):
        self._call(self.user, self.task, op="read", run=RUN_A, minutes_ago=5)
        self._call(self.user, self.task, op="write", run=RUN_B, minutes_ago=2, app="chatgpt")
        rows = self._on(self.task, self.user)
        self.assertEqual(
            [r["run"] if "run" in r else r["app"] for r in rows], ["chatgpt", "claude"]
        )
        self.assertTrue(all(r["is_you"] for r in rows))
        self.assertEqual(rows[0]["last_op"], "write")
        self.assertEqual(rows[1]["last_op"], "read")
        self.assertEqual(rows[0]["user_name"], "testuser")

    def test_teammate_reads_never_show_but_writes_do(self):
        self._call(self.user2, self.task, op="read", run=RUN_A)
        self.assertEqual(self._on(self.task, self.user), [])
        self._call(self.user2, self.task, op="write", run=RUN_B)
        rows = self._on(self.task, self.user)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["is_you"])
        self.assertEqual(rows[0]["user_name"], "otheruser")
        self.assertEqual(rows[0]["last_op"], "write")

    def test_one_row_per_session_latest_op_wins(self):
        self._call(self.user, self.task, op="write", run=RUN_A, minutes_ago=10)
        self._call(self.user, self.task, op="read", run=RUN_A, minutes_ago=1)
        rows = self._on(self.task, self.user)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["last_op"], "read")

    def test_window_edges(self):
        self._call(self.user, self.task, minutes_ago=29, run=RUN_A)
        self._call(self.user, self.task, minutes_ago=31, run=RUN_B)
        rows = self._on(self.task, self.user)
        self.assertEqual(len(rows), 1)

    def test_failed_call_does_not_show(self):
        self._call(self.user, self.task, op="write", outcome="tool_error")
        self.assertEqual(self._on(self.task, self.user), [])

    def test_other_tasks_do_not_leak(self):
        self._call(self.user, self.other_task)
        self.assertEqual(self._on(self.task, self.user), [])

    def test_viewer_without_access_gets_nothing(self):
        outsider = User.objects.create_user(
            username="outsider", email="out@example.com", password="x-pass-123"
        )
        self._call(outsider, self.task, op="write")
        self.assertEqual(self._on(self.task, outsider), [])
        self.task.is_deleted = True
        self.task.save()
        self._call(self.user, self.task, op="write")
        self.assertEqual(self._on(self.task, self.user), [])

    def test_other_team_calls_never_show(self):
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.user2
        )
        TeamMembers.objects.create(team=other, attendee=self.user2)
        self._call(self.user2, self.task, op="write", team=other)
        self.assertEqual(self._on(self.task, self.user), [])

    def test_current_session_left_out(self):
        self._call(self.user, self.task, run=RUN_A)
        self._call(self.user, self.task, run=RUN_B)
        rows = self._on(self.task, self.user, exclude_run_id=RUN_A)
        self.assertEqual(len(rows), 1)

    def test_batch_is_a_fixed_number_of_queries(self):
        tasks = [self._task(f"B{i}") for i in range(6)]
        for t in tasks:
            self._call(self.user, t, run=RUN_A)
            self._call(self.user2, t, op="write", run=RUN_B)
        ids = [t.task_id for t in tasks]
        with self.assertNumQueries(2):  # readable tasks, the calls with their names
            out = task_presence.presence_for_tasks(ids, self.user.id, self.team_id)
        self.assertEqual(set(out), set(ids))
        with self.assertNumQueries(1):  # the list was already scoped
            task_presence.presence_for_tasks(ids, self.user.id, self.team_id, already_readable=True)

    def test_a_busy_team_cannot_push_a_session_out(self):
        """MIP-4231: the database filters on the asked tasks before any cap."""
        tasks = [self.task, self.other_task]
        self._call(self.user2, self.task, op="write", run=RUN_B, minutes_ago=20)
        AgentCall.objects.bulk_create(
            AgentCall(
                user=self.user2,
                team=self.team,
                credential_kind="oauth",
                run_id=RUN_C,
                tool="update_task",
                op="write",
                targets=[{"type": "task", "id": "999999"}],
            )
            for _ in range(2100)
        )
        out = task_presence.presence_for_tasks(
            [t.task_id for t in tasks], self.user.id, self.team_id
        )
        self.assertEqual(list(out), [self.task.task_id])

    def test_at_most_five_sessions_and_a_row_that_names_two_tasks(self):
        for i in range(7):
            self._call(self.user2, self.task, op="write", run=str(i) * 32, minutes_ago=i + 1)
        row = self._call(self.user2, self.task, op="write", run=RUN_A, minutes_ago=0)
        row.targets = [{"type": "task", "id": str(t.task_id)} for t in (self.task, self.other_task)]
        row.save(update_fields=["targets"])
        out = task_presence.presence_for_tasks(
            [self.task.task_id, self.other_task.task_id], self.user.id, self.team_id
        )
        self.assertEqual(len(out[self.task.task_id]), task_presence.MAX_SESSIONS)
        self.assertEqual(len(out[self.other_task.task_id]), 1)


class TaskPresenceMcp(TaskPresenceBase):
    def _augment(self, payload=None, mcp_args=None, run=None):
        ctx = ToolContext(team_id=self.team_id, user_id=str(self.user.id), surface="mcp")
        with mock.patch.object(mcp_presence, "get_current_run_id", return_value=run):
            return mcp_presence.with_agents_recently_on_it(
                payload or {"task_id": self.task.task_id}, {}, mcp_args or {}, ctx
            )

    def test_field_absent_when_nobody(self):
        self.assertNotIn("agents_recently_on_it", self._augment())

    def test_field_present_and_current_session_left_out(self):
        self._call(self.user2, self.task, op="write", run=RUN_B)
        self._call(self.user, self.task, op="read", run=RUN_A)
        out = self._augment(run=RUN_A)
        self.assertEqual([r["user_name"] for r in out["agents_recently_on_it"]], ["otheruser"])

    def test_one_comment_answer_is_untouched(self):
        self._call(self.user2, self.task, op="write", run=RUN_B)
        payload = {"task_id": self.task.task_id}
        self.assertEqual(self._augment(payload, {"comment_id": 3}), payload)

    def test_description_says_hint(self):
        self.assertIn("not a lock", mcp_presence.DESCRIPTION)
        self.assertIn("ask the person", mcp_presence.DESCRIPTION)


class TaskPresenceRest(TaskPresenceBase):
    def test_batch_route_and_privacy(self):
        self._call(self.user2, self.task, op="read", run=RUN_A)
        self._call(self.user2, self.other_task, op="write", run=RUN_B, app="chatgpt")
        self.authenticate(self.user)
        res = self.client.get(
            reverse("task_agent_presence"),
            {"team_id": self.team_id, "task_ids": f"{self.task.task_id},{self.other_task.task_id}"},
        )
        self.assertEqual(res.status_code, 200)
        tasks = res.json()["tasks"]
        self.assertNotIn(str(self.task.task_id), tasks)
        row = tasks[str(self.other_task.task_id)][0]
        self.assertEqual(set(row), {"app", "userId", "userName", "lastSeen", "lastOp", "isYou"})
        self.assertEqual((row["app"], row["lastOp"], row["isYou"]), ("chatgpt", "write", False))

    def test_batch_route_needs_team_and_membership(self):
        self.authenticate(self.user)
        self.assertEqual(self.client.get(reverse("task_agent_presence")).status_code, 400)
        outsider = User.objects.create_user(
            username="outsider2", email="out2@example.com", password="x-pass-123"
        )
        self.authenticate(outsider)
        res = self.client.get(reverse("task_agent_presence"), {"team_id": self.team_id})
        self.assertIn(res.status_code, (403, 404))

    def test_task_detail_has_the_field(self):
        self._call(self.user2, self.task, op="write", run=RUN_B)
        self.authenticate(self.user)
        res = self.client.get(
            "/api/v2/task/getTask/",
            {
                "team_id": self.team_id,
                "project_id": self.project.project_id,
                "task_id": self.task.task_id,
            },
        )
        self.assertEqual(res.status_code, 200, res.content)
        mine = res.json()[0]["agentsRecentlyOnIt"]
        self.assertEqual([r["userName"] for r in mine], ["otheruser"])
