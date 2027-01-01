"""`manage_task_repeat` and `get_task`'s `repeat` (MIP-4107), over MCP.

While `TASK_REPEATS_ENABLED` is off a connected app sees neither: the tool is not listed and
`get_task` says nothing about repeats.
"""

from __future__ import annotations

from datetime import date
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.common.api_key_models import SCOPE_READ
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.repeat_models import TaskRepeat
from origin.models.task.task_models import TaskMaster
from origin.services import task_repeats
from origin.tests.test_mcp_endpoint import MCP, McpBase

TOOL = "manage_task_repeat"
State = TaskRepeat.State


class _Base(McpBase):
    def setUp(self):
        super().setUp()
        plan = mock.patch("origin.services.task_repeats.plan_allows", return_value=True)
        self.plan = plan.start()
        self.addCleanup(plan.stop)
        TaskMaster.objects.filter(pk=self.task.pk).update(due_date=date(2030, 1, 25))
        self._key()

    def _tools(self, url=None):
        res = self._rpc("tools/list", url=url or self._url())
        return {t["name"]: t for t in self._result(res)["tools"]}

    def _run(self, action, task=None, **arguments):
        task_id = (task or self.task).task_id
        return self._result(self._call(TOOL, {"task_id": task_id, "action": action, **arguments}))

    def _ok(self, action, **kwargs):
        result = self._run(action, **kwargs)
        self.assertFalse(result["isError"], result["content"][0]["text"])
        return result["structuredContent"]

    def _refused(self, action, **kwargs):
        result = self._run(action, **kwargs)
        self.assertTrue(result["isError"], result["content"][0]["text"])
        return result["content"][0]["text"]

    def _get(self):
        result = self._result(self._call("get_task", {"task_id": self.task.task_id}))
        self.assertFalse(result["isError"], result["content"][0]["text"])
        return result["structuredContent"]

    def _monthly(self):
        return self._ok("set", frequency="monthly", month_day=25)


class SwitchOffTests(_Base):
    """The default."""

    def test_the_tool_is_not_listed_anywhere_and_a_call_is_to_an_unknown_tool(self):
        team = self.team.team_id
        for url in (self._url(), f"{MCP}/core?team_id={team}", f"{MCP}/tasks?team_id={team}"):
            with self.subTest(url=url):
                self.assertNotIn(TOOL, self._tools(url))
        res = self._call(
            TOOL, {"task_id": self.task.task_id, "action": "set", "frequency": "daily"}
        )
        self.assertIn("error", res.data, res.data)
        self.assertFalse(TaskRepeat.objects.exists())

    def test_get_task_says_nothing_about_repeats(self):
        with override_settings(TASK_REPEATS_ENABLED=True):
            self._monthly()
        with CaptureQueriesContext(connection) as queries:
            payload = self._get()
        self.assertNotIn("repeat", payload)
        self.assertFalse([q for q in queries if 'FROM "origin_taskrepeat"' in q["sql"]])
        self.assertNotIn("repeat", self._tools()["get_task"]["description"])


