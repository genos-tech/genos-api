"""`add_task_delivery` installs the repo's webhook (MIP-709).

Before this, only a PR link saved through the task UI installed our
webhook, so a repo whose PRs were only ever recorded by an agent stayed
silent: its links sat at `unknown` and branch-name auto-linking never
fired. Contract under test:

  * Recording a PR or a branch-only link calls `ensure_repo_webhook` with
    the WRITER's GitHub connection — create (201) and adopt (422) both
    leave a `GithubWebhookRegistration`, which is also what scopes the
    receiver to a team.
  * A repo we already know costs no create call.
  * No connection / no repo admin / no encryption key / a crash never fails the
    link; the result says the webhook isn't installed, in the summary
    the model reads first.
  * The webhook's own writes (`sync_pull_request`) never call it — that
    event is proof the hook exists.
  * A repo the GitHub App covers for the task's team already sends its events:
    no new hook is added and nothing is warned about (MIP-3555). A hook the
    repo already has is still looked after. Where the App does not serve that
    team for the repo, the rules above still hold.

GitHub is mocked at the HTTP layer (`requests.*`) so the real
`ensure_repo_webhook` runs; `get_valid_access_token` is mocked because
the stored token is a placeholder.
"""

from unittest import mock

import requests
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import ConnectedAccount, GithubWebhookRegistration
from origin.models.task.task_delivery_models import TaskDelivery
from origin.search_engine.agent.tools.add_task_delivery import ADD_TASK_DELIVERY
from origin.services import crypto
from origin.services.task_delivery import sync_pull_request

from .test_github_app_watched_repos_MIP2194 import _install
from .test_mcp_endpoint import McpBase
from .test_task_delivery import PR, DeliveryBase

HOOK_URL = "https://api.example.com/api/v2/github/webhook/"
GH = "origin.services.github_webhooks"


def _resp(status_code, body=None):
    resp = mock.MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 300
    resp.json.return_value = body if body is not None else {}
    resp.text = ""
    return resp


