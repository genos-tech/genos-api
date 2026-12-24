"""The icon number sent with a push counts the agents' open questions (MIP-3446).

The app adds them to its Inbox number (`GET /task/questions/open/`), so the push does too: the same
rows, the same cap, nothing while `AGENT_QUESTIONS` is off.
"""

from __future__ import annotations

import uuid
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.common.notification_models import PushSubscription
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.tools import ToolContext, ToolError
from origin.services import task_questions, webpush_dispatch
from origin.tests.test_unread_badge import JOIN_TEAM, LOCMEM, _Fixture, _plans
from origin.views.public.mcp import tools as mcp_tools


class _Questions(_Fixture):
    def project_in(self, team):
        project = ProjectMaster.objects.create(
            team=team,
            project_name=f"p-{uuid.uuid4().hex[:6]}",
            code=uuid.uuid4().hex[:4].upper(),
            owner=self.other,
            project_system_user=self.other,
        )
        for user in (self.me, self.other):
            ProjectMembers.objects.create(team=team, project=project, attendee=user)
        return project

    def task(self, team=None, **kw):
        team = team or self.team_a
        kw.setdefault("status", "WIP")
        return TaskMaster.objects.create(
            team=team,
            project=self.project_in(team),
            reporter=self.other,
            assignee=self.me,
            title="Decide",
            **kw,
        )

    def question(self, task=None, **kw):
        task = task or self.task()
        comment_id = TaskComments.objects.filter(task=task).count() + 1
        TaskComments.objects.create(
            task=task, sender=self.other, comment_id=comment_id, comment_body=[]
        )
        return TaskQuestion.objects.create(
            team_id=task.team_id,
            task=task,
            comment_id=comment_id,
            asked_by=self.other,
            decider=self.me,
            question="Ship?",
            **kw,
        )


@override_settings(AGENT_QUESTIONS=True)
class QuestionTermTests(_Questions):
    def test_open_questions_are_added_to_the_rest(self):
        self.inbox(JOIN_TEAM)
        self.question()
        self.question()
        self.assertEqual(self.badge(), 3)

    def test_answered_deleted_and_closed_task_questions_do_not_count(self):
        answered = self.question()
        TaskQuestion.objects.filter(pk=answered.pk).update(answered_at=answered.created_at)
        gone = self.question()
        TaskComments.objects.filter(task=gone.task, comment_id=gone.comment_id).update(
            is_deleted=True
        )
        self.question(self.task(status="Closed"))
        self.assertEqual(self.badge(), 0)

    def test_the_app_s_cap_applies(self):
        task = self.task()
        for _ in range(3):
            self.question(task)
        with mock.patch.object(task_questions.open_for_decider, "__defaults__", (2,)):
            self.assertEqual(self.badge(), 2)

    def test_only_the_team_of_the_push_and_every_team_without_one(self):
        self.question()
        self.question(self.task(self.team_b))
        self.question(self.task(self.team_b))
        self.assertEqual(self.badge("a"), 1)
        self.assertEqual(self.badge("b"), 2)
        self.assertEqual(self.badge(None), 3)

    def test_it_is_the_number_the_app_reads(self):
        self.question()
        self.question(self.task(status="Closed"))
        self.authenticate(self.me)
        resp = self.client.get(
            "/api/v2/task/questions/open/", {"team_id": str(self.team_a.team_id)}
        )
        self.assertEqual(resp.data["count"], self.badge())

    @_plans(None)  # the reader's plan is asked once and then cached
    def test_queries_do_not_grow_with_the_questions(self):
        def queries():
            with CaptureQueriesContext(connection) as ctx:
                self.badge()
            return len(ctx)

        self.question()
        small = queries()
        for _ in range(5):
            self.question()
        self.assertEqual(queries(), small)


class SwitchedOffTests(_Questions):
    @override_settings(AGENT_QUESTIONS=False)
    def test_nothing_is_added_or_read(self):
        self.question()
        for team in ("a", None):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.badge(team), 0)
            self.assertNotIn(TaskQuestion._meta.db_table, str(ctx.captured_queries))


@override_settings(AGENT_QUESTIONS=True, CACHES=LOCMEM)
class NewQuestionPushTests(_Questions):
    """`add_comment` with a `question` over MCP, with `on_commit` running at once, as it does when
    the request holds no transaction."""

    def setUp(self):
        super().setUp()
        cache.clear()
        PushSubscription.objects.create(
            user=self.me, endpoint="https://example.com/s", p256dh="p256", auth="auth"
        )
        self.the_task = self.task()

    def ask(self):
        ctx = ToolContext(
            team_id=str(self.team_a.team_id), user_id=str(self.other.id), surface="mcp"
        )
        with (
            mock.patch.object(webpush_dispatch, "vapid_configured", return_value=True),
            mock.patch.object(webpush_dispatch, "send_web_push") as send,
            mock.patch.object(
                webpush_dispatch, "_off_request", side_effect=lambda key, f, *a: f(*a)
            ),
            mock.patch.object(
                webpush_dispatch._executor, "submit", side_effect=lambda f, **kw: f(**kw)
            ),
            mock.patch("origin.services.email_enqueue.enqueue_email_to_user"),
            mock.patch.object(webpush_dispatch.transaction, "on_commit", lambda f, *a, **kw: f()),
        ):
            result = mcp_tools.call(
                "add_comment",
                {
                    "task_id": self.the_task.task_id,
                    "body_text": "One thing.",
                    "question": {"text": "Ship on Friday?"},
                },
                ctx,
                "write",
                on_unknown_tool=lambda name: ToolError(name),
            )
        self.assertFalse(result.get("isError"), result)
        return send

    # The comment's task header is new in the project chat, so that chat is 1 of the number.

    def test_the_push_for_a_new_question_counts_it(self):
        send = self.ask()
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["payload"]["badge_count"], 2)

    def test_the_push_still_goes_when_filing_the_question_fails(self):
        with mock.patch.object(TaskQuestion.objects, "create", side_effect=RuntimeError("db")):
            send = self.ask()
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["payload"]["badge_count"], 1)
