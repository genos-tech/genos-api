"""MIP-2833: `get_change_reads`, what an AI app session read just before a change on a task.

Pinned:

  * the owner of the change sees the tasks, notes and threads its session read in the window
    before it, newest first, decision notes ahead, without the changed task itself;
  * another member asking about the same change gets no reads, only the task's anchors;
  * reads of other runs, of other people and after the change are not listed;
  * an item the caller can no longer open is left out;
  * a change with no run id (old, or made in the web app) says so in `note`;
  * the tool is published only while `AGENT_CHANGE_READS` is on.
"""

from __future__ import annotations

from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from origin.models.common.agent_call_models import AgentCall
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext, ToolError
from origin.tests.test_base import BaseAPITestCase
from origin.views.public.mcp import tools as mcp_tools
from origin.views.public.mcp.change_reads.get_change_reads import (
    GET_CHANGE_READS,
    NOTE_NO_RUN,
    NOTE_NOT_YOURS,
    NOTE_NOTHING_READ,
)

RUN, OTHER_RUN = "a" * 32, "b" * 32


class ChangeReadsFixture(BaseAPITestCase):
    """The project, tasks, activity row and helpers; no tests of its own (the app card test reuses it)."""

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
        self.task = self._task("Changed task")
        self.context_task = self._task("Context task")
        self.decision = TaskNoteMaster.objects.create(
            team=self.team,
            project=self.project,
            owner=self.user,
            task=self.task,
            title="Decision: ship on Friday",
            body=None,
        )
        self.now = timezone.now()
        self.change = self._activity(self.user, RUN, self.now)

    # -- helpers ---------------------------------------------------------------------------

    def _task(self, title):
        return TaskMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title=title, status="Open"
        )

    def _activity(self, actor, run_id, at):
        via = {"kind": "oauth", "app": "claude"}
        if run_id:
            via["run_id"] = run_id
        row = TaskActivity.objects.create(
            team=self.team,
            project=self.project,
            task=self.task,
            actor=actor,
            action_type="due_date",
            field_name="due_date",
            metadata={"via": via},
        )
        TaskActivity.objects.filter(pk=row.pk).update(ts_created_at=at)
        row.refresh_from_db()
        return row

    def _read(self, target_type, target_id, minutes_before, *, run=RUN, user=None):
        row = AgentCall.objects.create(
            user=user or self.user,
            team=self.team,
            credential_kind="oauth",
            credential_id="cred-1",
            app_family="claude",
            run_id=run,
            tool="get_task" if target_type == "task" else "get_note",
            op="read",
            outcome="ok",
            targets=[{"type": target_type, "id": str(target_id)}],
        )
        AgentCall.objects.filter(pk=row.pk).update(ts=self.now - timedelta(minutes=minutes_before))

    def _call(self, user=None, **args):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str((user or self.user).id))
        return GET_CHANGE_READS.run({"task_id": self.task.task_id, **args}, ctx)


class ChangeReads(ChangeReadsFixture):
    # -- the owner -------------------------------------------------------------------------

    def test_the_owner_sees_what_the_session_read_before_the_change(self):
        self._read("task", self.context_task.task_id, 10)
        self._read("note", f"task:{self.decision.note_id}", 20)
        self._read("task", self.task.task_id, 2)  # the changed task itself is not listed
        out = self._call(activity_id=self.change.activity_id)
        self.assertEqual(out["change"]["activity_id"], self.change.activity_id)
        self.assertEqual(out["change"]["app"], "claude")
        kinds = [(r["type"], r.get("task_id") or r.get("note_id")) for r in out["read_before"]]
        # The decision note first although it was read earlier.
        self.assertEqual(
            kinds, [("note", self.decision.note_id), ("task", self.context_task.task_id)]
        )
        self.assertTrue(out["read_before"][0]["is_decision"])
        self.assertEqual(out["read_before"][1]["display_id"], self.context_task.display_id)
        self.assertNotIn("note", out)

    def test_without_an_activity_id_it_takes_the_owners_newest_change(self):
        self._read("task", self.context_task.task_id, 5)
        out = self._call()
        self.assertEqual(out["change"]["activity_id"], self.change.activity_id)
        self.assertEqual(len(out["read_before"]), 1)

    def test_reads_outside_the_window_are_only_counted(self):
        self._read("task", self.context_task.task_id, 90)
        out = self._call(activity_id=self.change.activity_id)
        self.assertEqual(out["read_before"], [])
        self.assertEqual(out["earlier_in_session"], 1)
        self.assertEqual(out["note"], NOTE_NOTHING_READ)

    def test_other_runs_other_people_and_later_reads_are_not_listed(self):
        self._read("task", self.context_task.task_id, 5, run=OTHER_RUN)
        self._read("task", self.context_task.task_id, 5, user=self.user2)
        self._read("task", self.context_task.task_id, -5)  # after the change
        out = self._call(activity_id=self.change.activity_id)
        self.assertEqual(out["read_before"], [])

    def test_an_item_the_caller_cannot_open_is_left_out(self):
        hidden = ProjectMaster.objects.create(
            team=self.team,
            project_name="Hidden",
            code="HID",
            owner=self.user2,
            project_system_user=self.user2,
        )
        elsewhere = TaskMaster.objects.create(
            team=self.team, project=hidden, reporter=self.user2, title="Elsewhere", status="Open"
        )
        self._read("task", elsewhere.task_id, 5)
        out = self._call(activity_id=self.change.activity_id)
        self.assertEqual(out["read_before"], [])
        self.assertNotIn("Elsewhere", repr(out))

    # -- someone else ----------------------------------------------------------------------

    def test_another_member_gets_no_reads_only_the_anchors(self):
        self._read("task", self.context_task.task_id, 5)
        self._read("note", f"task:{self.decision.note_id}", 6)
        out = self._call(user=self.user2, activity_id=self.change.activity_id)
        self.assertEqual(out["read_before"], [])
        self.assertEqual(out["earlier_in_session"], 0)
        self.assertEqual(out["note"], NOTE_NOT_YOURS)
        self.assertNotIn("app", out["change"])
        self.assertNotIn(self.context_task.title, repr(out))
        # Without an activity id, a member who made no change gets none.
        self.assertIsNone(self._call(user=self.user2)["change"])

    # -- edges -----------------------------------------------------------------------------

    def test_a_change_with_no_run_says_so(self):
        old = self._activity(self.user, "", self.now - timedelta(days=1))
        out = self._call(activity_id=old.activity_id)
        self.assertEqual(out["note"], NOTE_NO_RUN)
        self.assertEqual(out["read_before"], [])

    def test_an_activity_of_another_task_is_refused(self):
        other = TaskActivity.objects.create(
            team=self.team,
            project=self.project,
            task=self.context_task,
            actor=self.user,
            action_type="due_date",
            metadata={},
        )
        with self.assertRaises(ToolError):
            self._call(activity_id=other.activity_id)

    def test_published_only_while_the_switch_is_on(self):
        with override_settings(AGENT_CHANGE_READS=False):
            names = {t.name for t in mcp_tools.visible_tools("read")}
            self.assertNotIn("get_change_reads", names)
        with override_settings(AGENT_CHANGE_READS=True):
            names = {t.name for t in mcp_tools.visible_tools("read")}
            self.assertIn("get_change_reads", names)