@override_settings(GITHUB_WEBHOOK_SECRET="test-secret", BACKEND_BASE_URL="https://api.example.com")
class AddTaskDeliveryWebhookTests(DeliveryBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self._connect(self.user)
        patches = [
            mock.patch(f"{GH}.get_valid_access_token", return_value="ghp_xx"),
            # The tool's own PR-state read; not what's under test here.
            mock.patch("origin.views.common.github_views._fetch_pr_by_number", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _connect(self, user):
        ConnectedAccount.objects.create(
            user=user,
            provider="github",
            provider_user_id=str(user.id),
            scopes=["repo"],
            access_token_encrypted="placeholder",
        )

    def _add(self, **args):
        return ADD_TASK_DELIVERY.run({"task_id": self.task.task_id, **args}, self.ctx)

    def _registration(self):
        return GithubWebhookRegistration.objects.filter(
            owner__iexact="genos-tech", repo__iexact="genos-api"
        ).first()

    def assertLinkedWithoutWebhook(self, result):
        self.assertTrue(TaskDelivery.objects.filter(task=self.task).exists())
        self.assertFalse(result["webhook_registered"])
        self.assertIn("genos-tech/genos-api", result["webhook_warning"])
        self.assertIn("don't reach this task's team", result["__summary__"])
        self.assertIsNone(self._registration())

    @mock.patch(f"{GH}.requests.post")
    def test_a_pr_link_installs_the_webhook_as_the_writer(self, mock_post):
        mock_post.return_value = _resp(201, {"id": 4242})
        result = self._add(pr_url=PR)
        self.assertTrue(result["webhook_registered"])
        self.assertNotIn("webhook_warning", result)
        self.assertNotIn("webhook", result["__summary__"])
        reg = self._registration()
        self.assertEqual((reg.hook_id, reg.registered_by_id), (4242, self.user.id))
        self.assertIn("/repos/genos-tech/genos-api/hooks", mock_post.call_args.args[0])
        self.assertEqual(mock_post.call_args.kwargs["json"]["config"]["url"], HOOK_URL)

    @mock.patch(f"{GH}.requests.post")
    def test_a_branch_only_link_installs_it_too(self, mock_post):
        mock_post.return_value = _resp(201, {"id": 5})
        result = self._add(branch="feat/no-task-id", repo="genos-tech/genos-api")
        self.assertTrue(result["webhook_registered"])
        self.assertEqual(self._registration().hook_id, 5)

    @mock.patch(f"{GH}.requests.patch")
    @mock.patch(f"{GH}.requests.get")
    @mock.patch(f"{GH}.requests.post")
    def test_a_hand_made_hook_is_adopted_and_its_events_fixed(
        self, mock_post, mock_get, mock_patch
    ):
        mock_post.return_value = _resp(422)
        mock_get.return_value = _resp(
            200,
            [{"id": 699786515, "events": ["push", "pull_request"], "config": {"url": HOOK_URL}}],
        )
        mock_patch.return_value = _resp(200)
        result = self._add(pr_url=PR)
        self.assertTrue(result["webhook_registered"])
        self.assertEqual(self._registration().hook_id, 699786515)
        events = [c for c in mock_patch.call_args_list if not c.args[0].endswith("/config")]
        self.assertNotIn("push", events[-1].kwargs["json"]["events"])

    @mock.patch(f"{GH}.requests.patch")
    @mock.patch(f"{GH}.requests.post")
    def test_a_known_repo_makes_no_create_call(self, mock_post, mock_patch):
        GithubWebhookRegistration.objects.create(
            owner="Genos-Tech",
            repo="Genos-API",
            hook_id=1,
            registered_by=self.user,
            secret="own-secret",
            accepts_shared_secret=False,
        )
        mock_patch.return_value = _resp(200)
        result = self._add(pr_url=PR)
        self.assertTrue(result["webhook_registered"])
        mock_post.assert_not_called()

    @mock.patch(f"{GH}.requests.post")
    def test_no_repo_admin_still_links_and_says_so(self, mock_post):
        mock_post.return_value = _resp(403)
        self.assertLinkedWithoutWebhook(self._add(pr_url=PR))

    @mock.patch(f"{GH}.requests.post")
    def test_no_github_connection_still_links_and_says_so(self, mock_post):
        ConnectedAccount.objects.filter(user=self.user).delete()
        self.assertLinkedWithoutWebhook(self._add(pr_url=PR))
        mock_post.assert_not_called()

    @mock.patch(f"{GH}.crypto.require_keyring", side_effect=crypto.KeyringMissing)
    @mock.patch(f"{GH}.requests.post")
    def test_no_encryption_key_still_links_and_says_so(self, mock_post, _keyring):
        # The hook's own secret is stored encrypted (MIP-618). Patched
        # there only: since MIP-619 no user row reads without the key.
        self.assertLinkedWithoutWebhook(self._add(pr_url=PR))
        mock_post.assert_not_called()

    @mock.patch(f"{GH}.requests.post", side_effect=RuntimeError("boom"))
    def test_a_crash_in_registration_never_fails_the_link(self, _post):
        self.assertLinkedWithoutWebhook(self._add(pr_url=PR))

    @mock.patch(f"{GH}.requests.post")
    def test_registration_uses_the_writers_connection_not_someone_elses(self, mock_post):
        """Another teammate's GitHub connection must not be borrowed to
        install a hook the writer couldn't install themselves."""
        ConnectedAccount.objects.filter(user=self.user).delete()
        self._connect(self.user2)
        self.assertLinkedWithoutWebhook(self._add(pr_url=PR))
        mock_post.assert_not_called()

    @mock.patch(f"{GH}.requests.post")
    def test_a_refused_write_installs_nothing(self, mock_post):
        """The tool must not become a way to plant our webhook on any repo:
        a caller refused by the task ACL, the tenant guard or input
        validation gets no GitHub call."""
        from origin.models.common.team_models import TeamMaster
        from origin.search_engine.agent.tools import ToolContext, ToolError

        self._connect(self.user2)
        other = TeamMaster.objects.create(team_name="O", team_email="o@x.com", owner=self.user)
        refused = [
            (ToolContext(team_id=str(self.team.team_id), user_id=str(self.user2.id)), {}),
            (ToolContext(team_id=str(other.team_id), user_id=str(self.user.id)), {}),
            (self.ctx, {"task_id": 999999}),
            (self.ctx, {"repo": "someone/else"}),
        ]
        for ctx, extra in refused:
            with self.subTest(extra=extra), self.assertRaises(ToolError):
                ADD_TASK_DELIVERY.run({"task_id": self.task.task_id, "pr_url": PR, **extra}, ctx)
        mock_post.assert_not_called()
        self.assertIsNone(self._registration())

    @mock.patch(f"{GH}.ensure_repo_webhook")
    def test_the_webhooks_own_writes_never_call_it(self, mock_ensure):
        sync_pull_request(
            owner="genos-tech",
            repo="genos-api",
            pr={"number": 7, "state": "open", "head": {"ref": "feature/HK-42-x"}},
            matched_tasks=[self.task],
            team_ids=[self.team.team_id],
        )
        self.assertTrue(TaskDelivery.objects.filter(task=self.task).exists())
        mock_ensure.assert_not_called()


@override_settings(
    GITHUB_APP_ENABLED=True,
    GITHUB_WEBHOOK_SECRET="test-secret",
    BACKEND_BASE_URL="https://api.example.com",
)
class AddTaskDeliveryGithubAppTests(DeliveryBase):
    """The writer has no GitHub connection to install a hook with, so anything
    the App does not cover ends in the warning."""

    def setUp(self):
        super().setUp()
        cache.clear()
        patches = [
            mock.patch("origin.views.common.github_views._fetch_pr_by_number", return_value=None),
            mock.patch(f"{GH}.requests.post", return_value=_resp(403)),
        ]
        self.mock_post = [p.start() for p in patches][-1]
        for p in patches:
            self.addCleanup(p.stop)

    def _add(self, **args):
        return ADD_TASK_DELIVERY.run({"task_id": self.task.task_id, **args}, self.ctx)

    def _other_team(self):
        return TeamMaster.objects.create(team_name="O", team_email="o@x.com", owner=self.user2)

    def assertNoWarning(self, result):
        self.assertTrue(result["webhook_registered"])
        self.assertNotIn("webhook_warning", result)
        self.assertNotIn("webhook", result["__summary__"])

    def assertWarned(self, result):
        self.assertFalse(result["webhook_registered"])
        self.assertIn("genos-tech/genos-api", result["webhook_warning"])
        self.assertIn("don't reach this task's team", result["__summary__"])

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

    def _connect(self):
        ConnectedAccount.objects.create(
            user=self.user,
            provider="github",
            provider_user_id=str(self.user.id),
            scopes=["repo"],
            access_token_encrypted="placeholder",
        )

    def test_no_per_repo_hook_is_added_to_a_covered_repo(self):
        self._connect()
        _install(self.team, "genos-tech", "genos-api")
        with mock.patch(f"{GH}.get_valid_access_token", return_value="ghp_xx"):
            self.assertNoWarning(self._add(pr_url=PR))
        self.mock_post.assert_not_called()
        self.assertFalse(GithubWebhookRegistration.objects.exists())

    def test_a_hook_the_covered_repo_already_has_is_still_looked_after(self):
        """Teams the App does not serve may still get their events from it."""
        self._connect()
        _install(self.team, "genos-tech", "genos-api")
        GithubWebhookRegistration.objects.create(
            owner="genos-tech",
            repo="genos-api",
            hook_id=1,
            registered_by=self.user,
            secret="own-secret",
            accepts_shared_secret=False,
        )
        with (
            mock.patch(f"{GH}.get_valid_access_token", return_value="ghp_xx"),
            mock.patch(f"{GH}.requests.patch", return_value=_resp(200)) as mock_patch,
        ):
            self.assertNoWarning(self._add(pr_url=PR))
        self.assertTrue(mock_patch.call_args.args[0].endswith("/genos-tech/genos-api/hooks/1"))
        self.mock_post.assert_not_called()

    def test_a_repo_the_installation_does_not_list_is_still_warned_about(self):
        _install(self.team, "genos-tech", "genos-frontend")
        self.assertWarned(self._add(pr_url=PR))

    def test_an_installation_linked_to_another_team_only_is_still_warned_about(self):
        _install(self._other_team(), "genos-tech", "genos-api")
        self.assertWarned(self._add(pr_url=PR))

    def test_a_suspended_installation_is_still_warned_about(self):
        installation = _install(self.team, "genos-tech", "genos-api")
        installation.suspended_at = timezone.now()
        installation.save(update_fields=["suspended_at"])
        self.assertWarned(self._add(pr_url=PR))

    @override_settings(GITHUB_APP_ENABLED=False)
    def test_with_the_app_switched_off_it_is_still_warned_about(self):
        _install(self.team, "genos-tech", "genos-api")
        self.assertWarned(self._add(pr_url=PR))


WARNING_FACT = (
    "GitHub events from genos-tech/genos-api don't reach this task's team, so this "
    "link's PR state won't update and PRs on branches named after a task won't link "
    "themselves."
)
FIX_APP = (
    " To fix it, add the repository to your team's GitHub App installation "
    "(Settings → Integrations in Genos)."
)
FIX_CONNECT = (
    " To fix it, a repository admin in that team can connect GitHub in Genos and "
    "record any PR or branch of the repository."
)
FIX_REGISTRAR = " To fix it, whoever set up the repository's webhook has to join that team."


@override_settings(GITHUB_WEBHOOK_SECRET="test-secret", BACKEND_BASE_URL="https://api.example.com")
class AddTaskDeliveryHookTeamTests(DeliveryBase):
    """A per-repo hook writes only into the teams of whoever registered it, and
    the advice in the warning follows what this server can do (MIP-3565)."""

    def setUp(self):
        super().setUp()
        cache.clear()
        patcher = mock.patch(
            "origin.views.common.github_views._fetch_pr_by_number", return_value=None
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.outsider = type(self.user).objects.create_user(
            username="outsider", email="outsider@example.com", password="x"
        )
        TeamMaster.objects.create(team_name="Else", team_email="e@x.com", owner=self.outsider)

    def _add(self):
        return ADD_TASK_DELIVERY.run({"task_id": self.task.task_id, "pr_url": PR}, self.ctx)

    def _register(self, user, **extra):
        fields = {"secret": "own-secret", "accepts_shared_secret": False, **extra}
        return GithubWebhookRegistration.objects.create(
            owner="genos-tech", repo="genos-api", hook_id=1, registered_by=user, **fields
        )

    def assertWarning(self, result, text):
        self.assertFalse(result["webhook_registered"])
        self.assertEqual(result["webhook_warning"], text)
        self.assertIn(
            "GitHub events from genos-tech/genos-api don't reach this task's team",
            result["__summary__"],
        )

    def assertNoWarning(self, result):
        self.assertTrue(result["webhook_registered"])
        self.assertNotIn("webhook_warning", result)

    def test_a_hook_that_writes_into_no_team_of_the_task_is_warned_about(self):
        self._register(self.outsider)
        self.assertWarning(self._add(), WARNING_FACT + FIX_REGISTRAR)

    def test_a_hook_of_a_registrar_who_is_gone_is_warned_about(self):
        self._register(None)
        self.assertWarning(self._add(), WARNING_FACT)

    def test_a_hook_of_a_team_member_is_not(self):
        self._register(self.user)
        self.assertNoWarning(self._add())

    @override_settings(GITHUB_APP_ENABLED=True)
    def test_the_app_covering_the_tasks_team_makes_up_for_it(self):
        self._register(self.outsider)
        _install(self.team, "genos-tech", "genos-api")
        self.assertNoWarning(self._add())

    @override_settings(GITHUB_APP_ENABLED=True)
    def test_with_the_app_the_fix_is_the_installation(self):
        self._register(self.outsider)
        self.assertWarning(self._add(), WARNING_FACT + FIX_APP)

    @override_settings(GITHUB_APP_ENABLED=True, GITHUB_CONNECT_REPO_SCOPE_REMOVED=True)
    def test_with_no_hook_at_all_the_fix_is_the_installation_too(self):
        self.assertWarning(self._add(), WARNING_FACT + FIX_APP)

    def test_without_the_app_the_fix_is_connecting_github(self):
        self.assertWarning(self._add(), WARNING_FACT + FIX_CONNECT)

    @override_settings(GITHUB_CONNECT_REPO_SCOPE_REMOVED=True)
    def test_no_fix_is_named_where_neither_can_work(self):
        self.assertWarning(self._add(), WARNING_FACT)

    def test_a_row_whose_hook_the_migration_deleted_is_not_a_working_hook(self):
        self._register(self.user, secret=None)
        with override_settings(GITHUB_APP_ENABLED=True):
            self.assertWarning(self._add(), WARNING_FACT + FIX_APP)

    def test_with_the_app_off_a_deleted_hook_is_fixed_like_no_hook(self):
        self._register(self.user, secret=None)
        self.assertWarning(self._add(), WARNING_FACT + FIX_CONNECT)

    def test_with_the_app_off_a_deleted_hook_of_another_team_needs_its_registrar(self):
        self._register(self.outsider, secret=None)
        self.assertWarning(self._add(), WARNING_FACT + FIX_REGISTRAR)


class McpDeliveryWebhookWarningTests(McpBase):
    @mock.patch(f"{GH}.crypto.require_keyring", side_effect=crypto.KeyringMissing)
    def test_the_warning_leads_the_mcp_answer(self, _keyring):
        self._key()
        text, is_error = self._tool_text(
            self._call("add_task_delivery", {"task_id": "WRD-7", "pr_url": PR})
        )
        self.assertFalse(is_error, text)
        first_line = text.splitlines()[0]
        self.assertIn("GitHub events from genos-tech/genos-api don't reach", first_line)
        self.assertIn('"webhook_warning"', text)
