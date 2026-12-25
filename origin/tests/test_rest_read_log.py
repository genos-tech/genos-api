"""A read with an API key over REST is a row of the agent call log (MIP-3102): ids and counts only.

Pinned: one row for each endpoint and object in ten minutes, lists too; the ids the caller named
and none of what came back; refused, missing and written things leave no row; the log off means no
work; a failing write never fails the request; the views about what an AI app is doing leave these
rows out; and a new readable endpoint must have a name.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.db import DatabaseError
from django.utils import timezone

from origin.models.common.agent_call_models import AgentCall
from origin.models.common.api_key_models import SCOPE_READ, ApiKey
from origin.services import agent_calls, agent_sessions, agent_track_record, task_presence
from origin.tests.test_public_api_v1 import ME, PROJECTS, TASKS, PublicApiBase
from origin.views.public import v1_views

WEEK = timedelta(days=7)


class ReadLogBase(PublicApiBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {agent_calls.FLAG_ENV: "1"})
        env.start()
        self.addCleanup(env.stop)
        cache.clear()
        self.addCleanup(cache.clear)
        self._key(scope=SCOPE_READ)
        self.key = ApiKey.objects.get(user=self.user)

    def get(self, path, status=200, **headers):
        response = self.client.get(path, **headers)
        self.assertEqual(response.status_code, status, response.content)
        return response

    def detail(self, task=None, status=200):
        return self.get(f"{TASKS}{(task or self.task).task_id}/", status)

    def only(self):
        rows = list(AgentCall.objects.all())
        self.assertEqual(len(rows), 1, [(r.tool, r.targets) for r in rows])
        return rows[0]


class TestTheRow(ReadLogBase):
    def test_reading_a_task_names_it(self):
        response = self.detail()
        row = self.only()
        self.assertEqual((row.tool, row.op, row.outcome), ("rest_get_task", "read", "ok"))
        self.assertEqual(row.targets, [{"type": "task", "id": str(self.task.task_id)}])
        self.assertEqual((row.user_id, row.credential_kind), (self.user.id, "api_key"))
        self.assertEqual(row.credential_id, str(self.key.id))
        self.assertEqual(str(row.team_id), str(self.team.team_id))
        self.assertEqual((row.count, row.result_chars), (1, len(response.content)))
        self.assertTrue(row.run_id)

    def test_a_list_names_what_was_asked_for_and_not_what_came_back(self):
        self.get(TASKS + self._q())
        self.assertEqual(self.only().targets, [])
        self.get(TASKS + self._q(f"&project_id={self.project.project_id}"))
        row = AgentCall.objects.exclude(targets=[]).get()
        self.assertEqual((row.tool, row.op), ("rest_list_tasks", "search"))
        self.assertEqual(row.targets, [{"type": "project", "id": str(self.project.project_id)}])
        self.assertEqual(str(row.team_id), str(self.team.team_id))

    def test_the_other_two_reads(self):
        self.get(ME)
        self.get(PROJECTS + self._q())
        self.assertEqual(
            sorted(AgentCall.objects.values_list("tool", "op")),
            [("rest_list_projects", "search"), ("rest_me", "read")],
        )

    def test_no_text_of_the_request_or_the_answer_is_kept(self):
        self.get(
            TASKS + self._q("&q=SECRET-WORDS"),
            HTTP_USER_AGENT="curl/8.1 (SECRET-MACHINE)",
            REMOTE_ADDR="203.0.113.9",
        )
        self.detail()
        self.get(ME)
        kept = json.dumps(list(AgentCall.objects.values()), default=str)
        for text in ("SECRET", "Visible", "203.0.113", "curl", self.user.email, self.key.prefix):
            self.assertNotIn(text, kept)


class TestRepeats(ReadLogBase):
    def test_the_same_read_within_ten_minutes_is_one_row(self):
        for _ in range(3):
            self.detail()
            self.get(TASKS + self._q())
        self.assertEqual(
            sorted(AgentCall.objects.values_list("tool", "count")),
            [("rest_get_task", 3), ("rest_list_tasks", 3)],
        )
        AgentCall.objects.update(ts=timezone.now() - timedelta(minutes=11))
        self.detail()
        self.assertEqual(AgentCall.objects.filter(tool="rest_get_task").count(), 2)

    def test_another_key_is_another_row(self):
        self.detail()
        self._key(scope=SCOPE_READ)
        self.detail()
        self.assertEqual(AgentCall.objects.count(), 2)


class TestWhatLeavesNoRow(ReadLogBase):
    def test_a_read_that_was_not_answered(self):
        self.detail(self.other_task, 404)
        self.get(TASKS, 400)
        self.get(TASKS + self._q(f"&project_id={self.other_project.project_id}"), 404)
        self.client.credentials()
        self.get(ME, 401)
        self.assertFalse(AgentCall.objects.exists())

    def test_a_change(self):
        self._key()
        path = f"{TASKS}{self.task.task_id}/"
        self.assertEqual(self.client.patch(path, {"title": "New"}).status_code, 200)
        self.assertFalse(AgentCall.objects.exists())

    def test_with_the_log_off_no_work_is_done(self):
        with mock.patch.dict(os.environ, {agent_calls.FLAG_ENV: ""}):
            with mock.patch.object(agent_calls, "schedule_rest_read") as schedule:
                self.detail()
        schedule.assert_not_called()


class TestItNeverFailsTheRequest(ReadLogBase):
    def test_a_failing_insert(self):
        with mock.patch.object(agent_calls, "_save", side_effect=DatabaseError("no")):
            with self.assertLogs("origin.services.agent_calls", "WARNING"):
                self.assertEqual(self.detail().json()["id"], self.task.task_id)

    def test_a_failure_while_gathering_the_facts(self):
        with mock.patch.object(agent_calls, "identify", side_effect=RuntimeError("no")):
            with self.assertLogs("origin.views.public.v1_views", "WARNING"):
                self.detail()
        self.assertFalse(AgentCall.objects.exists())


class TestWhoReadsTheRows(ReadLogBase):
    def setUp(self):
        super().setUp()
        self.detail()
        self.detail()
        self.get(TASKS + self._q())
        self.since = timezone.now() - WEEK

    def test_the_person_sees_a_session_of_their_key(self):
        found = agent_sessions.build(
            viewer_id=self.user.id, team_id=str(self.team.team_id), since=self.since
        )
        self.assertEqual(found["total"], 1)
        session = found["items"][0]
        self.assertEqual((session["agent"], session["opened"]), ("api_key", 2))
        self.assertEqual((session["searched"], session["changed"]), (1, 0))
        self.assertEqual(
            session["items"], [{"type": "task", "id": str(self.task.task_id), "changed": False}]
        )

    def test_the_operator_report_counts_every_request(self):
        out = StringIO()
        with mock.patch(
            "origin.management.commands.operator_cutoff.getpass.getuser", return_value="oncall"
        ):
            call_command(
                "operator_access_report",
                "api-key",
                str(self.key.id),
                "--reason",
                "leaked",
                stdout=out,
            )
        self.assertIn("rest_get_task  ok  1  2", out.getvalue())
        self.assertIn("rest_list_tasks  ok  1  1", out.getvalue())
        self.assertRegex(out.getvalue(), r"task: 1 ids, 1 rows")

    def test_a_script_is_not_an_ai_app_at_work_on_the_task(self):
        def presence():
            return task_presence.presence_for_tasks(
                [self.task.task_id], self.user.id, str(self.team.team_id)
            )

        self.assertEqual(presence(), {})
        AgentCall.objects.filter(tool="rest_get_task").update(tool="get_task")
        self.assertIn(self.task.task_id, presence())

    def test_the_share_of_refused_calls_does_not_move(self):
        def calls():
            counted = {}

            def row(label):
                return counted.setdefault(label, {"calls_refused": {"of": 0, "count": 0}})

            agent_track_record._calls(self.user.id, str(self.team.team_id), self.since, row, None)
            return counted

        self.assertEqual(calls(), {})
        AgentCall.objects.filter(tool="rest_get_task").update(tool="get_task")
        self.assertEqual(calls()["api_key"]["calls_refused"]["of"], 1)


class TestEveryReadHasAName(ReadLogBase):
    def test_every_view_that_answers_a_get_is_named(self):
        named = {
            view.rest_read
            for view in v1_views.PublicApiView.__subclasses__()
            if hasattr(view, "get")
        }
        self.assertEqual(named, set(agent_calls.REST_TOOLS))
