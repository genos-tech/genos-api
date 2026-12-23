"""Two requests at the same moment, on two database connections (MIP-3495): one code opens one
session, and one press of Continue makes one code."""

import json
import threading
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone

from origin.models.common.app_signin_models import AppSignInGrant
from origin.services import app_signin, signup_consent
from origin.tests.app_signin_client import Attempt
from origin.tests.transaction_support import CheapFlushTransactionTestCase
from origin.views.common.oauth_views import OAuthCallbackView

THREADS = 6


class AppSignInRaceTests(CheapFlushTransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="Person", email="person@example.com", password="pw-123456-long"
        )
        self.attempt = Attempt()

    def _grant(self, **fields):
        fields.setdefault("user", self.user)
        return AppSignInGrant.objects.create(
            kind="login",
            provider="google",
            **self.attempt.app,
            code_challenge=self.attempt.challenge,
            app_state=self.attempt.state,
            bind_hash=app_signin.sha256_hex("bind"),
            user_stamp=app_signin.user_stamp(self.user),
            ts_authenticated_at=timezone.now(),
            expires_at=timezone.now() + timedelta(seconds=60),
            **fields,
        )

    def _together(self, work):
        barrier = threading.Barrier(THREADS)
        results = []

        def run():
            try:
                connection.ensure_connection()
                barrier.wait(timeout=10)
                results.append(work())
            except app_signin.CodeRefused as refusal:
                results.append(refusal.reason)
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(THREADS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(len(results), THREADS)
        return results

    def test_one_code_is_claimed_once(self):
        code = app_signin.new_secret()
        self._grant(code_hash=app_signin.sha256_hex(code))
        body = self.attempt.exchange_body(code)
        results = self._together(lambda: app_signin.claim(body, kind="login"))
        self.assertEqual(len([r for r in results if isinstance(r, AppSignInGrant)]), 1)
        self.assertEqual(results.count("code_unknown"), THREADS - 1)

    def test_continue_makes_one_code(self):
        grant = self._grant()
        results = self._together(lambda: app_signin.issue_code(grant, "bind"))
        self.assertEqual(len([r for r in results if r]), 1)

    def test_continue_makes_one_account_for_a_new_person(self):
        payload = {
            "provider_user_id": "p-new",
            "email": "new@example.com",
            "email_verified": True,
            "display_name": "New",
            "name": "New",
            "address": "new@example.com",
            "granted_scopes": [],
            "access_token": "at",
            "refresh_token": None,
            "expires_in_seconds": None,
            "terms_accepted_at": timezone.now().isoformat(),
            "terms_version": signup_consent.TERMS_VERSION,
        }
        grant = self._grant(user=None, new_account=json.dumps(payload))
        view = OAuthCallbackView()
        results = self._together(
            lambda: app_signin.issue_code(grant, "bind", make_account=view.create_app_account)
        )
        self.assertEqual(len([r for r in results if r]), 1)
        self.assertEqual(get_user_model().objects.with_email("new@example.com").count(), 1)

    def test_one_start_link_is_used_once(self):
        results = self._together(lambda: app_signin.spend_ticket({"nonce": "n"}))
        self.assertEqual(sorted(results), [False] * (THREADS - 1) + [True])
