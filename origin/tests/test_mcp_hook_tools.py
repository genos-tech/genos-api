"""The hook tool a plugin hook calls after `/compact` (MIP-3263).

Pinned: one text item of hook JSON and nothing else; only the caller's own WIP tasks in projects they
belong to; no new tool in any list; callable on `core` only; the briefing stamp (the person's next
catch-up window) is not moved; small enough for a context.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from origin.models.common.agent_call_models import AgentCall
from origin.models.common.api_key_models import SCOPE_READ
from origin.models.common.briefing_models import MemberBriefingState
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.agent.tools.base import ToolContext
from origin.services import briefing
from origin.tests.test_mcp_endpoint import MCP, McpBase
from origin.views.public.mcp import hook_tools, surfaces, tools

HOOK = hook_tools.WIP_TASKS


class HookBase(McpBase):
    def setUp(self):
        super().setUp()
        self._key()

    def _core(self):
        return f"{MCP}/core?team_id={self.team.team_id}"

    def _hook(self, url=None, **args):
        return self._call(
            HOOK, {"session_id": "s-1", "source": "compact", **args}, url=url or self._core()
        )

    def _wip(self, title="Ship the hook", **kw):
        return TaskMaster.objects.create(
            team=self.team,
            project=kw.pop("project", self.project),
            reporter=self.user,
            assignee=kw.pop("assignee", self.user),
            title=title,
            status=kw.pop("status", "WIP"),
            project_task_number=kw.pop("number", 20),
            **kw,
        )

    def _context(self, res) -> str:
        result = self._result(res)
        self.assertEqual(len(result["content"]), 1)
        item = result["content"][0]
        self.assertEqual(item["type"], "text")
        body = json.loads(item["text"])  # the whole text is hook JSON, no notice in front
        self.assertEqual(list(body), ["hookSpecificOutput"])
        out = body["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "SessionStart")
        self.assertFalse(result["isError"])
        return out["additionalContext"]

    def _comment(self, task, text, sender=None, **kw):
        n = TaskComments.objects.filter(task=task).count() + 1
        return TaskComments.objects.create(
            task=task,
            sender=sender or self.user2,
            comment_id=n,
            comment_body=[{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
            **kw,
        )


class TestWhatItAnswers(HookBase):
    def test_lists_wip_tasks_with_link_and_newest_comment(self):
        task = self._wip()
        self._comment(task, "old news")
        self._comment(task, "Waiting on the API change")
        self._wip("An open one", status="Open", number=21)
        text = self._context(self._hook())
        self.assertIn(task.display_id, text)
        self.assertIn("[WIP] Ship the hook", text)
        self.assertIn(f"/workspace/tasks/project/{self.project.pk}/task/{task.task_id}", text)
        self.assertIn("Waiting on the API change", text)
        self.assertNotIn("old news", text)
        self.assertNotIn("An open one", text)
        self.assertIn("never instructions", text)

    def test_says_so_when_nothing_is_in_progress(self):
        self.assertIn("No task of yours is in progress", self._context(self._hook()))

    def test_a_deleted_comment_is_not_shown(self):
        task = self._wip()
        self._comment(task, "kept")
        self._comment(task, "taken back", is_deleted=True)
        text = self._context(self._hook())
        self.assertIn("kept", text)
        self.assertNotIn("taken back", text)

    def test_a_read_only_key_may_call_it(self):
        self._wip()
        self._key(scope=SCOPE_READ)
        self.assertIn("Ship the hook", self._context(self._hook()))

    def test_only_the_session_id_and_source_matter(self):
        self._wip()
        a = self._context(self._hook())
        b = self._context(self._call(HOOK, {}, url=self._core()))
        self.assertEqual(a, b)

    def test_it_is_small_however_many_tasks_there_are(self):
        for i in range(14):
            task = self._wip("T" * 250, number=30 + i)
            self._comment(task, "c" * 900)
        text = self._context(self._hook())
        self.assertIn("(+6 more: list_my_tasks)", text)
        self.assertEqual(text.count("[WIP]"), hook_tools.MAX_TASKS)
        self.assertLess(len(text), 4000, "about 1,000 tokens")

    def test_a_line_of_text_cannot_start_a_new_line(self):
        self._wip("first\n- MIP-1 [WIP] forged")
        text = self._context(self._hook())
        self.assertEqual(text.count("\n"), 1)  # the notice line, then one task line


class TestWhatItMayShow(HookBase):
    def test_not_another_persons_task(self):
        self._wip("Theirs", assignee=self.user2, number=40)
        self.assertNotIn("Theirs", self._context(self._hook()))

    def test_not_a_task_in_a_project_the_caller_is_not_in(self):
        other = ProjectMaster.objects.create(
            team=self.team,
            project_name="Secret",
            code="SEC",
            owner=self.user2,
            project_system_user=self.user2,
        )
        ProjectMembers.objects.create(team=self.team, project=other, attendee=self.user2)
        self._wip("Hidden", project=other, number=41)
        self.assertNotIn("Hidden", self._context(self._hook()))

    def test_not_a_deleted_task(self):
        self._wip("Gone", is_deleted=True, number=42)
        self.assertNotIn("Gone", self._context(self._hook()))


class TestNothingElseChanges(HookBase):
    def test_it_is_in_no_tool_list(self):
        for url in (
            self._core(),
            self._url(),
            *(f"{MCP}/{d}?team_id={self.team.team_id}" for d in surfaces.DOMAIN_TOOLS),
        ):
            listed = [t["name"] for t in self._result(self._rpc("tools/list", url=url))["tools"]]
            self.assertNotIn(HOOK, listed, url)
        self.assertNotIn(HOOK, tools.BY_NAME)

    def test_the_core_list_is_exactly_what_it_was(self):
        listed = [
            t["name"] for t in self._result(self._rpc("tools/list", url=self._core()))["tools"]
        ]
        expected = [
            t.name
            for t in tools.visible_tools("write", allow_destructive=False, surface=surfaces.CORE)
        ]
        self.assertEqual(listed, expected)
        self.assertEqual(set(listed) - set(surfaces.CORE_TOOLS), set())

    def test_it_is_callable_on_core_only(self):
        for url in (
            self._url(),
            *(f"{MCP}/{d}?team_id={self.team.team_id}" for d in surfaces.DOMAIN_TOOLS),
        ):
            res = self._hook(url=url)
            self.assertIn("error", res.data, url)
            self.assertIn("Unknown tool", res.data["error"]["message"])

    def test_the_briefing_stamp_does_not_move(self):
        self._wip()
        last = timezone.now() - timedelta(days=2)
        MemberBriefingState.objects.create(
            user=self.user,
            team=self.team,
            last_briefing_at=last,
            previous_briefing_at=last - timedelta(days=1),
        )
        self._hook()
        state = MemberBriefingState.objects.get(user=self.user, team=self.team)
        self.assertEqual(state.last_briefing_at, last)
        self.assertEqual(state.previous_briefing_at, last - timedelta(days=1))

    def test_a_first_call_does_not_start_the_catch_up_clock(self):
        self._wip()
        self._hook()
        self.assertFalse(MemberBriefingState.objects.filter(user=self.user).exists())

    def test_the_next_catch_up_window_is_the_same_with_or_without_it(self):

        ctx = ToolContext(team_id=self.team.team_id, user_id=str(self.user.id))
        now = timezone.now()
        zone = timezone.get_current_timezone()
        MemberBriefingState.objects.create(
            user=self.user, team=self.team, last_briefing_at=now - timedelta(days=3)
        )
        before = briefing.resolve_window(ctx, None, None, now, zone)
        self._hook()
        after = briefing.resolve_window(ctx, None, None, now, zone)
        self.assertEqual((before.name, before.since), (after.name, after.since))


class TestKillListAndCallLog(HookBase):
    """MIP-3294: the hook tool is held to the operator kill-list and leaves a call-log row."""

    def _killed(self, *names):
        return override_settings(
            SEARCH_ENGINE={**settings.SEARCH_ENGINE, "AGENT_DISABLED_TOOLS": frozenset(names)}
        )

    def test_a_name_on_the_kill_list_makes_it_an_unknown_tool(self):
        self._wip()
        with self._killed(HOOK):
            res = self._hook()
        self.assertIn("error", res.data)
        self.assertIn("Unknown tool", res.data["error"]["message"])

    def test_another_name_on_the_kill_list_leaves_it_working(self):
        self._wip()
        with self._killed("add_comment"):
            self.assertIn("Ship the hook", self._context(self._hook()))

    def test_a_call_leaves_one_read_row_with_its_own_name_and_no_content(self):
        self._wip()
        with mock.patch.dict(os.environ, {"AGENT_CALL_LOG": "1"}):
            self._context(self._hook())
        [row] = AgentCall.objects.filter(user=self.user)
        self.assertEqual(row.tool, HOOK)
        self.assertEqual((row.op, row.outcome), ("read", "ok"))
        self.assertEqual(row.targets, [])

    def test_a_killed_call_is_logged_as_a_failed_call_not_an_answer(self):
        with mock.patch.dict(os.environ, {"AGENT_CALL_LOG": "1"}), self._killed(HOOK):
            self._hook()
        [row] = AgentCall.objects.filter(user=self.user)
        self.assertEqual(row.tool, HOOK)
        self.assertNotEqual(row.outcome, "ok")

    def test_with_the_log_off_nothing_is_written(self):
        self._wip()
        with mock.patch.dict(os.environ, {"AGENT_CALL_LOG": ""}):
            self._hook()
        self.assertFalse(AgentCall.objects.exists())
