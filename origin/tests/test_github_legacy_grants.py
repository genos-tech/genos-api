"""Revoking the legacy GitHub OAuth grants (MIP-2091, design MIP-2057 section 6).

`revoke_legacy_github_grants` revokes the legacy `repo` grants; `GITHUB_CONNECT_REPO_SCOPE_REMOVED`
stops Connect GitHub asking for `repo`.

The rules these pin:
  * the command REPORTS by default and changes nothing (no GitHub call, no write) without `--apply`;
  * a second run is a no-op (a grant GitHub no longer knows counts as done);
  * a failure leaves the row in place and exits non-zero;
  * nothing printed or logged holds a token.

All GitHub traffic is mocked.
"""

from __future__ import annotations

from io import StringIO
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from origin.models.common.user_models import ConnectedAccount
from origin.services import crypto
from origin.services import github_legacy_grants as grants
from origin.services.oauth.github import GitHubOAuthProvider

User = get_user_model()

LEGACY_TOKEN = "gho_legacy-repo-token-SECRET"
REVOKE = "origin.services.oauth.revoke.requests.delete"


def _resp(status=200, body=None):
    resp = mock.MagicMock(spec=requests.Response)
    resp.status_code = status
    resp.json.return_value = body if body is not None else {}
    return resp


def _legacy_row(user):
    return ConnectedAccount.objects.get(user=user, provider="github")


