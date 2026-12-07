"""Passkey hardening (MIP-2981): the account with no password, and the audit of a rename."""

import time
from unittest import mock

from django.test import override_settings
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.common.passkey_models import UserPasskey
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.services import recent_auth
from origin.services.oauth.github import GitHubOAuthProvider
from origin.tests.test_passkey_signin import (
    CONFIRM,
    REAUTH_OPTIONS,
    PasskeySigninBase,
    _peek,
)

API_KEYS = "/api/v2/api-keys/"


@override_settings(PASSKEYS_ENABLED=True, FRONTEND_BASE_URL="http://localhost:3000")
class PasswordlessBase(PasskeySigninBase):
    recent_auth_gate = True

    def setUp(self):
        super().setUp()
        self.user.set_unusable_password()
        self.user.save()

    def sign_in_age(self, seconds_ago):
        refresh = RefreshToken.for_user(self.user)
        refresh[recent_auth.AUTH_TIME_CLAIM] = int(time.time()) - seconds_ago
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")

    def create_key(self, **body):
        return self.client.post(API_KEYS, {"name": "k", **body}, format="json")


class TestPasswordlessSensitiveCreation(PasswordlessBase):
    def test_a_stale_sign_in_is_refused_and_asks_for_the_passkey(self):
        self.sign_in_age(3600)
        res = self.create_key()
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["code"], recent_auth.PASSKEY_CODE)

    def test_without_a_passkey_it_asks_for_a_fresh_sign_in(self):
        UserPasskey.objects.filter(user=self.user).delete()
        self.sign_in_age(3600)
        res = self.create_key()
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["code"], recent_auth.SIGNIN_CODE)

    def test_a_fresh_provider_sign_in_passes(self):
        self.sign_in_age(10)
        self.assertNotEqual(self.create_key().status_code, 403)

    def test_the_fresh_window_is_five_minutes(self):
        self.sign_in_age(recent_auth.FRESH_SIGNIN_SECONDS + 5)
        self.assertEqual(self.create_key().status_code, 403)
        self.sign_in_age(recent_auth.FRESH_SIGNIN_SECONDS - 30)
        self.assertNotEqual(self.create_key().status_code, 403)
        self.assertEqual(recent_auth.FRESH_SIGNIN_SECONDS, 300)

    def test_a_passkey_confirmation_passes(self):
        self.sign_in_age(3600)
        res = self.client.post(REAUTH_OPTIONS, {}, format="json")
        data = res.json()
        credential = self.device.assert_(_peek(data["publicKey"]["challenge"]))
        res = self.client.post(
            CONFIRM,
            {"challenge_id": data["challenge_id"], "credential": credential},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        res = self.create_key(recent_auth_token=res.json()["recent_auth_token"])
        self.assertNotEqual(res.status_code, 403, res.content)

    def test_a_token_of_another_person_does_not_pass(self):
        self.sign_in_age(3600)
        res = self.create_key(
            recent_auth_token=recent_auth.issue(self.user2, by=recent_auth.BY_PASSWORD)
        )
        self.assertEqual(res.status_code, 403)

    @override_settings(PASSKEYS_ENABLED=False)
    def test_with_the_switch_off_nothing_changes_for_the_account(self):
        self.sign_in_age(3600)
        self.assertNotEqual(self.create_key().status_code, 403)

    def test_a_password_account_is_asked_for_its_password_as_before(self):
        self.authenticate(self.user2)
        res = self.create_key()
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["code"], recent_auth.CODE)


class TestRenameAudit(PasskeySigninBase):
    def test_a_rename_that_cannot_be_audited_is_undone(self):
        self.authenticate()
        row = UserPasskey.objects.get(user=self.user)
        before = row.label
        with mock.patch(
            "origin.views.common.passkey_views.record_security_event", return_value=None
        ):
            res = self.client.patch(
                f"/api/v2/user/passkeys/{row.pk}/", {"label": "New name"}, format="json"
            )
        self.assertEqual(res.status_code, 503)
        self.assertEqual(UserPasskey.objects.get(pk=row.pk).label, before)

    def test_a_rename_leaves_its_event(self):
        self.authenticate()
        row = UserPasskey.objects.get(user=self.user)
        res = self.client.patch(
            f"/api/v2/user/passkeys/{row.pk}/", {"label": "New name"}, format="json"
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(SecurityEvent.objects.filter(action=SecurityAction.PASSKEY_RENAMED))


class TestProviderSignInAsksTheUser(PasskeySigninBase):
    """A fresh sign-in counts as proof for a password-less account, so the provider's own page
    has to be clicked: GitHub's account picker, as Google's already is."""

    def _url(self, intent):
        return GitHubOAuthProvider().authorize_url(
            state="s", intent=intent, redirect_uri="https://example.test/cb"
        )

    def test_github_sign_in_shows_the_account_picker(self):
        self.assertIn("prompt=select_account", self._url("login"))

    def test_connecting_github_is_unchanged(self):
        self.assertNotIn("prompt=", self._url("connect"))

    @override_settings(PASSKEYS_ENABLED=False)
    def test_with_the_switch_off_github_sign_in_is_unchanged(self):
        self.assertNotIn("prompt=", self._url("login"))


class TestRefusalsAreRecordedFairly(PasskeySigninBase):
    def test_a_refused_signin_names_the_owner_as_target_not_as_actor(self):
        res = self.signin(user_verified=False)
        self.assertEqual(res.status_code, 401)
        event = SecurityEvent.objects.get(action=SecurityAction.SIGNIN_FAILED)
        self.assertIsNone(event.actor_id)
        self.assertEqual(event.target_id, str(self.user.pk))

    def test_a_spent_challenge_is_not_counted_as_a_guess(self):
        self.authenticate()
        cid, challenge, _ = self.begin(REAUTH_OPTIONS)
        body = {"challenge_id": cid, "credential": self.device.assert_(challenge)}
        self.assertEqual(self.client.post(CONFIRM, body, format="json").status_code, 200)
        self.assertEqual(self.client.post(CONFIRM, body, format="json").status_code, 401)
        self.assertFalse(SecurityEvent.objects.filter(action=SecurityAction.RECENT_AUTH_FAILED))

    @override_settings(CREDENTIAL_AUTOSUSPEND_MODE="enforce")
    def test_losing_a_race_on_the_counter_refuses_without_pausing(self):
        row = UserPasskey.objects.filter(user=self.user)

        def another_request_wins(stored, new):
            row.update(sign_count=10)
            return True

        with mock.patch("origin.services.passkeys.check_counter", side_effect=another_request_wins):
            res = self.signin(sign_count=5)
        self.assertEqual(res.status_code, 401)
        self.assertIsNone(row.get().suspended_at)
        self.assertEqual(row.get().sign_count, 10)
