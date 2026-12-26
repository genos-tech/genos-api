"""Sign in with Apple in a browser (MIP-3967): it opens an account that already signs in with
Apple, and makes none.

Apple is played by `FakeApple` of the phone app's tests, with real keys. Nothing here talks to
Apple.
"""

import base64
import hashlib
import os
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.common.app_signin_models import AppSignInGrant
from origin.models.common.apple_revocation_models import AppleRevocation
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.user_models import ConnectedAccount
from origin.services import apple_signin, recent_auth
from origin.tests.app_signin_client import Attempt
from origin.tests.test_apple_signin import APP, APPLE_RSA, KEY_ID, OUR_PEM, TEAM, FakeApple
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

FRONTEND = "https://app.example.test"
BACKEND = "https://api.example.test"
INITIATE = "/api/v2/oauth/apple/initiate/"
CALLBACK = "/api/v2/oauth/apple/callback/"
PROVIDERS = "/api/v2/user/signin/providers/"
CLIENT = "dev.genosai.web"
SUB = "apple-sub-1"
RELAY = "k7f3q9@privaterelay.appleid.com"


@override_settings(
    APNS_TEAM_ID=TEAM,
    FRONTEND_BASE_URL=FRONTEND,
    BACKEND_BASE_URL=BACKEND,
    APP_BROWSER_SIGNIN_ENABLED=True,
    APP_SESSION_ENABLED=True,
    CORS_ALLOWED_ORIGINS=[FRONTEND],
    GOOGLE_OAUTH_CLIENT_ID="goog-id",
    GOOGLE_OAUTH_CLIENT_SECRET="goog-secret",
)
class _Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        env = patch.dict(
            os.environ,
            {
                "APPLE_WEB_SIGNIN_ENABLED": "true",
                "APPLE_SIGNIN_KEY": OUR_PEM.replace("\n", "\\n"),
                "APPLE_SIGNIN_KEY_ID": KEY_ID,
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.apple = FakeApple()
        self.sent = []
        self.open_transactions = []

        def post(url, data=None, **kwargs):
            self.sent.append(data)
            self.open_transactions.append(len(connection.savepoint_ids))
            return self.apple.post(url, data=data, **kwargs)

        for target, fake in (
            ("origin.services.apple_signin._signing_key", lambda token: APPLE_RSA.public_key()),
            ("origin.services.apple_signin.requests.post", post),
        ):
            patcher = patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.browser = APIClient()

    def apple_user(self, sub=SUB, email=RELAY, **fields):
        """An account as the phone app makes it."""
        user = User.objects.create(
            email=email,
            username="Hanako",
            primary_auth_provider="apple",
            is_email_verified=True,
            **fields,
        )
        user.set_unusable_password()
        user.save()
        ConnectedAccount.objects.create(
            user=user,
            provider="apple",
            provider_user_id=sub,
            provider_email=email,
            scopes=["name", "email", "client:" + APP],
            is_login_identity=True,
        )
        return user

    def start(self, **query):
        response = self.browser.get(INITIATE, {"intent": "login", **query})
        self.assertEqual(response.status_code, 302, response.content)
        sent = {k: v[0] for k, v in parse_qs(urlparse(response["Location"]).query).items()}
        return response, sent

    def token(self, nonce, *, sub=SUB, aud=CLIENT, drop=("email", "email_verified"), **claims):
        """Apple's identity token for the web: with no scope asked, it names no address."""
        if "email" in claims:
            drop = ()
        return self.apple.identity_token(
            sub=sub, aud=aud, nonce=nonce, drop=(*drop, "is_private_email"), **claims
        )

    def come_back(self, sent, *, browser=None, token_nonce=None, **claims):
        """Apple's redirect back to us: a GET, with a code and our state."""
        token = self.token(token_nonce or sent["nonce"], **claims)
        return (browser or self.browser).get(
            CALLBACK, {"code": self.apple.code_for(token), "state": sent["state"]}
        )

    def sign_in(self, **claims):
        _, sent = self.start()
        return self.come_back(sent, **claims)

    def assert_refused(self, response, reason, **more):
        self.assertEqual(response.status_code, 302)
        url = urlparse(response["Location"])
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", f"{FRONTEND}/oauth/success")
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.assertEqual(query, {"error": reason, **more})
        self.assertNotIn("refresh", response.cookies)


class SwitchTests(_Base):
    def test_off_until_switched_on(self):
        with patch.dict(os.environ, {"APPLE_WEB_SIGNIN_ENABLED": ""}):
            self.assertEqual(self.browser.get(PROVIDERS).json(), {"apple": False})
            self.assertEqual(self.browser.get(INITIATE).status_code, 404)
            self.assert_refused(
                self.browser.get(CALLBACK, {"code": "c", "state": "s"}), "unknown_provider"
            )

    def test_the_phone_app_switch_does_not_open_the_web(self):
        with patch.dict(
            os.environ, {"APPLE_WEB_SIGNIN_ENABLED": "", "APPLE_APP_SIGNIN_ENABLED": "true"}
        ):
            self.assertEqual(self.browser.get(INITIATE).status_code, 404)

    def test_needs_the_key(self):
        with patch.dict(os.environ, {"APPLE_SIGNIN_KEY": ""}):
            self.assertEqual(self.browser.get(PROVIDERS).json(), {"apple": False})
            self.assertEqual(self.browser.get(INITIATE).status_code, 404)

    @override_settings(APP_SESSION_ENABLED=False, APP_BROWSER_SIGNIN_ENABLED=False)
    def test_on_without_anything_of_the_phone_app(self):
        self.assertEqual(self.browser.get(PROVIDERS).json(), {"apple": True})
        self.start()

    def test_the_answer_needs_no_session_and_reads_none(self):
        self.browser.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")
        response = self.browser.get(PROVIDERS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"apple": True})


class StartTests(_Base):
    def test_asks_apple_for_no_name_and_no_address_so_it_returns_with_a_redirect(self):
        response, sent = self.start()
        self.assertTrue(
            response["Location"].startswith("https://appleid.apple.com/auth/authorize?")
        )
        state, nonce = sent.pop("state"), sent.pop("nonce")
        self.assertEqual(
            sent,
            {
                "client_id": CLIENT,
                "redirect_uri": f"{BACKEND}{CALLBACK}",
                "response_type": "code",
                "response_mode": "query",
            },
        )
        digest = hashlib.sha256(state.encode()).digest()
        self.assertEqual(nonce, base64.urlsafe_b64encode(digest).rstrip(b"=").decode())
        cookie = response.cookies["apple_bind"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(cookie["path"], "/api/v2/oauth/apple/")

    def test_there_is_no_connect(self):
        self.browser.force_authenticate(self.apple_user())
        response = self.browser.post(INITIATE, {"intent": "connect"}, format="json")
        self.assertEqual(response.status_code, 400)


class SignInTests(_Base):
    def test_opens_the_account_made_with_apple(self):
        user = self.apple_user()
        _, sent = self.start(next="/workspace/tasks")
        before = int(time.time())
        response = self.come_back(sent)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], f"{FRONTEND}/oauth/success#next=%2Fworkspace%2Ftasks"
        )
        cookie = response.cookies["refresh"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        token = RefreshToken(cookie.value)
        self.assertEqual(str(token["user_id"]), str(user.pk))
        self.assertGreaterEqual(token[recent_auth.AUTH_TIME_CLAIM], before)
        event = SecurityEvent.objects.get(action=SecurityAction.SIGNIN_SUCCEEDED)
        self.assertEqual(event.metadata["method"], "apple")
        # As Apple was asked: the web's client id, and the same return address.
        self.assertEqual(self.sent[-1]["client_id"], CLIENT)
        self.assertEqual(self.sent[-1]["redirect_uri"], f"{BACKEND}{CALLBACK}")
        row = ConnectedAccount.objects.get(user=user)
        self.assertEqual(row.scopes, ["name", "email", "client:" + APP])
        self.assertFalse(row.refresh_token_encrypted)
        self.assertEqual(self.apple.revoked, [])

    def test_makes_no_account(self):
        users = User.objects.count()
        _, sent = self.start(accepted_terms="true")
        response = self.come_back(sent)
        self.assert_refused(response, "no_account")
        self.assertEqual(User.objects.count(), users)
        self.assertFalse(ConnectedAccount.objects.filter(provider="apple").exists())
        event = SecurityEvent.objects.get(action=SecurityAction.SIGNIN_FAILED)
        self.assertEqual(event.metadata, {"method": "apple", "reason": "no_account"})

    def test_no_account_ends_the_permission_at_apple(self):
        """Else the sign-up in the phone app could come without a name and an address
        (MIP-4042)."""
        outside = len(connection.savepoint_ids)
        self.assert_refused(self.sign_in(), "no_account")
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", CLIENT)])
        self.assertEqual(self.open_transactions, [outside, outside])

    def test_apple_not_answering_the_end_changes_nothing_for_the_person(self):
        self.apple.revoke_down = True
        self.assert_refused(self.sign_in(), "no_account")
        self.assertEqual(self.apple.revoke_tries, 1)
        self.assertFalse(AppleRevocation.objects.exists())

    def test_another_persons_account_does_not_keep_the_permission(self):
        self.apple_user(sub="apple-sub-2")
        self.assert_refused(self.sign_in(), "no_account")
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", CLIENT)])

    def test_an_address_alone_joins_nothing(self):
        User.objects.create(email="taro@example.com", primary_auth_provider="google")
        response = self.sign_in(email="taro@example.com", email_verified="true")
        self.assert_refused(response, "email_in_use", primary="google")
        self.assertFalse(ConnectedAccount.objects.filter(provider="apple").exists())
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", CLIENT)])

    def test_a_suspended_account_stays_out(self):
        self.apple_user(is_active=False)
        self.assert_refused(self.sign_in(), "account_inactive")
        self.assertEqual(self.apple.revoked, [])


class RefusalTests(_Base):
    def setUp(self):
        super().setUp()
        self.apple_user()

    def test_another_browser_gets_nothing_and_no_code_is_spent(self):
        _, sent = self.start()
        response = self.come_back(sent, browser=APIClient())
        self.assert_refused(response, "invalid_state")
        self.assertEqual(self.apple.exchanged, [])

    def test_a_state_of_google_is_not_one_of_apple(self):
        google = self.browser.get("/api/v2/oauth/google/initiate/", {"intent": "login"})
        state = parse_qs(urlparse(google["Location"]).query)["state"][0]
        response = self.browser.get(CALLBACK, {"code": "c", "state": state})
        self.assert_refused(response, "invalid_state")
        self.assertEqual(self.apple.exchanged, [])

    def test_a_token_of_another_attempt_is_refused(self):
        _, earlier = self.start()
        _, sent = self.start()
        response = self.come_back(sent, token_nonce=earlier["nonce"])
        self.assert_refused(response, "provider_error")

    def test_a_token_without_a_nonce_is_refused(self):
        _, sent = self.start()
        token = self.apple.identity_token(sub=SUB, aud=CLIENT)
        response = self.browser.get(
            CALLBACK, {"code": self.apple.code_for(token), "state": sent["state"]}
        )
        self.assert_refused(response, "provider_error")

    def test_a_token_for_the_phone_app_is_not_one_for_the_web(self):
        self.assert_refused(self.sign_in(aud=APP), "provider_error")

    def test_a_token_for_the_web_is_not_one_for_the_phone_app(self):
        with self.assertRaises(apple_signin.TokenRefused):
            apple_signin.claims_of(self.apple.identity_token(aud=CLIENT))

    def test_a_code_apple_refuses(self):
        _, sent = self.start()
        response = self.browser.get(CALLBACK, {"code": "made-up", "state": sent["state"]})
        self.assert_refused(response, "provider_error")

    def test_apple_down(self):
        self.apple.down = True
        self.assert_refused(self.sign_in(), "provider_error")

    def test_cancelled_at_apple(self):
        _, sent = self.start()
        response = self.browser.get(
            CALLBACK, {"error": "user_cancelled_authorize", "state": sent["state"]}
        )
        self.assert_refused(response, "consent_denied")

    def test_a_form_post_is_not_taken(self):
        _, sent = self.start()
        response = self.browser.post(CALLBACK, {"code": "c", "state": sent["state"]})
        self.assertEqual(response.status_code, 405)


class RefusalOfAnotherWayTests(_Base):
    """An Apple account that tries Google is told to use Apple only where there is a button."""

    def refusal(self):
        from origin.views.common.oauth_views import _frontend_failure_url

        url = _frontend_failure_url(reason="email_in_use", primary="apple")
        return parse_qs(urlparse(url).query)

    def test_named_while_the_web_has_the_button(self):
        self.assertEqual(self.refusal()["primary"], ["apple"])

    def test_not_named_while_it_has_none(self):
        with patch.dict(os.environ, {"APPLE_WEB_SIGNIN_ENABLED": ""}):
            self.assertNotIn("primary", self.refusal())


class DesktopAppTests(_Base):
    """The desktop app signs in through the normal browser (MIP-3495)."""

    def start_app(self, **extra):
        attempt = Attempt()
        response = self.browser.get("/api/v2/oauth/app/apple/start/", attempt.start_params(**extra))
        self.assertEqual(response.status_code, 302)
        return response

    def test_signs_the_app_in_and_leaves_the_web_session_alone(self):
        user = self.apple_user()
        attempt = Attempt()
        response = self.browser.get("/api/v2/oauth/app/apple/start/", attempt.start_params())
        self.assertTrue(
            response["Location"].startswith("https://appleid.apple.com/auth/authorize?")
        )
        sent = {k: v[0] for k, v in parse_qs(urlparse(response["Location"]).query).items()}
        self.assertEqual(sent["client_id"], CLIENT)
        self.assertEqual(sent["response_mode"], "query")
        done = self.come_back(sent)
        self.assertEqual(done["Location"], f"{FRONTEND}/oauth/app")
        self.assertNotIn("refresh", done.cookies)
        grant = AppSignInGrant.objects.get()
        self.assertEqual((grant.provider, grant.user_id), ("apple", user.pk))
        self.assertEqual(self.apple.revoked, [])
        # Continue on that page, and the app swaps what it gets for a session.
        allowed = self.browser.post(
            "/api/v2/oauth/app/decision/",
            {"id": str(grant.id), "allow": True},
            format="json",
            HTTP_ORIGIN=FRONTEND,
        )
        self.assertEqual(allowed.status_code, 200, allowed.content)
        code = attempt.read_return(allowed.json()["url"])["code"]
        swapped = APIClient().post(
            "/api/v2/oauth/app/exchange/",
            attempt.exchange_body(code),
            format="json",
            HTTP_ORIGIN=FRONTEND,
        )
        self.assertEqual(swapped.status_code, 200, swapped.content)
        session = RefreshToken(swapped.cookies["refresh"].value)
        self.assertEqual(str(session["user_id"]), str(user.pk))

    def test_makes_no_account(self):
        response = self.start_app(accepted_terms="true")
        sent = {k: v[0] for k, v in parse_qs(urlparse(response["Location"]).query).items()}
        done = self.come_back(sent)
        self.assertEqual(done["Location"], f"{FRONTEND}/oauth/app?error=no_account")
        self.assertFalse(AppSignInGrant.objects.exists())
        self.assertFalse(User.objects.filter(primary_auth_provider="apple").exists())
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", CLIENT)])

    def test_off_on_the_web_is_off_for_the_app(self):
        with patch.dict(os.environ, {"APPLE_WEB_SIGNIN_ENABLED": ""}):
            attempt = Attempt()
            response = self.browser.get("/api/v2/oauth/app/apple/start/", attempt.start_params())
        self.assertEqual(response["Location"], f"{FRONTEND}/oauth/app?error=app_request_invalid")
