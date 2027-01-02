"""MIP-3352: the questions on one task, for the task's comment list.

Pinned: the decider of an open question may answer and everyone else who can open the task only
reads it; an answered question keeps its answer (by name, where, when) with no time window; a question
closes with its task, also through a closed parent, and comes back when the task reopens; a person
who is not in the team or cannot open the task, a missing task and a deleted task are the same 404;
a View only share does not get the answer buttons; a deleted question comment and another task's
questions are not listed; everything is empty while `AGENT_QUESTIONS` is off; the read writes
nothing and its queries do not grow with the questions.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.common.team_models import TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.tools import ToolContext
from origin.services import task_questions
from origin.tests.test_base import BaseAPITestCase

BY_TASK = "/api/v2/task/questions/by-task/"
ANSWER = "/api/v2/task/questions/answer/"


@override_settings(AGENT_QUESTIONS=True)
class TaskQuestionsOfTaskTests(BaseAPITestCase):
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
        # In the team, not in the project: cannot open the task.
        self.outsider = CustomUser.objects.create_user(
            username="outsider", email="outsider@example.com", password="pw-123456"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.outsider)
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user2,
            assignee=self.user,
            title="Decide",
            status="WIP",
        )

    def _question(self, n=1, task=None, **over):
        task = task or self.task
        TaskComments.objects.create(task=task, sender=self.user2, comment_id=n, comment_body=[])
        fields = dict(
            team=self.team,
            task=task,
            comment_id=n,
            asked_by=self.user2,
            decider=self.user,
            question=f"Ship {n}?",
            options=["Yes", "No"],
            recommendation="Yes",
            due_date=timezone.now().date() + timedelta(days=2),
        )
        fields.update(over)
        return TaskQuestion.objects.create(**fields)

    def _get(self, user=None, **over):
        self.authenticate(user or self.user)
        params = {"team_id": str(self.team.team_id), "task_id": self.task.task_id, **over}
        return self.client.get(BY_TASK, {k: v for k, v in params.items() if v is not None})

    def _ctx(self, user=None):
        return ToolContext(team_id=str(self.team.team_id), user_id=str((user or self.user).id))

    def _set_status(self, task, status):
        TaskMaster.objects.filter(pk=task.pk).update(status=status)

    # -- who sees what ----------------------------------------------------------------------

    def test_the_decider_gets_the_question_and_may_answer(self):
        self._question()
        res = self._get()
        self.assertEqual(res.status_code, 200, res.content)
        [row] = res.json()["questions"]
        self.assertEqual(row["comment_id"], 1)
        self.assertEqual(row["question"], "Ship 1?")
        self.assertEqual(row["options"], ["Yes", "No"])
        self.assertEqual(row["recommendation"], "Yes")
        self.assertEqual(row["recommended_option"], "Yes")
        self.assertEqual(row["due_date"], (timezone.now().date() + timedelta(days=2)).isoformat())
        self.assertEqual(row["decider"], {"id": str(self.user.id), "name": self.user.username})
        self.assertEqual(row["asked_by"]["name"], self.user2.username)
        self.assertEqual((row["state"], row["can_answer"], row["answer"]), ("open", True, None))
        self.assertNotIn("closed_at", row)

    def test_another_member_reads_it_but_may_not_answer(self):
        self._question()
        [row] = self._get(self.user2).json()["questions"]
        self.assertEqual((row["state"], row["can_answer"]), ("open", False))
        self.assertEqual(row["decider"]["id"], str(self.user.id))

    def test_a_view_only_share_reads_but_gets_no_answer_buttons(self):
        self._question()
        with mock.patch("origin.services.share_roles.is_view_only_project", return_value=True):
            [row] = self._get().json()["questions"]
        self.assertEqual((row["state"], row["can_answer"]), ("open", False))

    def test_the_decider_who_cannot_open_the_task_any_more_gets_a_404(self):
        self._question(decider=self.outsider)
        self.assertEqual(self._get(self.outsider).status_code, 404)

    def test_no_access_no_task_and_no_team_are_refused(self):
        self._question()
        self.assertEqual(self._get(self.outsider).status_code, 404)
        self.assertEqual(self._get(task_id=999999).status_code, 404)
        self.assertEqual(self._get(task_id="x").status_code, 404)
        self.assertEqual(self._get(task_id=None).status_code, 404)
        self.assertEqual(self._get(team_id=None).status_code, 400)
        stranger = CustomUser.objects.create_user(
            username="stranger", email="stranger@example.com", password="pw-123456"
        )
        self.assertEqual(self._get(stranger).status_code, 404)
        self.task.is_deleted = True
        self.task.save()
        self.assertEqual(self._get().status_code, 404)

    def test_empty_while_the_switch_is_off(self):
        self._question()
        with override_settings(AGENT_QUESTIONS=False):
            res = self._get()
        self.assertEqual((res.status_code, res.json()), (200, {"questions": []}))

    # -- where a question stands ------------------------------------------------------------

    def test_an_answer_shows_who_where_and_when_whenever_it_was_given(self):
        self._question()
        done = self._question(2)
        task_questions.record_answer(
            self._ctx(),
            task_id=self.task.task_id,
            question_comment_id=done.comment_id,
            choice="No",
            answered_where="Claude Code terminal",
        )
        # A month old: still an answer, not a plain comment (no time window).
        TaskQuestion.objects.filter(pk=done.pk).update(
            answered_at=timezone.now() - timedelta(days=45)
        )
        by_id = {r["comment_id"]: r for r in self._get(self.user2).json()["questions"]}
        self.assertEqual(by_id[1]["state"], "open")
        row = by_id[2]
        self.assertEqual((row["state"], row["can_answer"]), ("answered", False))
        self.assertEqual(row["answer"]["choice"], "No")
        self.assertEqual(row["answer"]["by"], self.user.username)
        self.assertEqual(row["answer"]["where"], "Claude Code terminal")
        self.assertTrue(row["answer"]["at"])

    def test_answering_in_the_app_shows_up_here_and_clears_the_open_list(self):
        self._question()
        self.authenticate(self.user)
        res = self.client.post(
            ANSWER,
            {
                "team_id": str(self.team.team_id),
                "task_id": self.task.task_id,
                "comment_id": 1,
                "choice": "Yes",
                "answered_where": "Genos",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        [row] = self._get(self.user2).json()["questions"]
        self.assertEqual(row["state"], "answered")
        self.assertEqual(
            (row["answer"]["choice"], row["answer"]["by"], row["answer"]["where"]),
            ("Yes", self.user.username, "Genos"),
        )

    def test_free_text_answers_are_shown_as_text(self):
        q = self._question(options=[])
        task_questions.record_answer(
            self._ctx(),
            task_id=self.task.task_id,
            question_comment_id=q.comment_id,
            answer_text="After the call",
        )
        [row] = self._get().json()["questions"]
        self.assertEqual((row["answer"]["choice"], row["answer"]["text"]), (None, "After the call"))

    def test_it_closes_with_its_task_also_through_a_parent_and_comes_back_on_reopen(self):
        parent = TaskMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title="Parent", status="WIP"
        )
        TaskMaster.objects.filter(pk=self.task.pk).update(parent_task_id=parent.task_id)
        self._question()
        self._set_status(self.task, "Closed")
        [row] = self._get().json()["questions"]
        self.assertEqual(
            (row["state"], row["can_answer"], row["answer"]), ("closed_with_task", False, None)
        )
        self.assertTrue(row["closed_at"])
        self._set_status(self.task, "WIP")
        self.assertEqual(self._get().json()["questions"][0]["state"], "open")
        self._set_status(parent, "Closed")
        self.assertEqual(self._get().json()["questions"][0]["state"], "closed_with_task")
        self._set_status(parent, "WIP")
        self.assertEqual(self._get().json()["questions"][0]["state"], "open")
        self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).status, "WIP")

    def test_an_answered_question_stays_answered_when_the_task_closes(self):
        q = self._question()
        task_questions.record_answer(
            self._ctx(), task_id=self.task.task_id, question_comment_id=q.comment_id, choice="Yes"
        )
        self._set_status(self.task, "Closed")
        [row] = self._get().json()["questions"]
        self.assertEqual(row["state"], "answered")
        self.assertNotIn("closed_at", row)

    # -- what is listed ---------------------------------------------------------------------

    def test_a_deleted_comment_and_another_tasks_questions_are_not_listed(self):
        self._question(1)
        self._question(2)
        TaskComments.objects.create(
            task=self.task, sender=self.user2, comment_id=3, comment_body=[]
        )  # a plain comment
        TaskComments.objects.filter(task=self.task, comment_id=2).update(is_deleted=True)
        other = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            reporter=self.user2,
            assignee=self.user,
            title="Other",
            status="WIP",
        )
        self._question(1, task=other, question="Elsewhere?")
        self.assertEqual([r["comment_id"] for r in self._get().json()["questions"]], [1])

    def test_questions_come_oldest_first_and_the_newest_two_hundred_at_most(self):
        for n in (3, 1, 2):
            self._question(n)
        self.assertEqual([r["comment_id"] for r in self._get().json()["questions"]], [1, 2, 3])
        rows, _ = task_questions.questions_on_task(self.task, limit=2)
        self.assertEqual([q.comment_id for q in rows], [2, 3])

    def test_the_read_writes_nothing(self):
        self._question()
        before = list(TaskQuestion.objects.values())
        status = self.task.status
        self._get()
        self.assertEqual(list(TaskQuestion.objects.values()), before)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, status)
        self.assertEqual(TaskComments.objects.filter(task=self.task).count(), 1)

    def test_queries_do_not_grow_with_the_questions(self):
        def count():
            with CaptureQueriesContext(connection) as c:
                self._get()
            return len(c)

        self._question(1)
        count()
        base = count()
        for n in range(2, 8):
            self._question(n)
        self.assertLessEqual(count(), base)
