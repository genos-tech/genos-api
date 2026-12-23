"""The read rule of a task's assignee and reporter (MIP-3591): one who is not on the project reads
the task while they are on its team (the project's, else the task's own), the rule of
`scope_guards.can_access_task`.

The rule is stated twice, `LabelAccess.task_readable` in Python and `item_lines.readable_task_q` in
SQL; both are pinned equal to `can_access_task` here, for every kind of person, and end to end
through the two routes that ask for a signed-in user only: the unread list and the open questions.
"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.label_acl import LabelAccess
from origin.search_engine.agent.tools import ToolContext
from origin.services import item_lines
from origin.services.team_membership import remove_team_member
from origin.tests.test_unread_digest import REST, UnreadBase
from origin.views.utils.scope_guards import can_access_task

User = get_user_model()
OPEN_QUESTIONS = "/api/v2/task/questions/open/"


class HolderBase(UnreadBase):
    """`holder` is on the team and on no project; `self.user` owns the team and `self.project`."""

    def setUp(self):
        super().setUp()
        self.holder = self.person("holder")

    def person(self, name, *, on_team=True, on_project=False):
        user = User.objects.create_user(
            username=name, email=f"{name}@m3591.test", password="pw12345!"
        )
        if on_team:
            TeamMembers.objects.create(team=self.team, attendee=user)
        if on_project:
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=user)
        return user

    def ctx_of(self, user):
        return ToolContext(team_id=str(self.team.team_id), user_id=str(user.id))

    def remove(self, user):
        remove_team_member(self.team.team_id, user.id)

    def held(self, title, *, assignee=None, reporter=None, **extra):
        return self.make_task(
            title,
            assignee=assignee or self.user2,
            reporter=reporter or self.user2,
            **extra,
        )

    def python_rule(self, user, *tasks):
        return set(LabelAccess(self.ctx_of(user)).tasks(t.task_id for t in tasks))

    def sql_rule(self, user, *tasks):
        ids = [t.task_id for t in tasks]
        direct = set(
            TaskMaster.objects.filter(task_id__in=ids)
            .filter(item_lines.readable_task_q(self.ctx_of(user), ""))
            .values_list("task_id", flat=True)
        )
        for task in tasks:
            TaskComments.objects.get_or_create(
                task=task,
                comment_id=1,
                defaults={"sender": self.user2, "comment_body": []},
            )
        prefixed = set(
            TaskComments.objects.filter(task_id__in=ids)
            .filter(item_lines.readable_task_q(self.ctx_of(user), "task__"))
            .values_list("task_id", flat=True)
        )
        self.assertEqual(prefixed, direct)
        return direct

    def assertReads(self, user, task, expected):
        want = {task.task_id} if expected else set()
        self.assertEqual(self.python_rule(user, task), want, "LabelAccess")
        self.assertEqual(self.sql_rule(user, task), want, "readable_task_q")
        self.assertEqual(can_access_task(task.task_id, user.id), expected, "can_access_task")


class TheHolderRule(HolderBase):
    def test_an_assignee_and_a_reporter_outside_the_project_read_while_on_the_team(self):
        for role in ("assignee", "reporter"):
            with self.subTest(role=role):
                user = self.person(f"the_{role}")
                task = self.held(role, **{role: user})
                self.assertReads(user, task, True)
                self.remove(user)
                self.assertReads(user, task, False)

    def test_a_holder_with_a_project_row_reads_without_a_team_row(self):
        guest = self.person("guest", on_team=False, on_project=True)
        self.assertReads(guest, self.held("t", assignee=guest), True)

    def test_the_teams_owner_reads_as_a_holder_without_any_row(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()
        ProjectMembers.objects.filter(project=self.project, attendee=self.user).delete()
        self.project.owner = self.user2
        self.project.save(update_fields=["owner"])
        self.assertReads(self.user, self.held("t", assignee=self.user), True)

    def test_a_holder_with_no_team_row_and_no_project_row_reads_nothing(self):
        stranger = self.person("stranger", on_team=False)
        self.assertReads(stranger, self.held("t", reporter=stranger), False)

    def test_a_task_with_no_project_asks_the_tasks_own_team(self):
        task = self.held("loose", reporter=self.holder)
        TaskMaster.objects.filter(pk=task.pk).update(project=None)
        task.refresh_from_db()
        self.assertReads(self.holder, task, True)
        self.remove(self.holder)
        self.assertReads(self.holder, task, False)

    def test_coming_back_to_the_team_gives_the_task_back(self):
        task = self.held("t", assignee=self.holder)
        self.remove(self.holder)
        self.assertReads(self.holder, task, False)
        TeamMembers.objects.filter(team=self.team, attendee=self.holder).update(is_deleted=False)
        self.assertReads(self.holder, task, True)

    def test_the_team_is_asked_once_however_many_tasks_are_held(self):
        one = [self.held("a", assignee=self.holder)]
        many = one + [self.held(f"t{i}", assignee=self.holder) for i in range(5)]

        def queries(tasks):
            with CaptureQueriesContext(connection) as seen:
                self.assertEqual(len(self.python_rule(self.holder, *tasks)), len(tasks))
            return len(seen)

        self.assertEqual(queries(many), queries(one))


class TheUnreadList(HolderBase):
    def rest(self, user):
        self.authenticate(user)
        response = self.client.get(REST, {"team_id": str(self.team.team_id)})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_a_task_comment_is_listed_for_a_holder_only_while_on_the_team(self):
        task = self.held("Quarterly numbers", reporter=self.holder)
        self.task_comment(task, "The draft is in the folder")

        body = self.rest(self.holder)
        self.assertEqual([i["task_id"] for i in body["items"]], [task.task_id])

        self.remove(self.holder)
        body = self.rest(self.holder)
        self.assertEqual(body["items"], [])
        self.assertEqual(body["stats"]["hidden"]["no_access"], 1)
        for words in ("Quarterly numbers", "The draft is in the folder"):
            self.assertNotIn(words, json.dumps(body))

    def test_the_holders_who_keep_the_task_keep_their_item(self):
        guest = self.person("guest", on_team=False, on_project=True)
        member = self.person("member", on_project=True)
        for user in (self.holder, guest, member):
            with self.subTest(user=user.username):
                task = self.held(f"for {user.username}", assignee=user)
                self.task_comment(task, "news")
                self.assertIn(task.task_id, [i.get("task_id") for i in self.rest(user)["items"]])


@override_settings(AGENT_QUESTIONS=True)
class TheOpenQuestions(HolderBase):
    def test_a_question_is_listed_for_a_holder_only_while_on_the_team(self):
        task = self.held("Pick a date", assignee=self.holder, status="WIP")
        TaskComments.objects.create(task=task, sender=self.user2, comment_id=1, comment_body=[])
        TaskQuestion.objects.create(
            team=self.team,
            task=task,
            comment_id=1,
            asked_by=self.user2,
            decider=self.holder,
            question="Friday or Monday?",
            options=["Friday", "Monday"],
        )
        self.authenticate(self.holder)
        params = {"team_id": str(self.team.team_id)}
        self.assertEqual(self.client.get(OPEN_QUESTIONS, params).json()["count"], 1)

        self.remove(self.holder)
        body = self.client.get(OPEN_QUESTIONS, params).json()
        self.assertEqual(body["questions"], [])
