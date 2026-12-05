"""MIP-2802: the cheap check of what changed. `since` on `get_task_history` (MCP only) and `compact`
on both history tools."""

from __future__ import annotations

import json
from datetime import timedelta

from django.utils import timezone

from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_activity_models import TaskActivity
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.get_task_history import GET_TASK_HISTORY
from origin.tests.test_mcp_endpoint import McpBase


class HistoryCheck(McpBase):
    def setUp(self):
        super().setUp()
        self._key()
        with self.captureOnCommitCallbacks(execute=True):
            self.task.status = "WIP"
            self.task.save()
        # Everything so far is old news.
        TaskActivity.objects.filter(task=self.task).update(
            ts_created_at=timezone.now() - timedelta(days=3)
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.task.priority = "High"
            self.task.save()
        TaskActivity.objects.filter(task=self.task).update(actor=self.user)
        self.since = (timezone.now() - timedelta(days=1)).isoformat()

    def _answer(self, name, **arguments):
        result = self._result(self._call(name, {"task_id": self.task.task_id, **arguments}))
        self.assertFalse(result["isError"], result["content"][0]["text"])
        return result["structuredContent"]

    def test_since_leaves_out_what_is_older(self):
        everything = self._answer("get_task_history")["history"]
        recent = self._answer("get_task_history", since=self.since)
        self.assertGreater(len(everything), len(recent["history"]))
        self.assertEqual([r["action"] for r in recent["history"]], ["priority_changed"])
        self.assertFalse(recent["has_more"])

    def test_a_bare_date_is_taken_and_a_bad_value_is_refused_in_words(self):
        day = (timezone.now() - timedelta(days=1)).date().isoformat()
        self.assertEqual(len(self._answer("get_task_history", since=day)["history"]), 1)
        for bad in ("yesterday", "2026-02-30"):
            result = self._result(
                self._call("get_task_history", {"task_id": self.task.task_id, "since": bad})
            )
            self.assertTrue(result["isError"])
            self.assertIn("ISO date", result["content"][0]["text"])

    def test_the_in_app_tool_ignores_since_and_does_not_declare_it(self):
        self.assertNotIn("since", GET_TASK_HISTORY.parameters_schema["properties"])
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        out = GET_TASK_HISTORY.run({"task_id": self.task.task_id, "since": self.since}, ctx)
        self.assertGreater(len(out["history"]), 1)

    def test_compact_keeps_what_changed_by_whom_and_how_in_fewer_characters(self):
        full = self._answer("get_task_history")
        compact = self._answer("get_task_history", compact=True)
        self.assertEqual(
            [r["action"] for r in compact["history"]], [r["action"] for r in full["history"]]
        )
        row = compact["history"][0]
        self.assertEqual(row["new_value"], "High")
        self.assertIn("by", row)
        self.assertNotIn("actor", row)
        self.assertNotIn(str(self.user.id), json.dumps(compact["history"]))
        self.assertLess(len(json.dumps(compact["history"])), len(json.dumps(full["history"])) * 0.7)

    def test_compact_progress_lists_each_task_once(self):
        full = self._answer("get_progress_history")
        compact = self._answer("get_progress_history", compact=True)
        self.assertEqual(len(compact["entries"]), len(full["entries"]))
        self.assertGreater(len(compact["entries"]), 1)
        self.assertEqual([t["task_id"] for t in compact["tasks"]], [self.task.task_id])
        self.assertNotIn("title", compact["entries"][0])
        self.assertNotIn("link_md", json.dumps(compact["entries"]))
        self.assertLess(len(json.dumps(compact)), len(json.dumps(full)))

    def test_another_members_key_name_stays_private_when_compact(self):
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)
        TaskActivity.objects.filter(task=self.task).update(
            metadata={"via": {"kind": "api_key", "key_name": "my-laptop", "key_id": "k1"}}
        )
        mine = self._answer("get_task_history", compact=True)["history"]
        self.assertEqual(mine[0]["via"], "api_key: my-laptop")
        self._key(user=self.user2)
        theirs = self._answer("get_task_history", compact=True)["history"]
        self.assertEqual(theirs[0]["via"], "api_key")