@override_settings(TASK_REPEATS_ENABLED=True)
class SwitchOnTests(_Base):
    def test_listed_on_full_core_and_tasks_as_a_change(self):
        team = self.team.team_id
        for url in (self._url(), f"{MCP}/core?team_id={team}", f"{MCP}/tasks?team_id={team}"):
            with self.subTest(url=url):
                tool = self._tools(url)[TOOL]
        self.assertEqual(
            tool["annotations"],
            {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        )
        self.assertIn("Not a scheduled report", tool["description"])
        self.assertIn("`manage_task_repeat`", self._tools()["get_task"]["description"])

    def test_a_read_key_is_refused(self):
        self._key(scope=SCOPE_READ)
        self.assertIn("read-only", self._refused("set", frequency="daily"))
        self.assertFalse(TaskRepeat.objects.exists())

    def test_what_get_task_costs(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                self._get()
            return len(captured)

        self._get()  # what only a first call does is done
        with override_settings(TASK_REPEATS_ENABLED=False):
            off = queries()
        self.assertEqual(queries(), off + 1)  # a task that does not repeat: one read of its row
        self._monthly()
        self.assertLessEqual(queries(), off + 5)

    def test_set_and_get_task_shows_it(self):
        self.assertNotIn("repeat", self._get())
        set_ = self._monthly()
        self.assertEqual(set_["display_id"], self.task.display_id)
        repeat = self._get()["repeat"]
        self.assertEqual(repeat, set_["repeat"])
        self.assertEqual(
            {k: repeat[k] for k in ("frequency", "month_day", "state", "date", "next_date")},
            {
                "frequency": "monthly",
                "month_day": 25,
                "state": "active",
                "date": "2030-01-25",
                "next_date": "2030-02-25",
            },
        )
        self.assertEqual(
            repeat["owner"], {"user_id": str(self.user.id), "username": self.user.username}
        )
        self.assertEqual(repeat["earlier_open"], {"count": 0, "task_id": None})
        rule = TaskRepeat.objects.get()
        self.assertEqual((rule.owner, rule.state), (self.user, State.ACTIVE))

    def test_a_display_id_names_the_task_and_set_replaces_the_whole_rule(self):
        self._ok("set", frequency="weekly", weekdays=[3, 0], days_before=1)
        result = self._result(
            self._call(
                TOOL, {"task_id": self.task.display_id, "action": "set", "frequency": "daily"}
            )
        )
        self.assertFalse(result["isError"], result["content"][0]["text"])
        repeat = result["structuredContent"]["repeat"]
        self.assertEqual(
            (repeat["frequency"], repeat["weekdays"], repeat["days_before"]), ("daily", [], 0)
        )
        self.assertEqual(TaskRepeat.objects.count(), 1)

    def test_nulls_for_unused_arguments_are_left_out(self):
        self._ok("set", frequency="daily", weekdays=[], month_day=None, days_before=None)

    def test_pause_resume_and_stop(self):
        self._monthly()
        paused = self._ok("pause")["repeat"]
        self.assertEqual(
            (paused["state"], paused["paused_reason"], paused["next_date"]),
            ("paused", "manual", None),
        )
        self.assertEqual(self._ok("resume")["repeat"]["state"], "active")
        self.assertIsNone(self._ok("stop")["repeat"])
        self.assertEqual(TaskRepeat.objects.get().state, State.STOPPED)
        self.assertNotIn("repeat", self._get())
        # The task itself stays as it was.
        self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).status, "Open")

    def test_without_a_repeat(self):
        self.assertIn("does not repeat", self._refused("pause"))
        self.assertIn("does not repeat", self._refused("resume"))
        result = self._run("stop")
        self.assertFalse(result["isError"])
        self.assertIn("no repeat to stop", result["content"][0]["text"])

    def test_rule_arguments_on_another_action_are_said_to_be_ignored(self):
        self._monthly()
        result = self._ok("pause", frequency="daily")
        self.assertIn("frequency", result["ignored"])
        self.assertEqual(result["repeat"]["frequency"], "monthly")

    def test_a_wrong_rule_is_answered_in_these_argument_names(self):
        self.assertIn("month_day must be", self._refused("set", frequency="monthly"))
        text = self._refused("set", frequency="daily", days_before=1)
        self.assertIn("weekly or monthly", text)
        self.assertIn("days_before must be", self._refused("set", frequency="daily", days_before=2))
        self.assertIn("frequency must be", self._refused("set"))
        self.assertIn("`action` must be", self._refused("delete"))
        self.assertFalse(TaskRepeat.objects.exists())

    def test_days_or_a_day_of_the_month_under_another_frequency_change_nothing(self):
        for arguments, right in (
            ({"frequency": "weekdays", "weekdays": [0, 3]}, "frequency: weekly"),
            ({"frequency": "daily", "weekdays": [0]}, "frequency: weekly"),
            ({"frequency": "weekly", "weekdays": [0], "month_day": 25}, "frequency: monthly"),
        ):
            with self.subTest(arguments=arguments):
                self.assertIn(right, self._refused("set", **arguments))
        self.assertFalse(TaskRepeat.objects.exists())

    def test_resume_of_one_that_is_not_paused_says_nothing_changed(self):
        self._monthly()
        result = self._run("resume")
        self.assertFalse(result["isError"])
        self.assertIn("was not paused", result["content"][0]["text"])

    def test_a_repeat_stopped_just_after_the_change(self):
        with mock.patch(
            "origin.views.public.mcp.task_repeat.manage_task_repeat.repeat_of", return_value=None
        ):
            result = self._run("set", frequency="daily")
        self.assertFalse(result["isError"])
        self.assertIn("no repeat now", result["content"][0]["text"])

    def test_the_plan(self):
        self.plan.return_value = False
        self.assertIn("Core plan", self._refused("set", frequency="daily"))
        self.assertFalse(TaskRepeat.objects.exists())
        self.plan.return_value = True
        self._monthly()
        self.plan.return_value = False
        self._ok("pause")
        self.assertIn("Core plan", self._refused("resume"))
        self._ok("stop")

    def test_the_number_of_active_repeats(self):
        with mock.patch.object(task_repeats, "MAX_ACTIVE_PER_PROJECT", 0):
            self.assertIn("active repeats", self._refused("set", frequency="daily"))
        self.assertFalse(TaskRepeat.objects.exists())

    def test_somebody_who_cannot_open_the_task(self):
        self._monthly()
        TeamMembers.objects.get_or_create(team=self.team, attendee=self.user2)
        self._key(user=self.user2)
        for action in ("set", "pause", "resume", "stop"):
            with self.subTest(action=action):
                self.assertIn("Not authorized", self._refused(action, frequency="daily"))
        rule = TaskRepeat.objects.get()
        self.assertEqual((rule.frequency, rule.state), ("monthly", State.ACTIVE))

    def test_a_task_of_another_team_reads_as_missing(self):
        other = TeamMaster.objects.create(team_name="Rivals", owner=self.user2)
        TeamMembers.objects.create(team=other, attendee=self.user2)
        project = ProjectMaster.objects.create(
            team=other,
            project_name="Theirs",
            code="THR",
            owner=self.user2,
            project_system_user=self.user2,
        )
        ProjectMembers.objects.create(team=other, project=project, attendee=self.user)
        theirs = TaskMaster.objects.create(
            team=other, project=project, reporter=self.user2, title="Theirs", status="Open"
        )
        self.assertIn("not found", self._refused("set", task=theirs, frequency="daily"))
        self.assertFalse(TaskRepeat.objects.exists())

    def test_an_archived_project(self):
        self._monthly()
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        for action in ("set", "pause", "stop"):
            with self.subTest(action=action):
                self.assertIn("archived", self._refused(action, frequency="daily"))
        rule = TaskRepeat.objects.get()
        self.assertEqual((rule.frequency, rule.state), ("monthly", State.ACTIVE))
