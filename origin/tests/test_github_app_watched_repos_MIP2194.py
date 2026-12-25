"""The repositories Genos watches are the ones the GitHub App lists (MIP-2194):

  * `reconcile_pr_deliveries` walks the repos of the installations linked to a team, reads each with
    a read-only installation token, and skips one whose token cannot be minted;
  * the PR-column scans walk the App's repos for the requester's teams.

Switch off, nothing is watched. All GitHub traffic is mocked.
"""

from __future__ import annotations

from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from origin.models.common.github_app_models import (
    GithubAppInstallation,
    GithubAppInstallationRepository,
    GithubAppInstallationTeam,
)
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import ConnectedAccount
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_delivery_models import TaskDeliveryState
from origin.models.task.task_models import TaskMaster
from origin.services.github_watched_repos import app_repos
from origin.tests import test_reconcile_pr_deliveries as reconcile_tests
from origin.tests.github_pull_fakes import pull, pulls_response

CMD = reconcile_tests.CMD
APP_ON = dict(GITHUB_APP_ENABLED=True, BACKEND_BASE_URL="https://api.example.test")
INSTALLATION_TOKEN = "ghs_installation-token-SECRET"


class _Capturing:
    """`requests.get` stand-in that records the headers of each call."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []
        self.headers = []

    def __call__(self, url, **kwargs):
        self.calls.append(url)
        self.headers.append(kwargs.get("headers"))
        return reconcile_tests._Resp(200, self.answers[int(url.rsplit("/", 1)[1])])


def _install(team, owner, *repos, user=None, installation_id=7001, selection="selected"):
    inst = GithubAppInstallation.objects.create(
        installation_id=installation_id,
        account_login=owner,
        account_type="Organization",
        repository_selection=selection,
    )
    for name in repos:
        GithubAppInstallationRepository.objects.create(
            installation=inst, full_name=f"{owner}/{name}".lower()
        )
    GithubAppInstallationTeam.objects.create(installation=inst, team=team, linked_by=user)
    return inst


@override_settings(**APP_ON)
class TestReconcileUsesTheApp(reconcile_tests.ReconcileCase):
    def setUp(self):
        super().setUp()
        GithubAppInstallation.objects.all().delete()  # each test installs its own

    def _run_with(self, github, *, token=INSTALLATION_TOKEN):
        with (
            mock.patch(f"{CMD}.requests.get", github),
            mock.patch(f"{CMD}.installation_token", return_value=token) as minted,
        ):
            call_command("reconcile_pr_deliveries")
        return minted

    def test_a_covered_repo_is_read_with_an_installation_token(self):
        _install(self.team, "owner", "repo", user=self.user)
        self._link(self.task, 42)
        github = _Capturing({42: reconcile_tests._pr(42, merged=True)})

        minted = self._run_with(github)

        self.assertEqual(self._status(), "Closed")
        minted.assert_called_once()
        self.assertEqual(minted.call_args.args[:2], ("owner", "repo"))
        self.assertEqual(github.headers[0]["Authorization"], f"Bearer {INSTALLATION_TOKEN}")

    def test_a_repo_the_app_lists_but_that_cannot_be_read_is_skipped_with_a_warning(self):
        _install(self.team, "owner", "repo", user=self.user)
        self._link(self.task, 42)
        github = _Capturing({42: reconcile_tests._pr(42, merged=True)})

        with self.assertLogs("origin", level="WARNING") as logs:
            self._run_with(github, token=None)  # no CommandError: not an ERROR

        self.assertEqual(github.calls, [])
        self.assertTrue(any("not checked" in line for line in logs.output))
        self.assertEqual(self._status(), "Open")

    def test_only_the_teams_the_app_serves_are_written_for(self):
        # An installation linked to another team must not make this team's task close from a
        # repo that team does not own: the other team's deliveries are the only ones applied.
        stranger = reconcile_tests.User.objects.create_user(
            username="stranger2",
            email="stranger2@test.com",
            password="testpass123",
            is_email_verified=True,
            auto_close_on_pr_merge=True,
        )
        other_team = TeamMaster.objects.create(
            team_name="Other2", team_email="other2@team.com", owner=stranger
        )
        _install(other_team, "owner", "repo", user=stranger)
        mine = self._link(self.task, 42)
        github = _Capturing({42: reconcile_tests._pr(42, merged=True)})

        self._run_with(github)

        self.assertEqual(github.calls, [], "no open PR in a team the App serves: GitHub not asked")
        self.assertEqual(self._status(), "Open")
        mine.refresh_from_db()
        self.assertEqual(mine.state, TaskDeliveryState.OPEN)

    def test_a_failing_token_mint_does_not_stop_the_run_or_the_next_repo(self):
        # A bad App key raises something other than GithubAppError: one repo must not abort the
        # cron for every repo after it.
        _install(self.team, "owner", "another", "repo", user=self.user)
        self._link(self.task, 42)
        self._link(self._task(43), 41, repo="another", ref="feature/HK-43-x")
        github = _Capturing({42: reconcile_tests._pr(42, merged=True)})

        def mint(owner, repo, team_ids):
            if repo == "another":
                raise ValueError("bad key")
            return INSTALLATION_TOKEN

        with (
            mock.patch(f"{CMD}.requests.get", github),
            mock.patch(f"{CMD}.installation_token", side_effect=mint),
            self.assertLogs("origin", level="WARNING") as logs,
        ):
            call_command("reconcile_pr_deliveries")  # does not raise
        self.assertEqual(self._status(), "Closed")
        self.assertTrue(any("ValueError" in line for line in logs.output))
        self.assertFalse(any("bad key" in line for line in logs.output))

    @override_settings(GITHUB_APP_ENABLED=False)
    def test_with_the_switch_off_an_installation_is_ignored(self):
        _install(self.team, "owner", "repo", user=self.user)
        self._link(self.task, 42)
        github = _Capturing({42: reconcile_tests._pr(42, merged=True)})

        minted = self._run_with(github)

        self.assertEqual(github.calls, [])
        self.assertEqual(self._status(), "Open")
        minted.assert_not_called()


class TestWatchedRepos(TestCase):
    def setUp(self):
        self.user = reconcile_tests.User.objects.create_user(
            username="watcher", email="watcher@test.com", password="testpass123"
        )
        self.team = TeamMaster.objects.create(
            team_name="Watch", team_email="watch@team.com", owner=self.user
        )
        self.other = TeamMaster.objects.create(
            team_name="Watch2", team_email="watch2@team.com", owner=self.user
        )

    @override_settings(**APP_ON)
    def test_lists_the_repos_of_active_linked_installations_only(self):
        _install(self.team, "Acme", "API", "web", user=self.user)
        suspended = _install(self.other, "Zed", "x", user=self.user, installation_id=7002)
        from django.utils import timezone

        GithubAppInstallation.objects.filter(pk=suspended.pk).update(suspended_at=timezone.now())
        self.assertEqual(app_repos(), [("acme", "api"), ("acme", "web")])
        self.assertEqual(app_repos([self.team.pk]), [("acme", "api"), ("acme", "web")])
        self.assertEqual(app_repos([self.other.pk]), [])
        self.assertEqual(app_repos([]), [])

    @override_settings(GITHUB_APP_ENABLED=False)
    def test_is_empty_with_the_switch_off(self):
        _install(self.team, "acme", "api", user=self.user)
        self.assertEqual(app_repos(), [])


@override_settings(**APP_ON)
class TestScansWalkTheAppsRepos(TestCase):
    def setUp(self):
        cache.clear()
        self.enterContext(
            mock.patch("origin.views.common.github_views.get_valid_access_token", return_value="t")
        )
        self.client = APIClient()
        self.user = reconcile_tests.User.objects.create_user(
            username="scan-user",
            email="scan@test.com",
            password="testpass123",
            is_email_verified=True,
        )
        self.team = TeamMaster.objects.create(
            team_name="Scan Team", team_email="scan@team.com", owner=self.user
        )
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Scan",
            owner=self.user,
            project_system_user=self.user,
            code="GEN",
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            assignee=self.user,
            reporter=self.user,
            title="T",
            status="Open",
            project_task_number=42,
        )
        ConnectedAccount.objects.create(
            user=self.user,
            provider="github",
            provider_user_id="9",
            scopes=["repo"],
            access_token_encrypted="placeholder",
        )
        self.client.force_authenticate(user=self.user)

    def tearDown(self):
        cache.clear()

    def _paths(self):
        paths = []

        def side_effect(_account, path, params=None):
            paths.append(path)
            return pulls_response([pull(7, "feature/GEN-42-x", title="X")])

        return paths, side_effect

    def test_a_repo_the_app_lists_is_scanned(self):
        _install(self.team, "acme", "rocket", user=self.user)
        paths, side_effect = self._paths()
        with mock.patch("origin.views.common.github_views._github_get", side_effect=side_effect):
            resp = self.client.get(f"/api/v2/github/pulls/for-tasks/?task_ids={self.task.task_id}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(paths, ["/repos/acme/rocket/pulls"])
        self.assertEqual(len(resp.json()["pulls_by_task"][str(self.task.task_id)]), 1)

    def test_the_single_task_view_and_the_branch_view_walk_it_too(self):
        _install(self.team, "acme", "rocket", user=self.user)
        for route in (
            f"/api/v2/github/pulls/for-task/?task_id={self.task.task_id}",
            f"/api/v2/github/branches/for-task/?task_id={self.task.task_id}",
        ):
            cache.clear()
            paths, side_effect = self._paths()
            with mock.patch(
                "origin.views.common.github_views._github_get", side_effect=side_effect
            ):
                resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200, route)
            self.assertEqual(paths, ["/repos/acme/rocket/pulls"], route)

    def test_an_installation_linked_to_another_teams_is_not_walked(self):
        stranger = reconcile_tests.User.objects.create_user(
            username="scan-stranger", email="scan-stranger@test.com", password="testpass123"
        )
        other_team = TeamMaster.objects.create(
            team_name="Elsewhere", team_email="else@team.com", owner=stranger
        )
        _install(other_team, "secret-org", "vault", user=stranger)
        paths, side_effect = self._paths()
        with mock.patch("origin.views.common.github_views._github_get", side_effect=side_effect):
            self.client.get(f"/api/v2/github/pulls/for-tasks/?task_ids={self.task.task_id}")
        self.assertEqual(paths, [])

    @override_settings(GITHUB_APP_ENABLED=False)
    def test_with_the_switch_off_no_repo_is_walked(self):
        _install(self.team, "acme", "rocket", user=self.user)
        paths, side_effect = self._paths()
        with mock.patch("origin.views.common.github_views._github_get", side_effect=side_effect):
            self.client.get(f"/api/v2/github/pulls/for-tasks/?task_ids={self.task.task_id}")
        self.assertEqual(paths, [])
