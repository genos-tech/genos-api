"""MIP-3287: `get_task` over MCP says what changed since the caller's own app last read the task."""

from __future__ import annotations

import os
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.common.agent_call_models import AgentCall
from origin.models.common.api_key_models import ApiKey
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskComments
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.fetch_task import FETCH_TASK
from origin.tests.test_mcp_endpoint import McpBase
from origin.views.public.mcp import result_limits

BLOCK = "changed_since_your_last_read"
LOG_ON = mock.patch.dict(os.environ, {"AGENT_CALL_LOG": "1"})


class ChangedSince(McpBase):
    def setUp(self):
        super().setUp()
        LOG_ON.start()
        self.addCleanup(LOG_ON.stop)
        self._key()
        self.apikey = ApiKey.objects.get(user=self.user)
        self.read_at = timezone.now() - timedelta(hours=2)
        TaskActivity.objects.filter(task=self.task).update(
            ts_created_at=self.read_at - timedelta(hours=1)
        )

    def _read_row(self, **over):
        fields = dict(
            user=self.user,
            team=self.team,
            credential_kind="api_key",
            credential_id=str(self.apikey.id),
            app_family="other",
            run_id="r1",
            tool="get_task",
            op="read",
            outcome="ok",
            targets=[{"type": "task", "id": str(self.task.task_id)}],
            count=1,
            ts=self.read_at,
        )
        fields.update(over)
        return AgentCall.objects.create(**fields)

    def _activity(self, action, field, old, new, actor=None, via=None, meta=None, ago=60):
        meta = dict(meta or {})
        if via:
            meta["via"] = via
        return TaskActivity.objects.create(
            task=self.task,
            actor=actor or self.user,
            action_type=action,
            field_name=field,
            old_value=old,
            new_value=new,
            metadata=meta,
            ts_created_at=timezone.now() - timedelta(minutes=ago),
        )

    def _get(self, **extra):
        res = self._result(self._call("get_task", {"task_id": self.task.task_id, **extra}))
        self.assertFalse(res["isError"], res["content"][0]["text"])
        return res["structuredContent"]

    def _block(self):
        return self._get()[BLOCK]

    def test_first_look_when_there_is_no_earlier_read(self):
        block = self._block()
        self.assertEqual(block["state"], "first_look")
        self.assertIsNone(block["last_read_at"])

    def test_the_log_off_says_unknown_never_first_look(self):
        with mock.patch.dict(os.environ, {"AGENT_CALL_LOG": ""}):
            block = self._block()
        self.assertEqual(block["state"], "no_read_log")
        self.assertIn("get_task_history", block["note"])

    def test_no_changes_after_a_read(self):
        self._read_row()
        block = self._block()
        self.assertEqual(block["state"], "no_changes")
        self.assertEqual(block["last_read_at"], self.read_at.isoformat())

    def test_only_the_callers_own_reads_of_this_task_count(self):
        self._read_row(user=self.user2)
        self._read_row(credential_id="someone-elses-key")
        self._read_row(app_family="claude")
        self._read_row(tool="get_task_history")
        self._read_row(outcome="tool_error")
        self._read_row(targets=[{"type": "task", "id": "999999"}])
        self._read_row(op="search")
        self.assertEqual(self._block()["state"], "first_look")

    def test_lists_changes_since_the_read_and_not_before(self):
        self._activity("priority_changed", "priority", "Low", "High", ago=300)  # before the read
        TaskActivity.objects.filter(action_type="priority_changed").update(
            ts_created_at=self.read_at - timedelta(minutes=5)
        )
        self._read_row()
        self._activity("status_changed", "status", "Open", "WIP", actor=self.user2)
        self._activity("due_date_changed", "due_date", None, "2026-12-30", actor=self.user2)
        block = self._block()
        self.assertEqual(block["state"], "changes")
        actions = [c["action"] for c in block["changes"]]
        self.assertIn("status_changed", actions)
        self.assertIn("due_date_changed", actions)
        self.assertNotIn("priority_changed", actions)

    def test_person_agent_and_automation_are_told_apart_and_key_names_stay_private(self):
        self._read_row()
        self._activity("status_changed", "status", "Open", "WIP", actor=self.user2)
        self._activity(
            "priority_changed",
            "priority",
            "Low",
            "High",
            actor=self.user2,
            via={
                "kind": "api_key",
                "key_id": "k-other",
                "key_name": "my-laptop",
                "key_prefix": "x",
            },
        )
        self._activity(
            "assignee_changed",
            "assignee_id",
            str(self.user.id),
            str(self.user2.id),
            actor=self.user,
            via={"kind": "api_key", "key_id": str(self.apikey.id), "key_name": "mine"},
        )
        self._activity(
            "status_changed",
            "status",
            "WIP",
            "Closed",
            actor=None,
            meta={"closedByPrMerge": True, "prUrl": "https://github.com/o/r/pull/1"},
        )
        by = {(c["action"], c["new_value"]): c for c in self._block()["changes"]}
        self.assertEqual(by[("status_changed", "WIP")]["made_by"], "person")
        other = by[("priority_changed", "High")]
        self.assertEqual(other["made_by"], "agent")
        self.assertEqual(other["via"], "api_key")
        self.assertNotIn("my-laptop", str(other))
        self.assertEqual(by[("status_changed", "Closed")]["made_by"], "automation")
        mine = [c for c in by.values() if c["action"] == "assignee_changed"][0]
        self.assertTrue(mine["yours"])
        self.assertEqual(mine["made_by"], "agent")

    def test_comments_come_with_a_short_excerpt_and_body_edits_are_one_line(self):
        self._read_row()
        comment = TaskComments.objects.create(
            comment_id=4001,
            task=self.task,
            sender=self.user2,
            comment_body=[{"type": "paragraph", "content": [{"type": "text", "text": "x" * 400}]}],
        )
        # The comment's own signal wrote its `comment_added` row.
        self._activity("description_edited", "description", None, None, actor=self.user2)
        self._activity("description_edited", "description", None, None, actor=self.user2)
        block = self._block()
        self.assertEqual(len(block["comments"]), 1)
        row = block["comments"][0]
        self.assertEqual(row["comment_id"], comment.comment_id)
        self.assertLess(len(row["excerpt"]), 400)
        self.assertEqual(row["made_by"], "person")
        self.assertEqual(len(block["body_edited"]["by"]), 1)

    def test_a_note_genos_posted_itself_is_automation_not_a_person(self):
        self._read_row()
        # As a webhook or a job writes it: no sender, and no `via` on its history row.
        TaskComments.objects.create(
            task=self.task,
            sender=None,
            comment_id=1,
            comment_body=[{"type": "paragraph", "content": [{"type": "text", "text": "Merged."}]}],
        )
        TaskComments.objects.create(
            task=self.task,
            sender=self.user,
            comment_id=2,
            comment_body=[{"type": "paragraph", "content": [{"type": "text", "text": "Thanks."}]}],
        )
        rows = {r["comment_id"]: r["made_by"] for r in self._get()[BLOCK]["comments"]}
        self.assertEqual(rows, {1: "automation", 2: "person"})

    def test_a_long_history_is_capped_with_a_more_count_and_the_call_for_the_rest(self):
        self._read_row()
        for i in range(12):
            self._activity(
                "comment_added",
                "comment",
                None,
                None,
                actor=self.user2,
                meta={"commentId": 900 + i},
                ago=60 - i,
            )
        block = self._block()
        self.assertEqual(len(block["comments"]), 5)
        self.assertEqual(block["more"], 7)
        self.assertIn("get_task_history", block["rest"])
        self.assertIn("since", block["rest"])

    def test_a_collapsed_read_is_marked_approximate(self):
        self._read_row(count=3)
        block = self._block()
        self.assertTrue(block["approximate"])

    def test_query_count_does_not_grow_with_the_history(self):
        self._read_row()
        self._activity("status_changed", "status", "Open", "WIP", actor=self.user2)
        with CaptureQueriesContext(connection) as small:
            self._block()
        for i in range(30):
            self._activity(
                "priority_changed", "priority", "Low", "High", actor=self.user2, ago=50 - i
            )
            self._activity(
                "comment_added",
                "comment",
                None,
                None,
                actor=self.user2,
                meta={"commentId": 500 + i},
                ago=50 - i,
            )
        with CaptureQueriesContext(connection) as large:
            self._block()
        self.assertLessEqual(len(large), len(small) + 3)

    def test_reading_one_comment_has_no_block(self):
        self._read_row()
        comment = TaskComments.objects.create(
            comment_id=4002,
            task=self.task,
            sender=self.user,
            comment_body=[{"type": "paragraph", "content": []}],
        )
        with mock.patch.dict(os.environ, {result_limits.FLAG_ENV: "1"}):
            res = self._result(
                self._call(
                    "get_task", {"task_id": self.task.task_id, "comment_id": comment.comment_id}
                )
            )
        self.assertNotIn(BLOCK, str(res["structuredContent"]))

    def test_the_in_app_tool_is_unchanged(self):
        self._read_row()
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        out = FETCH_TASK.run({"task_id": self.task.task_id}, ctx)
        self.assertNotIn(BLOCK, out)
        self.assertNotIn("changed_since", FETCH_TASK.description)

    def test_two_real_reads_the_second_sees_the_first(self):
        first = self._get()[BLOCK]
        self.assertEqual(first["state"], "first_look")
        # The row is written when the first response closes.
        second = self._get()[BLOCK]
        self.assertEqual(second["state"], "no_changes")
        self.assertTrue(second["last_read_at"])
