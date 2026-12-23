"""The whole browser sign-in of a Genos app over real HTTP (MIP-3495): a scripted app, a scripted
browser with its own cookies, a live test server, and a stand-in for Google on this machine."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import LiveServerTestCase, override_settings

from origin.models.common.user_models import ConnectedAccount
from origin.services.oauth import google
from origin.tests.app_signin_client import AppClient, Attempt, Browser, StandInGoogle
from origin.tests.transaction_support import CheapFlushTransactionTestCase

User = get_user_model()
FRONTEND = "https://genos.example.test"


class AppSignInEndToEndTests(CheapFlushTransactionTestCase, LiveServerTestCase):
    def setUp(self):
        cache.clear()
        self.google = StandInGoogle()
        self.addCleanup(self.google.close)
        overrides = override_settings(
            APP_BROWSER_SIGNIN_ENABLED=True,
            GOOGLE_OAUTH_CLIENT_ID="stand-in",
            GOOGLE_OAUTH_CLIENT_SECRET="stand-in",
            BACKEND_BASE_URL=self.live_server_url,
            FRONTEND_BASE_URL=FRONTEND,
            CORS_ALLOWED_ORIGINS=[FRONTEND],
            AUTH_COOKIE_SECURE=False,
        )
        overrides.enable()
        self.addCleanup(overrides.disable)
        for name, path in (
            ("AUTHORIZE_URL", "/auth"),
            ("TOKEN_URL", "/token"),
            ("USERINFO_URL", "/userinfo"),
        ):
            patcher = patch.object(google, name, self.google.url + path)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = AppClient(self.live_server_url, FRONTEND)
        self.browser = Browser(self.live_server_url, FRONTEND)

    def _press_continue(self, attempt) -> dict:
        shown = self.browser.pending().json()
        answer = self.browser.decide(shown["id"], allow=True).json()
        return attempt.read_return(answer["url"])

    def _sign_in(self) -> str:
        attempt = Attempt()
        page = self.browser.open(self.app.start_url(attempt, accepted_terms="true"))
        self.assertEqual(page, f"{FRONTEND}/oauth/app")
        response = self.app.exchange(attempt, self._press_continue(attempt)["code"])
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["access"]

    def test_desktop_sign_in_then_the_web_session_works_in_the_app(self):
        access = self._sign_in()
        me = self.app.http.get(
            f"{self.live_server_url}/api/v2/user/me/",
            headers={"Authorization": f"Bearer {access}"},
            timeout=10,
        )
        self.assertEqual(me.json()["email"], "person@example.com")
        # The cookie is in the app, and the ordinary refresh accepts it.
        renewed = self.app.http.post(
            f"{self.live_server_url}/api/v2/user/signin/refresh/",
            headers={"Origin": FRONTEND},
            timeout=10,
        )
        self.assertEqual(renewed.status_code, 200)
        # The browser itself was signed in to nothing.
        self.assertNotIn("refresh", self.browser.http.cookies.get_dict())

    def test_connect_google_from_the_app(self):
        access = self._sign_in()
        self.google.person = {
            "sub": "g-work",
            "email": "work@example.com",
            "email_verified": True,
            "name": "Work",
        }
        before = self.google.exchanges
        attempt = Attempt()
        start = self.app.connect_url(attempt, access)
        self.assertEqual(start.status_code, 200, start.text)
        self.assertEqual(self.browser.open(start.json()["url"]), f"{FRONTEND}/oauth/app")
        code = self._press_continue(attempt)["code"]
        # Nothing was asked of the provider until the app came back.
        self.assertEqual(self.google.exchanges, before)
        done = self.app.finish_connect(attempt, code, access)
        self.assertEqual(done.json(), {"connected": True, "provider": "google"})
        account = ConnectedAccount.objects.get(provider_user_id="g-work")
        self.assertEqual(account.user.email, "person@example.com")
        self.assertFalse(account.is_login_identity)

    def test_a_link_sent_to_someone_else_gives_the_sender_nothing(self):
        """The sender starts in their own app; the other person signs in and even presses
        Continue. The code is in the other person's browser, their app does not take it, and the
        sender, who has the secret, never sees a code."""
        sender = Attempt()
        other_browser = Browser(self.live_server_url, FRONTEND)
        other_browser.open(self.app.start_url(sender, accepted_terms="true"))
        shown = other_browser.pending().json()
        url = other_browser.decide(shown["id"], allow=True).json()["url"]
        others_app_attempt = Attempt()
        with self.assertRaises(ValueError):
            others_app_attempt.read_return(url)
        # What the sender can reach: their own browser and app, where nothing arrived.
        self.assertEqual(self.browser.pending().status_code, 404)
        self.assertEqual(self.app.exchange(sender, "").status_code, 400)
