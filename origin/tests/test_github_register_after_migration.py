"""Registering a repo whose hook the App migration removed (MIP-3581).

The migration deletes a repo's hook at GitHub and keeps its registration row.
Such a row counts as no hook where the GitHub App does not send the repo's
events to every team the new hook would write into: the Register button and a
PR link save then add a hook and point the row at it. It belongs to the person
registering, unless that would leave out a team the row's registrar writes
into: then it stays theirs. Where the App does serve them, no hook is added.

GitHub is mocked at the HTTP layer (`requests.*`).
"""

from unittest import mock

import requests
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import ConnectedAccount, GithubWebhookRegistration
from origin.services.github_app_migration import is_migrated
from origin.services.github_webhooks import ensure_webhooks_for_links, register_repo_webhook

from .test_base import BaseAPITestCase
from .test_github_app_watched_repos_MIP2194 import _install

GH = "origin.services.github_webhooks"
HOOK_URL = "https://api.example.com/api/v2/github/webhook/"
REPO = ("genos-tech", "genos-api")
PR = "https://github.com/genos-tech/genos-api/pull/9"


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
class RegisterAfterMigrationTests(BaseAPITestCase):
    """The writer is connected to GitHub; the row's registrar is a teammate, in
    the same one team."""

    def setUp(self):
        super().setUp()
        cache.clear()
        ConnectedAccount.objects.create(
            user=self.user,
            provider="github",
            provider_user_id=str(self.user.id),
            scopes=["repo"],
            access_token_encrypted="placeholder",
        )
        self.row = GithubWebhookRegistration.objects.create(
            owner="Genos-Tech",
            repo="Genos-API",
            hook_id=1,
            registered_by=self.user2,
            secret=None,
            accepts_shared_secret=False,
        )
        patches = [
            mock.patch(f"{GH}.get_valid_access_token", return_value="ghp_xx"),
            mock.patch(f"{GH}.requests.post", return_value=_resp(201, {"id": 42})),
            mock.patch(f"{GH}.requests.patch", return_value=_resp(200)),
            mock.patch(f"{GH}.requests.get", return_value=_resp(200, [])),
            mock.patch(f"{GH}.requests.delete", return_value=_resp(204)),
        ]
        started = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        _token, self.post, self.patch, self.get, self.delete = started

    def _register(self):
        return register_repo_webhook(self.user, *REPO)

    def _second_team(self):
        return TeamMaster.objects.create(team_name="S", team_email="s@x.com", owner=self.user)

    def _team_of_the_registrar_alone(self):
        return TeamMaster.objects.create(team_name="R", team_email="r@x.com", owner=self.user2)

    def assertHooked(self, hook_id=42, registrar=None):
        (row,) = GithubWebhookRegistration.objects.all()
        self.assertEqual(
            (row.pk, row.hook_id, row.registered_by_id),
            (self.row.pk, hook_id, (registrar or self.user).id),
        )
        self.assertFalse(is_migrated(row))
        return row

    def assertRowUntouched(self):
        (row,) = GithubWebhookRegistration.objects.all()
        self.assertEqual((row.hook_id, row.registered_by_id), (1, self.user2.id))
        self.assertTrue(is_migrated(row))

    def test_with_no_installation_a_hook_is_added_and_the_row_points_at_it(self):
        registration, reason = self._register()
        self.assertEqual((registration.pk, reason), (self.row.pk, "created"))
        row = self.assertHooked()
        self.assertTrue(self.post.call_args.args[0].endswith("/genos-tech/genos-api/hooks"))
        self.assertEqual(self.post.call_args.kwargs["json"]["config"]["secret"], row.secret)
        self.assertFalse(row.accepts_shared_secret)
        self.assertEqual(registration.secret, row.secret)

    @override_settings(GITHUB_APP_ENABLED=False)
    def test_with_the_app_switched_off_a_hook_is_added(self):
        _install(self.team, *REPO)
        self.assertEqual(self._register()[1], "created")
        self.assertHooked()

    def test_with_a_suspended_installation_a_hook_is_added(self):
        installation = _install(self.team, *REPO)
        installation.suspended_at = timezone.now()
        installation.save(update_fields=["suspended_at"])
        self.assertEqual(self._register()[1], "created")
        self.assertHooked()

    def test_where_the_app_serves_every_team_of_the_writer_no_hook_is_added(self):
        _install(self.team, *REPO)
        self.assertEqual(self._register()[1], "already_registered")
        self.post.assert_not_called()
        # There is no hook at GitHub to sync.
        self.patch.assert_not_called()
        self.assertRowUntouched()

    def test_a_team_of_the_writer_the_app_does_not_serve_gets_a_hook(self):
        _install(self.team, *REPO)
        self._second_team()
        self.assertEqual(self._register()[1], "created")
        self.assertHooked()

    def test_a_registrar_with_a_team_the_writer_is_not_in_keeps_the_hook(self):
        self._team_of_the_registrar_alone()
        self._second_team()
        registration, reason = self._register()
        self.assertEqual((registration.registered_by_id, reason), (self.user2.id, "created"))
        self.assertHooked(registrar=self.user2)

    def test_where_the_app_serves_the_registrar_who_keeps_it_no_hook_is_added(self):
        other = TeamMaster.objects.create(team_name="F", team_email="f@x.com", owner=self.user2)
        TeamMembers.objects.filter(attendee=self.user2, team=self.team).delete()
        _install(other, *REPO)
        self.assertEqual(self._register()[1], "already_registered")
        self.post.assert_not_called()
        self.patch.assert_not_called()
        self.assertRowUntouched()

    def test_a_row_whose_registrar_is_gone_goes_to_the_writer(self):
        GithubWebhookRegistration.objects.filter(pk=self.row.pk).update(registered_by=None)
        self.assertEqual(self._register()[1], "created")
        self.assertHooked()

    def test_no_repo_admin_says_so_and_leaves_the_row(self):
        self.post.return_value = _resp(403)
        self.assertEqual(self._register(), (None, "no_admin"))
        self.assertRowUntouched()

    def test_no_github_connection_says_so(self):
        ConnectedAccount.objects.all().delete()
        self.assertEqual(self._register(), (None, "not_connected"))
        self.post.assert_not_called()
        self.assertRowUntouched()

    def test_a_hook_github_already_has_is_adopted_into_the_row(self):
        self.post.return_value = _resp(422)
        self.get.return_value = _resp(
            200,
            [
                {
                    "id": 77,
                    "events": ["pull_request", "issue_comment", "pull_request_review_comment"],
                    "config": {"url": HOOK_URL},
                }
            ],
        )
        registration, reason = self._register()
        self.assertEqual((registration.hook_id, reason), (77, "adopted"))
        row = self.assertHooked(77)
        # Given a secret of its own, as any adopted hook is.
        self.assertTrue(self.patch.call_args.args[0].endswith("/hooks/77/config"))
        self.assertEqual(self.patch.call_args.kwargs["json"]["secret"], row.secret)
        self.assertFalse(row.accepts_shared_secret)

    def test_a_row_hooked_meanwhile_is_kept_and_the_spare_hook_removed(self):
        def another_save_wins(*_args, **_kwargs):
            GithubWebhookRegistration.objects.filter(pk=self.row.pk).update(
                hook_id=99, secret="theirs"
            )
            return _resp(201, {"id": 42})

        self.post.side_effect = another_save_wins
        registration, reason = self._register()
        self.assertEqual((registration.hook_id, reason), (99, "already_registered"))
        self.assertEqual(GithubWebhookRegistration.objects.get().secret, "theirs")
        self.assertTrue(self.delete.call_args.args[0].endswith("/hooks/42"))

    def test_the_register_button_adds_the_hook(self):
        self.authenticate()
        response = self.client.post(
            "/api/v2/github/register-repo/",
            {"owner": REPO[0], "repo": REPO[1]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["reason"], "created")
        self.assertHooked()

    def test_a_link_save_adds_the_hook(self):
        ensure_webhooks_for_links(self.user, [{"url": PR}], team_id=self.team.team_id)
        self.assertHooked()

    def test_a_link_save_on_a_team_the_app_serves_adds_none(self):
        _install(self.team, *REPO)
        self._second_team()
        ensure_webhooks_for_links(self.user, [{"url": PR}], team_id=self.team.team_id)
        self.post.assert_not_called()
        self.assertRowUntouched()