@override_settings(GITHUB_OAUTH_CLIENT_ID="Iv1.oauthapp", GITHUB_OAUTH_CLIENT_SECRET="oauth-secret")
class RevokeGrantTests(TestCase):
    def _user(self, name):
        return User.objects.create_user(
            username=name, email=f"{name}@example.com", password="pw123456"
        )

    def _legacy_account(
        self, user, *, scopes=("read:user", "user:email", "repo"), token=LEGACY_TOKEN
    ):
        return ConnectedAccount.objects.create(
            user=user,
            provider="github",
            provider_user_id=f"gh-{user.username}",
            scopes=list(scopes),
            access_token_encrypted=crypto.encrypt(token),
        )

    def _app_account(self, user):
        return ConnectedAccount.objects.create(
            user=user,
            provider="github_app",
            provider_user_id=f"app-{user.username}",
            access_token_encrypted=crypto.encrypt("ghu_app-token"),
        )

    def _run_revoke(self, *args):
        out, err = StringIO(), StringIO()
        call_command("revoke_legacy_github_grants", *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def setUp(self):
        self.moved = self._user("moved")
        self._legacy_account(self.moved)
        self._app_account(self.moved)

    def test_default_run_reports_and_revokes_nothing(self):
        before = _legacy_row(self.moved).access_token_encrypted
        with mock.patch(REVOKE) as delete:
            out, _ = self._run_revoke()
        delete.assert_not_called()
        self.assertIn("1 legacy grant(s) eligible", out)
        self.assertIn("Dry run: nothing was changed", out)
        self.assertEqual(_legacy_row(self.moved).access_token_encrypted, before)

    def test_apply_revokes_and_clears_the_token_but_keeps_the_identity_row(self):
        with (
            mock.patch(REVOKE) as delete,
            self.assertLogs("origin.services.oauth.revoke", level="INFO") as logs,
        ):
            delete.return_value = _resp(204)
            out, err = self._run_revoke("--apply")
        delete.assert_called_once()
        self.assertEqual(delete.call_args.kwargs["json"], {"access_token": LEGACY_TOKEN})
        self.assertEqual(delete.call_args.kwargs["auth"], ("Iv1.oauthapp", "oauth-secret"))
        self.assertIn("revoked 1, already invalid 0, not done 0 of 1", out)
        row = _legacy_row(self.moved)
        self.assertEqual(crypto.decrypt(row.access_token_encrypted), "")
        self.assertIsNone(row.refresh_token_encrypted)
        self.assertEqual(row.scopes, ["read:user", "user:email"])
        self.assertTrue(
            ConnectedAccount.objects.filter(user=self.moved, provider="github_app").exists()
        )
        for text in (out, err, *logs.output):
            self.assertNotIn(LEGACY_TOKEN, text)
            self.assertNotIn(str(self.moved.id), text)

    def test_a_grant_github_no_longer_knows_counts_as_done(self):
        with mock.patch(REVOKE) as delete:
            delete.return_value = _resp(404)
            out, _ = self._run_revoke("--apply")
        self.assertIn("already invalid 1", out)
        self.assertEqual(_legacy_row(self.moved).scopes, ["read:user", "user:email"])

    def test_second_run_is_a_no_op(self):
        with mock.patch(REVOKE) as delete:
            delete.return_value = _resp(204)
            self._run_revoke("--apply")
        with mock.patch(REVOKE) as delete:
            out, _ = self._run_revoke("--apply")
        delete.assert_not_called()
        self.assertIn("0 legacy grant(s) eligible", out)

    def test_a_failure_leaves_the_row_and_fails_the_run(self):
        before = _legacy_row(self.moved).access_token_encrypted
        with mock.patch(REVOKE) as delete:
            delete.return_value = _resp(500)
            with self.assertRaises(CommandError) as ctx:
                self._run_revoke("--apply")
        self.assertIn("1 grant(s) were not revoked", str(ctx.exception))
        row = _legacy_row(self.moved)
        self.assertEqual(row.access_token_encrypted, before)
        self.assertIn("repo", row.scopes)

    def test_people_who_have_not_moved_are_left_alone_unless_asked(self):
        stay = self._user("stay")
        self._legacy_account(stay)
        with mock.patch(REVOKE) as delete:
            delete.return_value = _resp(204)
            out, _ = self._run_revoke("--apply")
        self.assertEqual(delete.call_count, 1)
        self.assertIn("1 with no GitHub App connection (not touched)", out)
        self.assertIn("repo", _legacy_row(stay).scopes)
        with mock.patch(REVOKE) as delete:
            delete.return_value = _resp(204)
            self._run_revoke("--apply", "--include-unmoved")
        self.assertEqual(delete.call_count, 1)
        self.assertNotIn("repo", _legacy_row(stay).scopes)

    def test_a_sign_in_only_token_has_no_repo_grant_to_revoke(self):
        signin = self._user("signin")
        self._legacy_account(signin, scopes=("read:user", "user:email"))
        self._app_account(signin)
        with mock.patch(REVOKE) as delete:
            delete.return_value = _resp(204)
            self._run_revoke("--apply")
        self.assertEqual(delete.call_count, 1)  # only `moved`

    def test_limit_revokes_a_first_few(self):
        other = self._user("moved2")
        self._legacy_account(other)
        self._app_account(other)
        with mock.patch(REVOKE) as delete:
            delete.return_value = _resp(204)
            out, _ = self._run_revoke("--apply", "--limit", "1")
        self.assertEqual(delete.call_count, 1)
        self.assertIn("2 legacy grant(s) eligible, 1 in this run", out)
        with mock.patch(REVOKE) as delete:
            delete.return_value = _resp(204)
            self._run_revoke("--apply", "--limit", "1")
        self.assertEqual(delete.call_count, 1)

    def test_a_token_stored_meanwhile_is_not_erased(self):
        stale = _legacy_row(self.moved)
        ConnectedAccount.objects.filter(pk=stale.pk).update(
            access_token_encrypted=crypto.encrypt("gho_new-sign-in-token")
        )
        with mock.patch(REVOKE) as delete:
            delete.return_value = _resp(204)
            outcome = grants.revoke_legacy_grant(stale)
        self.assertEqual(outcome, grants.STALE)
        self.assertEqual(
            crypto.decrypt(_legacy_row(self.moved).access_token_encrypted), "gho_new-sign-in-token"
        )

    def test_an_unreadable_token_is_skipped_not_fatal(self):
        ConnectedAccount.objects.filter(user=self.moved, provider="github").update(
            access_token_encrypted="not-a-fernet-token"
        )
        with mock.patch(REVOKE) as delete:
            with self.assertRaises(CommandError):
                self._run_revoke("--apply")
        delete.assert_not_called()

    def test_missing_oauth_app_credentials_refuse_apply(self):
        with override_settings(GITHUB_OAUTH_CLIENT_SECRET=""):
            with mock.patch(REVOKE) as delete:
                with self.assertRaises(CommandError):
                    self._run_revoke("--apply")
        delete.assert_not_called()

    def test_limit_below_one_is_refused(self):
        with self.assertRaises(CommandError):
            self._run_revoke("--limit", "0")


class RepoScopeSwitchTests(TestCase):
    """`GITHUB_CONNECT_REPO_SCOPE_REMOVED`: off by default; on, Connect GitHub never asks for `repo`."""

    def _scopes(self, intent):
        url = GitHubOAuthProvider().authorize_url(
            state="s", intent=intent, redirect_uri="https://api.example.test/cb"
        )
        from urllib.parse import parse_qs, urlparse

        return parse_qs(urlparse(url).query)["scope"][0].split()

    def test_off_by_default_connect_asks_for_repo_and_login_does_not(self):
        self.assertEqual(self._scopes("connect"), ["read:user", "user:email", "repo"])
        self.assertEqual(self._scopes("login"), ["read:user", "user:email"])

    @override_settings(GITHUB_CONNECT_REPO_SCOPE_REMOVED=True)
    def test_on_connect_asks_for_sign_in_scopes_only(self):
        self.assertEqual(self._scopes("connect"), ["read:user", "user:email"])
        self.assertEqual(self._scopes("login"), ["read:user", "user:email"])

    @override_settings(GITHUB_CONNECT_REPO_SCOPE_REMOVED=True, GITHUB_APP_ENABLED=False)
    def test_the_switch_does_not_depend_on_the_app_being_on(self):
        # A rollback of the App switch must not bring the broad scope back.
        self.assertNotIn("repo", self._scopes("connect"))
