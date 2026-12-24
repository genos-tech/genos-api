"""A link save and the GitHub App (MIP-3564).

A repo the App covers for the task's team already sends its events, so saving
a PR link on such a task adds no per-repo webhook: in the app's task save and
in the agent's link writes. A hook the repo already has is still looked after,
and a repo the App does not serve for that team gets its hook as before.

GitHub is mocked at the HTTP layer (`requests.*`).
"""

from unittest import mock

import requests
from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import ConnectedAccount, GithubWebhookRegistration
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.create_task import CREATE_TASK
from origin.search_engine.agent.tools.update_task import UPDATE_TASK
from origin.services.github_webhooks import ensure_webhooks_for_links

from .test_base import BaseAPITestCase
from .test_github_app_watched_repos_MIP2194 import _install

GH = "origin.services.github_webhooks"
PR = "https://github.com/genos-tech/genos-api/pull/9"
OTHER_PR = "https://github.com/genos-tech/genos-docs/pull/3"


def _link(url, number=1):
    return {"id": f"link-{number}", "url": url, "title": "PR", "isGitHub": True}


def _resp(status_code, body=None):
    resp = mock.MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 300
    resp.json.return_value = body if body is not None else {}
    resp.text = ""
    return resp


@override_settings(
    GITHUB_APP_ENABLED=True,
    GITHUB_WEBHOOK_SECRET="test-secret",
    BACKEND_BASE_URL="https://api.example.com",
)
class LinkSaveOnAppCoveredRepoTests(BaseAPITestCase):
    """The writer is connected to GitHub and could add a hook."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Website",
            code="WEB",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        ConnectedAccount.objects.create(
            user=self.user,
            provider="github",
            provider_user_id=str(self.user.id),
            scopes=["repo"],
            access_token_encrypted="placeholder",
        )
        parity = mock.patch.dict(settings.SEARCH_ENGINE, {"AGENT_PARITY_TOOLS": True})
        patches = [
            parity,
            mock.patch(f"{GH}.get_valid_access_token", return_value="ghp_xx"),
            mock.patch(f"{GH}.requests.post", return_value=_resp(201, {"id": 42})),
            mock.patch(f"{GH}.requests.patch", return_value=_resp(200)),
        ]
        started = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.mock_post, self.mock_patch = started[2], started[3]
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))

    def _save(self, *urls):
        links = [_link(url, n) for n, url in enumerate(urls)]
        ensure_webhooks_for_links(self.user, links, team_id=self.team.team_id)

    def _hooked(self):
        return sorted(GithubWebhookRegistration.objects.values_list("repo", flat=True))

    def _task(self):
        return TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            assignee=self.user,
            reporter=self.user,
            title="A task",
            status="Open",
        )

    def test_a_covered_repo_gets_no_hook(self):
        _install(self.team, "genos-tech", "genos-api")
        self._save(PR)
        self.mock_post.assert_not_called()
        self.assertEqual(self._hooked(), [])

    def test_only_the_repo_the_app_does_not_cover_gets_a_hook(self):
        _install(self.team, "genos-tech", "genos-api")
        self._save(PR, OTHER_PR)
        self.assertEqual(self._hooked(), ["genos-docs"])

    def test_a_hook_the_covered_repo_already_has_is_still_looked_after(self):
        _install(self.team, "genos-tech", "genos-api")
        GithubWebhookRegistration.objects.create(
            owner="Genos-Tech",
            repo="Genos-API",
            hook_id=1,
            registered_by=self.user,
            secret="own-secret",
            accepts_shared_secret=False,
        )
        self._save(PR)
        self.assertTrue(self.mock_patch.call_args.args[0].endswith("/genos-tech/genos-api/hooks/1"))
        self.mock_post.assert_not_called()

    def test_an_installation_linked_to_another_team_only_changes_nothing(self):
        other = TeamMaster.objects.create(team_name="O", team_email="o@x.com", owner=self.user2)
        _install(other, "genos-tech", "genos-api")
        self._save(PR)
        self.assertEqual(self._hooked(), ["genos-api"])

    def test_a_suspended_installation_changes_nothing(self):
        installation = _install(self.team, "genos-tech", "genos-api")
        installation.suspended_at = timezone.now()
        installation.save(update_fields=["suspended_at"])
        self._save(PR)
        self.assertEqual(self._hooked(), ["genos-api"])

    @override_settings(GITHUB_APP_ENABLED=False)
    def test_with_the_app_switched_off_the_hook_is_added(self):
        _install(self.team, "genos-tech", "genos-api")
        self._save(PR)
        self.assertEqual(self._hooked(), ["genos-api"])

    def test_the_apps_task_create_and_save_add_no_hook(self):
        _install(self.team, "genos-tech", "genos-api")
        self.authenticate()
        payload = {
            "team": str(self.team.team_id),
            "project": self.project.project_id,
            "assignee": str(self.user.id),
            "reporter": str(self.user.id),
            "title": "Made in the app",
            "priority": "Normal",
            "effort_level": "Low",
            "status": "Open",
            "content": None,
            "due_date": None,
            "links": [_link(PR)],
            "tags": [],
            "is_init_task": False,
        }
        created = self.client.post("/api/v2/task/", payload, format="json")
        self.assertEqual(created.status_code, 201, created.content)
        saved = self.client.put(
            "/api/v2/task/",
            {"task_id": self._task().task_id, "links": [_link(PR)]},
            format="json",
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        self.mock_post.assert_not_called()
        self.assertEqual(self._hooked(), [])

    def test_the_agents_link_writes_add_no_hook(self):
        _install(self.team, "genos-tech", "genos-api")
        with self.captureOnCommitCallbacks(execute=True):
            CREATE_TASK.run(
                {"title": "T", "project_id": self.project.project_id, "links": [{"url": PR}]},
                self.ctx,
            )
            UPDATE_TASK.run({"task_id": self._task().task_id, "links": [{"url": PR}]}, self.ctx)
        self.mock_post.assert_not_called()
        self.assertEqual(self._hooked(), [])

    def test_the_agents_link_writes_still_add_a_hook_elsewhere(self):
        with self.captureOnCommitCallbacks(execute=True):
            UPDATE_TASK.run({"task_id": self._task().task_id, "links": [{"url": PR}]}, self.ctx)
        self.assertEqual(self._hooked(), ["genos-api"])
