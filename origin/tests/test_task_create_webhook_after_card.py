"""Registering a task's GitHub webhook comes after its chat card and its quota count (MIP-3615).

The registration calls GitHub, so a task save writes everything of its own first and hands the
call to the after-save pool, which runs it off the request thread.
"""

from unittest import mock

from origin.models.chat.unified_models import Message
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine.quota import TASK_CREATE_KEY, get_used_month
from origin.services import after_save
from origin.tests.test_base import BaseAPITestCase

URL = "/api/v2/task/"
REGISTER = "origin.views.task.task_views.ensure_webhooks_for_links"
LINKS = [{"title": "PR", "url": "https://github.com/acme/site/pull/7"}]


class WebhookAfterCardTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="P", owner=self.user, project_system_user=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.authenticate()

    def _body(self, **extra):
        return {
            "team": str(self.team.team_id),
            "project": self.project.project_id,
            "assignee": str(self.user.id),
            "reporter": str(self.user.id),
            "title": "Ship it",
            "priority": "Normal",
            "effort_level": "Low",
            "status": "Open",
            "content": [],
            "due_date": None,
            "links": LINKS,
            "tags": [],
            "is_init_task": False,
            **extra,
        }

    def _send(self, method, body):
        with self.captureOnCommitCallbacks(execute=True):
            return getattr(self.client, method)(URL, body, format="json")

    def _draft(self):
        return TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="",
            status="Open",
            reporter=self.user,
            is_init_task=True,
        )

    def _written(self):
        """`(cards in the project chat, tasks counted this month)`."""
        return (
            Message.objects.filter(task_id__isnull=False, is_thread_reply=False).count(),
            get_used_month(str(self.user.id), TASK_CREATE_KEY),
        )

    def test_a_create_has_its_card_and_its_count_when_github_is_called(self):
        seen = []
        with mock.patch(REGISTER, side_effect=lambda *a, **kw: seen.append(self._written())):
            res = self._send("post", self._body())

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(seen, [(1, 1)])

    def test_a_finalized_form_has_its_card_when_github_is_called(self):
        draft = self._draft()
        seen = []
        with mock.patch(REGISTER, side_effect=lambda *a, **kw: seen.append(self._written()[0])):
            res = self._send("put", self._body(task_id=draft.task_id))

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(seen, [1])

    def test_the_answer_does_not_wait_for_github(self):
        queued = []
        submit = after_save.submit

        def hold_github(lane, key, fn, *args):
            if lane == after_save.GITHUB:
                queued.append((fn, args))
            else:
                submit(lane, key, fn, *args)

        with (
            mock.patch.object(after_save, "submit", side_effect=hold_github),
            mock.patch(REGISTER) as register,
        ):
            res = self._send("post", self._body())

            self.assertEqual(res.status_code, 201, res.data)
            register.assert_not_called()
            for fn, args in queued:
                fn(*args)

        register.assert_called_once_with(self.user, LINKS, team_id=self.team.team_id)

    def test_a_task_without_links_queues_nothing(self):
        with mock.patch(REGISTER) as register:
            res = self._send("post", self._body(links=[]))

        self.assertEqual(res.status_code, 201, res.data)
        register.assert_not_called()

    def test_a_registration_that_fails_does_not_fail_the_create(self):
        with mock.patch(REGISTER, side_effect=TimeoutError):
            res = self._send("post", self._body())

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self._written(), (1, 1))
