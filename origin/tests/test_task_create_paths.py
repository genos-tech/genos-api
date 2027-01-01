"""The three ways to create one task, side by side (MIP-4104): the app's `POST /task/`, the
`create_task` tool and the public API.

They share `services/task_create`. Written against the code from before that service existed, so each
answer here is what the caller gave then, the places where the three differ included. The query
counts are ceilings: the shared path may cost less, never more.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.chat.unified_models import Channel, ChannelKind, Message
from origin.models.common.api_key_models import SCOPE_WRITE, ApiKey, generate_key, hash_key
from origin.models.common.usage_models import ModelUsageCounter
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext, ToolError
from origin.search_engine.agent.tools.base import ToolForbidden
from origin.search_engine.agent.tools.create_task import CREATE_TASK
from origin.search_engine.quota import TASK_CREATE_KEY
from origin.services.archive import ARCHIVED_MESSAGE
from origin.services.milestone_service import create_milestone
from origin.tests.test_base import BaseAPITestCase
from origin.views.public.v1_views import _next_month_start

WEB = "/api/v2/task/"
PUBLIC = "/api/public/v1/tasks/"
LIMIT = "origin.search_engine.quota.get_quota"


class _Paths(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = self._project("Launch", "LAU")
        self.channel = Channel.objects.get(kind=ChannelKind.PM, legacy_chat_id=self.project.pk)
        self.sprint = self._sprint(1)
        self.milestone = create_milestone(
            self.project, reporter_id=str(self.user.id), title="M1", sprint=self.sprint
        )
        self.milestone.refresh_from_db()
        self.inside = self._row("In the milestone", milestone=self.milestone)
        TaskMaster.objects.filter(pk=self.inside.pk).update(
            parent_task_id=self.milestone.task_id, sprint=self.sprint
        )
        self.loose = self._row("In no milestone")
        self.key = generate_key()
        ApiKey.objects.create(
            user=self.user,
            team=self.team,
            name="k",
            key_hash=hash_key(self.key),
            prefix=self.key[:11],
            scope=SCOPE_WRITE,
        )
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        self.authenticate(self.user)

    def _project(self, name, code, **extra):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name=name,
            code=code,
            owner=self.user,
            project_system_user=self.user,
            **extra,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return project

    def _sprint(self, n):
        return Sprint.objects.create(
            team=self.team,
            project=self.project,
            name=f"S{n}",
            sequence_number=n,
            start_date=f"2026-0{n}-01",
            end_date=f"2026-0{n}-14",
        )

    def _row(self, title, **extra):
        return TaskMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title=title, **extra
        )

    # -- the three callers -------------------------------------------------------------------

    def web(self, **over):
        body = {
            "team": str(self.team.team_id),
            "project": self.project.project_id,
            "assignee": str(self.user.id),
            "reporter": str(self.user.id),
            "title": "New",
            "priority": "Normal",
            "effort_level": "Low",
            "status": "Open",
            "content": None,
            "due_date": None,
            "links": [],
            "tags": [],
            "is_init_task": False,
            **over,
        }
        return self.client.post(WEB, body, format="json")

    def tool(self, **over):
        return CREATE_TASK.run(
            {"title": "New", "project_id": self.project.project_id, **over}, self.ctx
        )

    def public(self, **over):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"ApiKey {self.key}")
        return client.post(
            PUBLIC, {"title": "New", "project_id": self.project.project_id, **over}, format="json"
        )

    def used(self):
        return sum(
            ModelUsageCounter.objects.filter(
                user_id=self.user.id, model_name=TASK_CREATE_KEY
            ).values_list("count", flat=True)
        )

    def new(self):
        return TaskMaster.objects.get(title="New")

    def made(self):
        return TaskMaster.objects.filter(title="New").count()

    def cards(self):
        return Message.objects.filter(channel=self.channel, task_id=self.new().task_id).count()

    def at(self, task):
        return (task.milestone_id, task.parent_task_id, task.sprint_id)


class WhoMayCreateTests(_Paths):
    def test_not_on_the_project(self):
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Theirs", code="THE", owner=self.user2
        )
        # Archived too: a stranger must not be told.
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        for res in (self.web(), self.public()):
            self.assertEqual((res.status_code, res.data), (404, {"error": "Project not found."}))
        with self.assertRaises(ToolForbidden) as caught:
            self.tool()
        self.assertEqual(
            str(caught.exception),
            f"Not authorized to create tasks in project {self.project.project_id}.",
        )
        self.assertEqual((self.made(), self.used()), (0, 0))

    def test_a_deleted_or_malformed_project(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        for res in (self.web(), self.public(), self.web(project=None)):
            self.assertEqual((res.status_code, res.data), (404, {"error": "Project not found."}))
        self.assertEqual(self.web(project="abc").status_code, 400)
        res = self.public(project_id="abc")
        self.assertEqual(
            (res.status_code, res.data), (400, {"error": "project_id must be an integer."})
        )
        with self.assertRaisesMessage(ToolError, f"Project {self.project.project_id} not found."):
            self.tool()

    def test_the_owner_without_a_member_row_may_create(self):
        ProjectMembers.objects.filter(project=self.project).delete()
        self.assertEqual(self.web().status_code, 201)
        self.assertEqual(self.public().status_code, 201)
        self.assertIn("task_id", self.tool())

    def test_an_archived_project(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        with mock.patch(LIMIT, return_value=0):  # the archive is said before the limit
            for res in (self.web(), self.public()):
                self.assertEqual(
                    (res.status_code, res.data),
                    (409, {"error": ARCHIVED_MESSAGE, "code": "archived"}),
                )
            with self.assertRaises(ToolError) as caught:
                self.tool()
        self.assertEqual(str(caught.exception), f"{ARCHIVED_MESSAGE} Nothing was created.")
        self.assertEqual((self.made(), self.used()), (0, 0))


class MonthlyLimitTests(_Paths):
    def test_at_the_limit(self):
        with mock.patch(LIMIT, return_value=0):
            res = self.web(milestone=99999999)  # the limit is said before a bad link
            self.assertEqual(res.status_code, 429)
            self.assertEqual(
                res.data,
                {
                    "error": "You've created all 0 tasks for this month. "
                    "Upgrade your plan to keep going.",
                    "limit_reached": True,
                    "used": 0,
                    "limit": 0,
                    "category": "task_create",
                },
            )
            with self.assertRaisesMessage(ToolError, "`priority` must be one of"):
                self.tool(priority="Huge")  # the tool says a bad argument first
            with self.assertRaises(ToolError) as caught:
                self.tool()
            self.assertEqual(
                str(caught.exception),
                "You've created all 0 tasks for this month. Upgrade your plan to keep going.",
            )
            # The public API: the app's answer, and when the count starts over (MIP-4115).
            public = self.public()
            self.assertEqual(public.status_code, 429)
            self.assertEqual({**res.data, "resets_at": public.data["resets_at"]}, public.data)
            self.assertNotIn("Retry-After", public)
            self.assertEqual(self.made(), 0)
        self.assertEqual(self.used(), 0)
        self.assertEqual(Message.objects.filter(channel=self.channel).count(), 0)

    def test_the_public_api_at_the_last_task(self):
        with mock.patch(LIMIT, return_value=1):
            self.assertEqual(self.public().status_code, 201)
            refused = self.public()
        self.assertEqual(refused.status_code, 429)
        self.assertEqual((refused.data["used"], refused.data["limit"]), (1, 1))
        self.assertEqual((self.made(), self.used()), (1, 1))

    def test_the_public_api_on_a_plan_without_a_limit(self):
        with mock.patch(LIMIT, return_value=None):
            self.assertEqual(self.public().status_code, 201)
        self.assertEqual(self.used(), 1)

    def test_the_public_api_says_a_wrong_request_before_the_limit(self):
        with mock.patch(LIMIT, return_value=0):
            self.assertEqual(self.public(status="banana").status_code, 400)
            self.assertEqual(self.public(title="").status_code, 400)
            self.assertEqual(self.public(project_id=99999999).status_code, 404)

    def test_resets_at_is_the_first_of_next_month_utc(self):
        for now, expected in (
            ("2026-12-31T23:59:59+00:00", "2027-01-01T00:00:00+00:00"),
            ("2027-01-01T00:00:00+00:00", "2027-02-01T00:00:00+00:00"),
            ("2027-01-31T12:00:00+00:00", "2027-02-01T00:00:00+00:00"),
        ):
            with (
                self.subTest(now=now),
                mock.patch("django.utils.timezone.now", return_value=datetime.fromisoformat(now)),
            ):
                self.assertEqual(_next_month_start(), expected)

    def test_what_is_counted(self):
        self.assertEqual(self.web().status_code, 201)
        self.assertEqual(self.used(), 1)
        self.tool()
        self.assertEqual(self.used(), 2)
        self.public()
        self.assertEqual(self.used(), 3)
        self.assertEqual(self.web(is_init_task=True).status_code, 201)
        self.assertEqual(self.used(), 4)  # the form's scaffold row is a create
        self.assertEqual(self.web(status="banana").status_code, 400)
        self.assertEqual(self.web(title=None).status_code, 400)
        self.assertEqual(self.public(status="banana").status_code, 400)
        self.assertEqual(self.used(), 4)  # a refused create costs nothing


class PlaceTests(_Paths):
    def assert_both(self, place, *, web, tool):
        for call, kwargs in ((self.web, web), (self.tool, tool)):
            out = call(**kwargs)
            self.assertNotEqual(getattr(out, "status_code", 201), 400, getattr(out, "data", None))
            self.assertEqual(self.at(self.new()), place, call.__name__)
            self.new().delete()

    def test_in_a_milestone_it_hangs_off_the_milestones_row_in_its_sprint(self):
        m = self.milestone
        self.assert_both(
            (m.milestone_id, m.task_id, self.sprint.pk),
            web={"milestone": m.milestone_id},
            tool={"milestone_id": m.milestone_id},
        )

    def test_under_the_milestones_row(self):
        m = self.milestone
        self.assert_both(
            (m.milestone_id, m.task_id, self.sprint.pk),
            web={"parent_task_id": m.task_id},
            tool={"parent_task_id": m.task_id},
        )

    def test_under_a_task_of_the_milestone(self):
        self.assert_both(
            (self.milestone.milestone_id, self.inside.task_id, self.sprint.pk),
            web={"parent_task_id": self.inside.task_id},
            tool={"parent_task_id": self.inside.task_id},
        )

    def test_under_a_task_in_no_milestone(self):
        self.assert_both(
            (None, self.loose.task_id, None),
            web={"parent_task_id": self.loose.task_id},
            tool={"parent_task_id": self.loose.task_id},
        )

    def test_nowhere(self):
        self.assert_both((None, None, None), web={}, tool={})
        res = self.web(parent_task_id="null")
        self.assertEqual((res.status_code, list(res.data)), (400, ["parent_task_id"]))

    def test_the_app_parent_wins_over_a_milestone_that_contradicts_it(self):
        self.web(
            milestone=self.milestone.milestone_id,
            parent_task_id=str(self.loose.task_id),
            sprint=self.sprint.pk,
        )
        self.assertEqual(self.at(self.new()), (None, self.loose.task_id, None))

    def test_the_app_agreeing_milestone_and_parent(self):
        self.web(
            milestone=str(self.milestone.milestone_id), parent_task_id=str(self.inside.task_id)
        )
        self.assertEqual(
            self.at(self.new()),
            (self.milestone.milestone_id, self.inside.task_id, self.sprint.pk),
        )

    def test_the_app_own_sprint_counts_only_outside_a_milestone(self):
        other = self._sprint(2)
        self.web(sprint=other.pk)
        self.assertEqual(self.at(self.new()), (None, None, other.pk))
        self.new().delete()
        self.web(sprint=other.pk, parent_task_id=self.loose.task_id)
        self.assertEqual(self.at(self.new()), (None, self.loose.task_id, other.pk))
        self.new().delete()
        self.web(sprint=other.pk, milestone=self.milestone.milestone_id)
        self.assertEqual(self.new().sprint_id, self.sprint.pk)

    def test_a_milestone_with_no_row_of_its_own(self):
        """The tool makes the missing row; the app files the task without a parent."""
        bare = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="Bare", sprint=self.sprint
        )
        MilestoneMaster.objects.filter(pk=bare.pk).update(task=None)
        self.web(milestone=bare.milestone_id)
        self.assertEqual(self.at(self.new()), (bare.milestone_id, None, self.sprint.pk))
        self.new().delete()
        self.tool(milestone_id=bare.milestone_id)
        bare.refresh_from_db()
        self.assertIsNotNone(bare.task_id)
        self.assertEqual(self.at(self.new()), (bare.milestone_id, bare.task_id, self.sprint.pk))

    def test_the_app_a_deleted_milestone(self):
        MilestoneMaster.objects.filter(pk=self.milestone.pk).update(is_deleted=True)
        self.web(milestone=self.milestone.milestone_id, sprint=self.sprint.pk)
        self.assertEqual(self.at(self.new()), (self.milestone.milestone_id, None, None))


class AfterTheRowTests(_Paths):
    def test_collaborators(self):
        """The app leaves out who could not open the task; the tool refuses the call."""
        outside = CustomUser.objects.create_user(
            username="outside", email="outside@example.com", password="x"
        )
        people = [str(self.user2.id), str(outside.id)]
        self.web(collaborators=people, assignee=str(self.user2.id))
        self.assertEqual([p.id for p in self.new().collaborators.all()], [self.user2.id])
        self.new().delete()
        with self.assertRaises(ToolError):
            self.tool(collaborators=people)
        self.assertEqual(self.made(), 0)
        self.tool(collaborators=people[:1], assignee_id=str(self.user2.id))
        self.assertEqual([p.id for p in self.new().collaborators.all()], [self.user2.id])

    def test_one_card_each_and_none_for_the_forms_scaffold(self):
        for call in (self.web, self.tool, self.public):
            call()
            self.assertEqual(self.cards(), 1, call.__name__)
            self.new().delete()
        self.web(is_init_task=True)
        self.assertEqual(self.cards(), 0)

    def test_the_project_list_is_dropped(self):
        from origin.services.task_cache import project_tasks_version

        for call in (self.web, self.tool, self.public):
            before = project_tasks_version(self.project.project_id)
            with self.captureOnCommitCallbacks(execute=True):
                call()
            after = project_tasks_version(self.project.project_id)
            self.assertNotEqual(before, after, call.__name__)

    def test_a_failing_card_does_not_fail_the_create(self):
        with mock.patch("origin.services.task_card_post._post", side_effect=OSError):
            self.assertEqual(self.web().status_code, 201)
            self.assertIn("task_id", self.tool())
            self.assertEqual(self.public().status_code, 201)

    def test_a_create_that_fails_leaves_no_task(self):
        """The tool answers "Failed to create task", and an AI app then tries again."""
        before = TaskMaster.objects.count()
        with mock.patch(
            "origin.services.task_create.sync_task_collaborators", side_effect=RuntimeError
        ):
            with self.assertRaises(ToolError):
                self.tool(collaborators=[str(self.user2.id)])
        self.assertEqual(TaskMaster.objects.count(), before)

    def test_the_app_the_same_request_twice_is_one_task(self):
        same = {"correlation_id": str(uuid.uuid4())}
        first, second = self.web(**same), self.web(**same)
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(first.data["task"]["task_id"], second.data["task"]["task_id"])
        self.assertEqual((self.made(), self.used(), self.cards()), (1, 1, 1))


class QueryCountTests(_Paths):
    #: What each create cost before the shared path (2026-12-27, main c83d6230). The tool and the
    #: public API: one more, the savepoint that keeps a task and its people together. The public API
    #: has three more since it checks and counts the monthly limit (MIP-4115).
    CEILING = {
        "web plain": 49,
        "web milestone": 61,
        "web parent in milestone": 64,
        "web parent": 58,
        "web scaffold": 25,
        "tool plain": 49,
        "tool milestone": 52,
        "tool parent in milestone": 62,
        "tool parent": 60,
        "public": 47,
    }

    def test_no_create_costs_more_than_before(self):
        m = self.milestone.milestone_id
        inside, loose = self.inside.task_id, self.loose.task_id
        cases = {
            "web plain": lambda: self.web(),
            "web milestone": lambda: self.web(milestone=m),
            "web parent in milestone": lambda: self.web(parent_task_id=inside),
            "web parent": lambda: self.web(parent_task_id=loose),
            "web scaffold": lambda: self.web(is_init_task=True),
            "tool plain": lambda: self.tool(),
            "tool milestone": lambda: self.tool(milestone_id=m),
            "tool parent in milestone": lambda: self.tool(parent_task_id=inside),
            "tool parent": lambda: self.tool(parent_task_id=loose),
            "public": lambda: self.public(),
        }
        for call in cases.values():
            call()  # warm whatever is read once per process
        counts = {}
        for name, call in cases.items():
            with CaptureQueriesContext(connection) as seen:
                call()
            counts[name] = len(seen)
        over = {n: (c, self.CEILING[n]) for n, c in counts.items() if c > self.CEILING[n]}
        self.assertEqual(over, {}, f"\n{counts}")
