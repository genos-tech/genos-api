"""`add_task_delivery` says whether the repo's events reach the task's team (MIP-709, MIP-3555).

A recorded link's PR state only stays right while the repo's events arrive, and the GitHub App
sends them. Contract under test:

  * a repo the App covers for the task's team: `webhook_registered` is true, no warning;
  * any other: the link is still recorded, `webhook_registered` is false and `webhook_warning` says
    what won't work, first in the summary the model reads. It ends with the fix where this server
    has the App;
  * a check that fails never fails the link.
"""

from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from origin.models.common.team_models import TeamMaster
from origin.models.task.task_delivery_models import TaskDelivery
from origin.search_engine.agent.tools.add_task_delivery import ADD_TASK_DELIVERY

from .test_github_app_watched_repos_MIP2194 import _install
from .test_mcp_endpoint import McpBase
from .test_task_delivery import PR, DeliveryBase

WARNING_FACT = (
    "GitHub events from genos-tech/genos-api don't reach this task's team, so this "
    "link's PR state won't update and PRs on branches named after a task won't link "
    "themselves."
)
FIX_APP = (
    " To fix it, add the repository to your team's GitHub App installation "
    "(Settings → Integrations in Genos)."
)


@override_settings(GITHUB_APP_ENABLED=True)
class AddTaskDeliveryGithubAppTests(DeliveryBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        # The tool's own PR-state read; not what's under test here.
        patcher = mock.patch(
            "origin.views.common.github_views._fetch_pr_by_number", return_value=None
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _add(self, **args):
        return ADD_TASK_DELIVERY.run({"task_id": self.task.task_id, **args}, self.ctx)

    def _other_team(self):
        return TeamMaster.objects.create(team_name="O", team_email="o@x.com", owner=self.user2)

    def assertNoWarning(self, result):
        self.assertTrue(result["webhook_registered"])
        self.assertNotIn("webhook_warning", result)
        self.assertNotIn("webhook", result["__summary__"])

    def assertWarned(self, result, text=WARNING_FACT + FIX_APP):
        self.assertTrue(TaskDelivery.objects.filter(task=self.task).exists())
        self.assertFalse(result["webhook_registered"])
        self.assertEqual(result["webhook_warning"], text)
        self.assertIn(
            "GitHub events from genos-tech/genos-api don't reach this task's team",
            result["__summary__"],
        )

    def test_a_pr_on_a_covered_repo_is_not_warned_about(self):
        _install(self.team, "genos-tech", "genos-api")
        self.assertNoWarning(self._add(pr_url=PR))
        self.assertTrue(TaskDelivery.objects.filter(task=self.task).exists())

    def test_a_branch_only_link_on_a_covered_repo_is_not_warned_about(self):
        _install(self.team, "genos-tech", "genos-api")
        self.assertNoWarning(self._add(branch="feat/no-task-id", repo="Genos-Tech/Genos-API"))

    def test_an_installation_on_all_repositories_covers_it(self):
        _install(self.team, "genos-tech", selection="all")
        self.assertNoWarning(self._add(pr_url=PR))

    def test_a_repo_no_installation_covers_is_warned_about(self):
        self.assertWarned(self._add(pr_url=PR))

    def test_a_repo_the_installation_does_not_list_is_warned_about(self):
        _install(self.team, "genos-tech", "genos-frontend")
        self.assertWarned(self._add(pr_url=PR))

    def test_an_installation_linked_to_another_team_only_is_warned_about(self):
        _install(self._other_team(), "genos-tech", "genos-api")
        self.assertWarned(self._add(pr_url=PR))

    def test_a_suspended_installation_is_warned_about(self):
        installation = _install(self.team, "genos-tech", "genos-api")
        installation.suspended_at = timezone.now()
        installation.save(update_fields=["suspended_at"])
        self.assertWarned(self._add(pr_url=PR))

    @override_settings(GITHUB_APP_ENABLED=False)
    def test_without_the_app_the_warning_names_no_fix(self):
        _install(self.team, "genos-tech", "genos-api")
        self.assertWarned(self._add(pr_url=PR), WARNING_FACT)

    def test_a_crash_in_the_check_never_fails_the_link(self):
        _install(self.team, "genos-tech", "genos-api")
        with mock.patch(
            "origin.search_engine.agent.tools.add_task_delivery.app_serves_team",
            side_effect=RuntimeError("boom"),
        ):
            self.assertWarned(self._add(pr_url=PR))


class McpDeliveryWebhookWarningTests(McpBase):
    def test_the_warning_leads_the_mcp_answer(self):
        self._key()
        text, is_error = self._tool_text(
            self._call("add_task_delivery", {"task_id": "WRD-7", "pr_url": PR})
        )
        self.assertFalse(is_error, text)
        first_line = text.splitlines()[0]
        self.assertIn("GitHub events from genos-tech/genos-api don't reach", first_line)
        self.assertIn('"webhook_warning"', text)
