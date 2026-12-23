"""Browser sign-in for the Genos apps (MIP-3495): one test for each thing that must not work, and
the reason. The happy paths over real HTTP are in `test_app_signin_end_to_end.py`."""

import json
import logging
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, OperationalError, connection
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from origin.models.common.app_signin_models import AppSignInGrant, AppSignInUsedTicket
from origin.models.common.mfa_models import UserMFA
from origin.models.common.security_event_models import SecurityEvent
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import ConnectedAccount
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.services import app_signin, crypto, housekeeping_prune, signup_consent
from origin.services.oauth.base import OAuthProvider, ProviderProfile, TokenResponse
from origin.services.session_tokens import SessionRefreshToken, end_other_sessions
from origin.tests.app_signin_client import DESKTOP, PHONE, Attempt
from origin.tests.test_github_app_install_flow import APP as GITHUB_APP
from origin.tests.test_github_app_install_flow import GitHubStub, _installation
from origin.views.common import app_signin_views, oauth_views

User = get_user_model()
FRONTEND = "https://app.example.test"
BASE = "/api/v2/oauth/app"

SETTINGS = dict(
    APP_BROWSER_SIGNIN_ENABLED=True,
    GOOGLE_OAUTH_CLIENT_ID="goog-id",
    GOOGLE_OAUTH_CLIENT_SECRET="goog-secret",
    GITHUB_OAUTH_CLIENT_ID="gh-id",
    GITHUB_OAUTH_CLIENT_SECRET="gh-secret",
    GITHUB_APP_ENABLED=False,
    BACKEND_BASE_URL="https://api.example.test",
    FRONTEND_BASE_URL=FRONTEND,
    CORS_ALLOWED_ORIGINS=[FRONTEND],
)


class _FakeProvider(OAuthProvider):
    name = "fake"

    def __init__(self):
        self.exchanged = []
        self.person = ("p-1", "person@example.com", True)
        self.display_name = "Person"

    def authorize_url(self, *, state, intent, redirect_uri):
        return f"https://provider.test/auth?intent={intent}&state={state}"

    def exchange_code(self, *, code, redirect_uri):
        self.exchanged.append(code)
        return TokenResponse(
            access_token="at", refresh_token="rt", expires_in_seconds=3600, granted_scopes=["s"]
        )

    def refresh(self, *, refresh_token):
        raise NotImplementedError

    def fetch_profile(self, *, access_token):
        sub, email, verified = self.person
        return ProviderProfile(
            provider_user_id=sub,
            email=email,
            display_name=self.display_name,
            email_verified=verified,
        )


@contextmanager
def _all_logs():
    """Every line logged, also by loggers that do not hand on to the root (`assertLogs` misses
    those)."""
    lines = []

    class Collect(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    handler = Collect(level=logging.DEBUG)
    names = [n for n, v in logging.root.manager.loggerDict.items() if isinstance(v, logging.Logger)]
    loggers = [logging.root] + [
        logging.getLogger(n) for n in names if not logging.getLogger(n).propagate
    ]
    for logger in loggers:
        logger.addHandler(handler)
    try:
        yield lines
    finally:
        for logger in loggers:
            logger.removeHandler(handler)


def _query(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


@override_settings(**SETTINGS)
class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.provider = _FakeProvider()
        if type(self).fake_provider:
            patcher = patch.object(oauth_views, "get_provider", return_value=self.provider)
            patcher.start()
            self.addCleanup(patcher.stop)
            patcher = patch.object(app_signin_views, "get_provider", return_value=self.provider)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user = User.objects.create_user(
            username="Person", email="person@example.com", password="pw-123456-long"
        )
        ConnectedAccount.objects.create(
            user=self.user, provider="google", provider_user_id="p-1", is_login_identity=True
        )
        self.browser = APIClient()
        self.app = APIClient()

    fake_provider = True

    # -- the steps --

    def start(self, attempt, browser=None, provider="google", **extra):
        return (browser or self.browser).get(
            f"{BASE}/{provider}/start/", attempt.start_params(**extra)
        )

    def callback(self, state, browser=None, provider="google", **query):
        return (browser or self.browser).get(
            f"/api/v2/oauth/{provider}/callback/", {"code": "c", "state": state, **query}
        )

    def pending(self, browser=None, **headers):
        return (browser or self.browser).get(
            f"{BASE}/pending/", **{"HTTP_ORIGIN": FRONTEND, **headers}
        )

    def decide(self, allow=True, browser=None, id=None, **headers):
        browser = browser or self.browser
        if id is None:
            id = self.pending(browser).data["id"]
        return browser.post(
            f"{BASE}/decision/",
            {"id": id, "allow": allow},
            format="json",
            **{"HTTP_ORIGIN": FRONTEND, **headers},
        )

    def reach_page(self, attempt, browser=None, **extra):
        started = self.start(attempt, browser, **extra)
        self.assertEqual(started.status_code, 302)
        state = _query(started["Location"])["state"]
        back = self.callback(state, browser)
        self.assertEqual(back["Location"], f"{FRONTEND}/oauth/app")
        return back

    def get_code(self, attempt=None, browser=None):
        attempt = attempt or Attempt()
        self.reach_page(attempt, browser)
        url = self.decide(browser=browser).data["url"]
        return attempt, attempt.read_return(url)["code"]

    def exchange(self, attempt, code, client=None, origin=FRONTEND, **changes):
        headers = {"HTTP_ORIGIN": origin} if origin else {}
        return (client or self.app).post(
            f"{BASE}/exchange/",
            {**attempt.exchange_body(code), **changes},
            format="json",
            **headers,
        )

    def assertNoSession(self, response):
        self.assertNotIn("refresh", response.cookies)
        self.assertNotIn("access", response.data or {})

    def assertRefused(self, response, error="invalid_grant", status=400):
        self.assertEqual((response.status_code, response.data), (status, {"error": error}))
        self.assertNoSession(response)

    def last_failure(self):
        return SecurityEvent.objects.filter(action="signin.failed").first()


class SwitchTests(_Base):
    @override_settings(APP_BROWSER_SIGNIN_ENABLED=False)
    def test_off_every_route_is_404(self):
        self.app.force_authenticate(self.user)
        for method, path in (
            ("get", "/google/start/"),
            ("get", "/pending/"),
            ("post", "/decision/"),
            ("post", "/exchange/"),
            ("post", "/google/connect/"),
            ("post", "/connect/finish/"),
        ):
            with self.subTest(path=path):
                self.assertEqual(getattr(self.app, method)(BASE + path).status_code, 404)
                self.assertEqual(getattr(APIClient(), method)(BASE + path).status_code, 404)

    def test_off_a_state_made_while_it_was_on_is_an_invalid_web_state(self):
        state = _query(self.start(Attempt())["Location"])["state"]
        with override_settings(APP_BROWSER_SIGNIN_ENABLED=False):
            response = self.callback(state)
        self.assertEqual(response["Location"], f"{FRONTEND}/oauth/success?error=invalid_state")
        self.assertEqual(self.provider.exchanged, [])

    def test_the_default_is_off(self):
        import apis.settings

        with open(apis.settings.__file__) as f:
            self.assertIn('_env_on("APP_BROWSER_SIGNIN_ENABLED")', f.read())


class StartTests(_Base):
    def assertNotStarted(self, response):
        self.assertEqual(response["Location"], f"{FRONTEND}/oauth/app?error=app_request_invalid")
        self.assertNotIn(app_signin.BIND_COOKIE, response.cookies)

    def test_only_a_listed_address_is_accepted_and_no_other_is_ever_redirected_to(self):
        for address in (
            "https://evil.example/",
            "dev.genosai.desktop:/oauth/more",
            "dev.genosai.desktop:/oauth?x=1",
            "dev.genosai.desktop://oauth",
            "DEV.genosai.desktop:/oauth",
            "http://127.0.0.1:9999/oauth",
            PHONE["redirect_uri"],  # another app's address
            "",
        ):
            with self.subTest(address=address):
                self.assertNotStarted(self.start(Attempt(), redirect_uri=address))

    def test_an_unknown_app_is_refused(self):
        self.assertNotStarted(self.start(Attempt(), client_id="evil"))

    def test_pkce_is_required_and_plain_is_not_accepted(self):
        attempt = Attempt()
        for change in (
            {"code_challenge": ""},
            {"code_challenge": "short"},
            {"code_challenge": attempt.challenge + "="},
            {"code_challenge_method": "plain"},
            {"code_challenge_method": ""},
        ):
            with self.subTest(change=change):
                self.assertNotStarted(self.start(attempt, **change))

    def test_a_state_of_the_app_is_required(self):
        for state in ("", "short", "with space and more text", "x" * 257, "a&b=c-aaaaaaaaaaaaaaa"):
            with self.subTest(state=state):
                self.assertNotStarted(self.start(Attempt(), state=state))

    def test_an_app_with_no_session_yet_is_refused_before_the_provider(self):
        self.assertNotStarted(self.start(Attempt(PHONE)))

    def test_github_app_is_not_a_sign_in(self):
        with override_settings(**{**SETTINGS, **GITHUB_APP, "FRONTEND_BASE_URL": FRONTEND}):
            self.assertNotStarted(self.start(Attempt(), provider="github_app"))

    def test_the_cookie_is_httponly_and_only_its_hash_leaves_the_browser(self):
        response = self.start(Attempt())
        cookie = response.cookies[app_signin.BIND_COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertEqual((cookie["samesite"], cookie["path"]), ("Lax", "/api/v2/oauth/"))
        self.assertNotIn(cookie.value, response["Location"])

    def test_the_secret_of_the_app_is_never_sent_at_the_start(self):
        attempt = Attempt()
        self.assertNotIn(attempt.verifier, self.start(attempt)["Location"])

    def test_nothing_is_stored_before_the_provider_confirmed_someone(self):
        self.start(Attempt())
        self.assertEqual(AppSignInGrant.objects.count(), 0)


class CallbackTests(_Base):
    def assertStopped(self, response, reason):
        self.assertEqual(_query(response["Location"])["error"], reason)
        self.assertTrue(response["Location"].startswith(f"{FRONTEND}/oauth/app?"))
        self.assertEqual(AppSignInGrant.objects.count(), 0)
        self.assertNotIn("refresh", response.cookies)

    def test_a_callback_link_opened_in_another_browser_does_nothing(self):
        """Someone approves their own sign-in, stops at the redirect and sends the link on."""
        state = _query(self.start(Attempt())["Location"])["state"]
        self.assertStopped(self.callback(state, browser=APIClient()), "invalid_state")
        self.assertEqual(self.provider.exchanged, [])

    def test_a_state_for_one_provider_is_not_valid_on_another(self):
        state = _query(self.start(Attempt())["Location"])["state"]
        self.assertStopped(self.callback(state, provider="github"), "invalid_state")
        self.assertEqual(self.provider.exchanged, [])

    def test_an_old_state_is_refused(self):
        state = _query(self.start(Attempt())["Location"])["state"]
        with patch.object(app_signin, "STATE_SECONDS", -1):
            self.assertStopped(self.callback(state), "invalid_state")

    def test_a_web_state_does_not_open_the_app_flow_and_an_app_state_not_the_web_flow(self):
        web = self.browser.get("/api/v2/oauth/google/initiate/", {"intent": "login"})
        back = self.callback(_query(web["Location"])["state"])
        # The web answer: signed in on the web, no app involved.
        self.assertTrue(back["Location"].startswith(f"{FRONTEND}/oauth/success#"))
        self.assertIn("refresh", back.cookies)
        self.assertEqual(AppSignInGrant.objects.count(), 0)

        app_state = _query(self.start(Attempt())["Location"])["state"]
        with self.assertRaises(Exception):
            oauth_views._verify_state(app_state)

    def test_an_old_tab_does_not_end_a_newer_sign_in(self):
        """Google pressed, back, GitHub pressed; then the Google tab is finished."""
        old = _query(self.start(Attempt())["Location"])["state"]
        attempt = Attempt()
        new = _query(self.start(attempt, provider="github")["Location"])["state"]
        self.assertStopped(self.callback(old), "invalid_state")
        ConnectedAccount.objects.update(provider="github")
        back = self.callback(new, provider="github")
        self.assertEqual(back["Location"], f"{FRONTEND}/oauth/app")
        self.assertEqual(self.pending().status_code, 200)

    def test_a_reloaded_callback_keeps_the_question(self):
        state = _query(self.start(Attempt())["Location"])["state"]
        self.callback(state)
        asked = self.pending().data["id"]
        self.assertEqual(self.callback(state)["Location"], f"{FRONTEND}/oauth/app")
        self.assertEqual(self.provider.exchanged, ["c"])
        self.assertEqual(self.pending().data["id"], asked)

    def test_a_reload_while_the_first_callback_still_runs(self):
        """The second request finds the provider's code spent; by then the first has finished."""
        state = _query(self.start(Attempt())["Location"])["state"]
        first = []

        def spent(**kwargs):
            if not first:
                first.append(True)
                self.callback(state)
                raise RuntimeError("code already used")
            return TokenResponse("at", "rt", 3600, ["s"])

        with patch.object(self.provider, "exchange_code", side_effect=spent):
            back = self.callback(state)
        self.assertEqual(back["Location"], f"{FRONTEND}/oauth/app")
        self.assertEqual(self.pending().status_code, 200)

    def test_the_provider_failed(self):
        state = _query(self.start(Attempt())["Location"])["state"]
        with patch.object(self.provider, "exchange_code", side_effect=RuntimeError("down")):
            self.assertStopped(self.callback(state), "provider_error")

    def test_the_person_said_no_at_the_provider(self):
        state = _query(self.start(Attempt())["Location"])["state"]
        self.assertStopped(self.callback(state, error="access_denied"), "consent_denied")

    def test_the_account_rules_are_the_ones_of_the_web(self):
        two_step = UserMFA(user=self.user, secret_encrypted="x", confirmed_at=timezone.now())

        def inactive():
            User.objects.filter(pk=self.user.pk).update(is_active=False)

        for name, prepare, person, reason in (
            ("suspended", inactive, ("p-1", "person@example.com", True), "account_inactive"),
            ("two-step", two_step.save, ("p-1", "person@example.com", True), "mfa_password_only"),
            ("address in use", None, ("p-2", "person@example.com", True), "email_in_use"),
            ("unverified", None, ("p-3", "new@example.com", False), "email_not_verified"),
            ("no terms", None, ("p-4", "new@example.com", True), "terms_required"),
        ):
            with self.subTest(name):
                User.objects.filter(pk=self.user.pk).update(is_active=True)
                UserMFA.objects.all().delete()
                if prepare:
                    prepare()
                self.provider.person = person
                state = _query(self.start(Attempt())["Location"])["state"]
                self.assertStopped(self.callback(state), reason)
        self.assertEqual(User.objects.with_email("new@example.com").count(), 0)

    def test_a_new_person_who_agreed_to_the_terms_in_the_app_gets_an_account(self):
        self.provider.person = ("p-9", "new@example.com", True)
        self.reach_page(Attempt(), accepted_terms="true")
        self.assertEqual(self.decide().status_code, 200)
        new = User.objects.with_email("new@example.com").get()
        self.assertEqual(new.terms_version, signup_consent.TERMS_VERSION)

    def test_the_browser_session_of_someone_else_is_neither_used_nor_changed(self):
        other = User.objects.create_user(
            username="Other", email="other@example.com", password="pw-123456-long"
        )
        theirs = str(SessionRefreshToken.for_user(other))
        self.browser.cookies["refresh"] = theirs
        attempt = Attempt()
        back = self.reach_page(attempt)
        self.assertNotIn("refresh", back.cookies)
        # The page names the account that goes to the app, not the one signed in here.
        self.assertEqual(self.pending().data["account"]["email"], "person@example.com")
        decision = self.decide()
        self.assertNotIn("refresh", decision.cookies)
        self.assertEqual(self.browser.cookies["refresh"].value, theirs)
        RefreshToken(theirs).check_blacklist()  # still good
        code = attempt.read_return(decision.data["url"])["code"]
        access = AccessToken(self.exchange(attempt, code).data["access"])
        self.assertEqual(access["user_id"], str(self.user.id))


class PageTests(_Base):
    def test_no_code_exists_until_continue_is_pressed(self):
        self.reach_page(Attempt())
        self.assertIsNone(AppSignInGrant.objects.get().code_hash)

    def test_what_the_page_is_told(self):
        attempt = Attempt()
        self.reach_page(attempt)
        response = self.pending()
        self.assertEqual(
            response.data,
            {
                "id": str(AppSignInGrant.objects.get().id),
                "kind": "login",
                "app": "desktop",
                "provider": "google",
                "account": {"name": "Person", "email": "person@example.com"},
            },
        )
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_another_browser_sees_and_decides_nothing(self):
        self.reach_page(Attempt())
        request_id = self.pending().data["id"]
        stranger = APIClient()
        self.assertEqual(self.pending(stranger).status_code, 404)
        self.assertEqual(self.decide(browser=stranger, id=request_id).status_code, 404)
        self.assertIsNone(AppSignInGrant.objects.get().code_hash)

    def test_another_website_sees_and_decides_nothing(self):
        self.reach_page(Attempt())
        request_id = self.pending().data["id"]
        for headers in (
            {"HTTP_ORIGIN": "https://evil.example"},
            {"HTTP_ORIGIN": "null"},
            {"HTTP_SEC_FETCH_SITE": "cross-site"},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.pending(**headers).status_code, 403)
                self.assertEqual(self.decide(id=request_id, **headers).status_code, 403)
        self.assertIsNone(AppSignInGrant.objects.get().code_hash)

    def test_a_form_post_is_not_a_decision(self):
        self.reach_page(Attempt())
        response = self.browser.post(
            f"{BASE}/decision/",
            {"id": self.pending().data["id"], "allow": "true"},
            HTTP_ORIGIN=FRONTEND,
        )
        self.assertEqual(response.status_code, 415)

    def test_an_answer_to_one_request_is_not_taken_for_a_newer_one(self):
        """The page shows the first request; a second one replaces it in this browser."""
        self.reach_page(Attempt())
        first = self.pending().data["id"]
        self.reach_page(Attempt())
        self.assertEqual(self.decide(id=first).status_code, 404)
        self.assertFalse(AppSignInGrant.objects.filter(code_hash__isnull=False).exists())

    def test_continue_works_once(self):
        self.reach_page(Attempt())
        request_id = self.pending().data["id"]
        cookie = self.browser.cookies[app_signin.BIND_COOKIE].value
        self.assertEqual(self.decide(id=request_id).status_code, 200)
        self.browser.cookies[app_signin.BIND_COOKIE] = cookie
        self.assertEqual(self.decide(id=request_id).status_code, 404)

    def test_only_a_real_yes_is_a_yes(self):
        self.reach_page(Attempt())
        for value in (None, "true", 1, "yes"):
            with self.subTest(value=value):
                self.assertEqual(self.decide(allow=value).status_code, 400)

    def test_cancel_tells_the_app_and_leaves_no_code(self):
        attempt = Attempt()
        self.reach_page(attempt)
        url = self.decide(allow=False).data["url"]
        self.assertEqual(attempt.read_return(url), {"error": "access_denied"})
        self.assertEqual(AppSignInGrant.objects.count(), 0)
        event = self.last_failure()
        self.assertEqual(event.target_id, str(self.user.id))
        self.assertEqual(
            event.metadata,
            {"method": "google", "app": "desktop", "reason": "declined_in_browser"},
        )

    def test_a_page_left_open_too_long_is_over(self):
        self.reach_page(Attempt())
        AppSignInGrant.objects.update(expires_at=timezone.now())
        self.assertEqual(self.pending().status_code, 404)


class NewAccountTests(_Base):
    """A person with no account yet: nothing lasting exists until Continue."""

    EMAIL = "new@example.com"

    def setUp(self):
        super().setUp()
        self.provider.person = ("p-9", self.EMAIL, True)
        self.attempt = Attempt()

    def arrive(self):
        self.reach_page(self.attempt, accepted_terms="true")

    def assertNoAccount(self):
        self.assertFalse(User.objects.with_email(self.EMAIL).exists())
        self.assertFalse(ConnectedAccount.objects.filter(provider_user_id="p-9").exists())
        self.assertEqual(User.objects.count(), self.users)
        self.assertEqual(PersonalNoteMaster.objects.count(), self.notes)

    def arrive_counted(self):
        self.users, self.notes = User.objects.count(), PersonalNoteMaster.objects.count()
        self.arrive()

    def test_nothing_exists_while_the_page_asks(self):
        self.arrive_counted()
        self.assertNoAccount()
        shown = self.pending().data
        self.assertEqual(shown["account"], {"name": "Person", "email": self.EMAIL})

    def test_a_long_provider_name_is_cut_on_the_page_and_in_the_account(self):
        self.provider.display_name = "n" * 60
        self.arrive()
        self.assertEqual(self.pending().data["account"]["name"], "n" * 50)
        self.assertEqual(self.decide().status_code, 200)
        self.assertEqual(User.objects.with_email(self.EMAIL).get().username, "n" * 50)

    def test_cancel_leaves_nothing(self):
        self.arrive_counted()
        url = self.decide(allow=False).data["url"]
        self.assertEqual(self.attempt.read_return(url), {"error": "access_denied"})
        self.assertNoAccount()
        self.assertEqual(AppSignInGrant.objects.count(), 0)
        self.assertFalse(SecurityEvent.objects.filter(actor_label=self.EMAIL).exists())

    def test_a_page_left_open_creates_nothing(self):
        self.arrive_counted()
        request_id = self.pending().data["id"]
        AppSignInGrant.objects.update(expires_at=timezone.now())
        self.assertEqual(self.decide(id=request_id).status_code, 404)
        self.assertNoAccount()

    def test_continue_makes_the_account_once_and_the_app_can_sign_in(self):
        self.arrive_counted()
        request_id = self.pending().data["id"]
        first = self.decide(id=request_id)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.decide(id=request_id).status_code, 404)
        user = User.objects.with_email(self.EMAIL).get()
        self.assertEqual(User.objects.count(), self.users + 1)
        self.assertEqual(PersonalNoteMaster.objects.count(), self.notes + 1)
        account = ConnectedAccount.objects.get(user=user)
        self.assertTrue(account.is_login_identity)
        self.assertEqual(crypto.decrypt(account.access_token_encrypted), "at")
        self.assertEqual(crypto.decrypt(account.refresh_token_encrypted), "rt")
        self.assertLessEqual(
            account.access_token_expires_at, timezone.now() + timedelta(seconds=3600)
        )
        self.assertEqual(AppSignInGrant.objects.get().new_account, "")
        code = self.attempt.read_return(first.data["url"])["code"]
        access = AccessToken(self.exchange(self.attempt, code).data["access"])
        self.assertEqual(access["user_id"], str(user.id))

    def test_a_collision_at_continue_keeps_the_request_for_another_try(self):
        self.arrive_counted()
        request_id = self.pending().data["id"]
        with patch.object(
            oauth_views.OAuthCallbackView, "_create_account", side_effect=IntegrityError
        ):
            self.assertEqual(self.decide(id=request_id).status_code, 409)
        self.assertNoAccount()
        self.assertEqual(self.decide(id=request_id).status_code, 200)

    def test_what_waits_is_encrypted_at_rest(self):
        self.arrive()
        with connection.cursor() as cursor:
            cursor.execute("SELECT new_account FROM app_signin_grant")
            stored = cursor.fetchone()[0]
        self.assertTrue(stored.startswith("gAAAA"))
        self.assertNotIn(self.EMAIL, stored)

    def test_an_address_taken_meanwhile_stops_at_continue(self):
        self.arrive()
        request_id = self.pending().data["id"]
        User.objects.create_user(username="Fast", email=self.EMAIL, password="pw-123456-long")
        self.assertEqual(self.decide(id=request_id).status_code, 404)
        self.assertEqual(User.objects.with_email(self.EMAIL).count(), 1)
        self.assertFalse(ConnectedAccount.objects.filter(provider_user_id="p-9").exists())
        self.assertEqual(AppSignInGrant.objects.count(), 0)
        self.assertEqual(self.last_failure().metadata["reason"], "email_in_use")

    def test_an_account_made_and_suspended_meanwhile_stops_at_continue(self):
        self.arrive()
        request_id = self.pending().data["id"]
        other = User.objects.create_user(
            username="Fast", email=self.EMAIL, password="pw-123456-long", is_active=False
        )
        ConnectedAccount.objects.create(
            user=other, provider="google", provider_user_id="p-9", is_login_identity=True
        )
        self.assertEqual(self.decide(id=request_id).status_code, 404)
        self.assertEqual(AppSignInGrant.objects.count(), 0)
        self.assertEqual(self.last_failure().metadata["reason"], "account_inactive")

    def test_an_identity_that_now_opens_another_account_is_not_that_answer(self):
        """The page named a new address; a code for some other account is not what was agreed."""
        self.arrive()
        request_id = self.pending().data["id"]
        ConnectedAccount.objects.create(user=self.user, provider="google", provider_user_id="p-9")
        ConnectedAccount.objects.filter(provider_user_id="p-1").delete()
        ConnectedAccount.objects.filter(provider_user_id="p-9").update(is_login_identity=True)
        self.assertEqual(self.decide(id=request_id).status_code, 404)
        self.assertEqual(AppSignInGrant.objects.count(), 0)


class GarbageInputTests(_Base):
    """A JSON string may hold half a surrogate pair, which cannot be encoded. No route answers
    it with a 500."""

    BAD = "\ud800"

    def post(self, client, path, body, **headers):
        return client.post(
            f"{BASE}{path}", json.dumps(body), content_type="application/json", **headers
        )

    def test_exchange(self):
        attempt = Attempt()
        for field in ("code", "code_verifier", "client_id", "redirect_uri"):
            for value in (self.BAD, self.BAD * 43, "\x00" * 43):
                with self.subTest(field=field, value=value[:2]):
                    body = {**attempt.exchange_body("x" * 43), field: value}
                    response = self.post(self.app, "/exchange/", body, HTTP_ORIGIN=FRONTEND)
                    self.assertEqual(response.status_code, 400)
                    self.assertNoSession(response)

    def test_connect_and_finish(self):
        self.app.force_authenticate(self.user)
        attempt = Attempt()
        for field in ("code", "code_verifier", "client_id", "redirect_uri"):
            with self.subTest(finish=field):
                body = {**attempt.exchange_body("x" * 43), field: self.BAD}
                self.assertEqual(self.post(self.app, "/connect/finish/", body).status_code, 400)
        for field in ("state", "code_challenge", "client_id", "redirect_uri"):
            with self.subTest(connect=field):
                body = {**attempt.start_params(), field: self.BAD * 43}
                self.assertEqual(self.post(self.app, "/google/connect/", body).status_code, 400)

    def test_decision(self):
        self.reach_page(Attempt())
        for body in ({"id": self.BAD, "allow": True}, {"id": "x", "allow": self.BAD}):
            with self.subTest(body=list(body)):
                response = self.post(self.browser, "/decision/", body, HTTP_ORIGIN=FRONTEND)
                self.assertIn(response.status_code, (400, 404))

    def test_the_cookie_the_ticket_and_the_state(self):
        for value in ("\u00e9" * 43, "x" * 5000, "a:b:c"):
            with self.subTest(value=value[:3]):
                self.browser.cookies[app_signin.BIND_COOKIE] = value
                self.assertEqual(self.pending().status_code, 404)
                response = self.browser.get(f"{BASE}/google/start/", {"ticket": value})
                self.assertIn("error=app_request_invalid", response["Location"])
                self.assertEqual(self.callback(value).status_code, 302)

    def test_a_nul_in_the_installation_id_of_a_connect(self):
        self.app.force_authenticate(self.user)
        started = self.app.post(f"{BASE}/google/connect/", Attempt().start_params(), format="json")
        parts = urlparse(started.data["url"])
        opened = self.browser.get(parts.path, _query(started.data["url"]))
        back = self.callback(_query(opened["Location"])["state"], installation_id="1\x00")
        self.assertEqual(back["Location"], f"{FRONTEND}/oauth/app")


class ExchangeTests(_Base):
    def test_the_app_gets_the_normal_web_session(self):
        attempt, code = self.get_code()
        response = self.exchange(attempt, code)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data), {"access"})
        self.assertEqual(response["Cache-Control"], "no-store")
        cookie = response.cookies["refresh"]
        web = self.browser.get("/api/v2/oauth/google/initiate/", {"intent": "login"})
        web_cookie = self.callback(_query(web["Location"])["state"]).cookies["refresh"]
        for attribute in ("httponly", "secure", "samesite", "path", "max-age", "domain"):
            self.assertEqual(cookie[attribute], web_cookie[attribute], attribute)
        self.assertEqual(
            set(RefreshToken(cookie.value).payload), set(RefreshToken(web_cookie.value).payload)
        )
        event = SecurityEvent.objects.filter(
            action="signin.succeeded", metadata__app="desktop"
        ).get()
        self.assertEqual((event.actor_id, event.metadata["method"]), (self.user.id, "google"))

    def test_the_sign_in_time_is_when_the_provider_confirmed_not_when_the_app_came_back(self):
        attempt, code = self.get_code()
        earlier = timezone.now() - timedelta(seconds=200)
        AppSignInGrant.objects.update(ts_authenticated_at=earlier)
        access = AccessToken(self.exchange(attempt, code).data["access"])
        self.assertEqual(access["auth_time"], int(earlier.timestamp()))

    def test_a_code_works_once(self):
        attempt, code = self.get_code()
        self.assertEqual(self.exchange(attempt, code).status_code, 200)
        self.assertRefused(self.exchange(attempt, code))

    def test_a_copied_code_is_worth_nothing_and_the_first_try_uses_it_up(self):
        """Another app took the address and got the code: it does not have the secret."""
        attempt, code = self.get_code()
        thief = Attempt()
        self.assertRefused(self.exchange(thief, code, client=APIClient()))
        self.assertEqual(self.last_failure().metadata["reason"], "code_wrong_verifier")
        self.assertRefused(self.exchange(attempt, code))

    def test_the_challenge_itself_is_not_the_secret(self):
        attempt, code = self.get_code()
        self.assertRefused(self.exchange(attempt, code, code_verifier=attempt.challenge))

    def test_verifiers_that_are_not_text_of_the_right_shape(self):
        for verifier in (None, "", 5, ["x"], "é" * 50, "a" * 42, "a" * 129):
            with self.subTest(verifier=verifier):
                attempt, code = self.get_code()
                self.assertRefused(self.exchange(attempt, code, code_verifier=verifier))

    def test_an_old_code_is_refused(self):
        attempt, code = self.get_code()
        left = AppSignInGrant.objects.get().expires_at - timezone.now()
        self.assertLessEqual(left, timedelta(seconds=app_signin.CODE_SECONDS))
        AppSignInGrant.objects.update(expires_at=timezone.now())
        self.assertRefused(self.exchange(attempt, code))
        self.assertEqual(self.last_failure().metadata["reason"], "code_expired")

    def test_a_code_belongs_to_the_app_and_the_address_that_started(self):
        attempt, code = self.get_code()
        self.assertRefused(self.exchange(attempt, code, redirect_uri=PHONE["redirect_uri"]))
        attempt, code = self.get_code()
        with patch.dict(
            app_signin_views.SESSION_MAKERS,
            {app_signin.SESSION_APP: app_signin_views.WebCookieSession()},
        ):
            self.assertRefused(self.exchange(attempt, code, **PHONE))
        self.assertEqual(self.last_failure().metadata["reason"], "code_wrong_app")

    def test_garbage_is_refused(self):
        for code in (None, "", 5, {"a": 1}, "x", "x" * 5000):
            with self.subTest(code=code):
                self.assertRefused(self.exchange(Attempt(), code))
        self.assertRefused(
            self.exchange(Attempt(), "x", client_id=["desktop"]), error="invalid_client"
        )
        response = self.app.post(
            f"{BASE}/exchange/", json.dumps([1]), content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    def test_another_website_cannot_sign_a_browser_in(self):
        """An attacker has a good code and secret of their OWN account and posts them from their
        page in the victim's browser: the answer would set the attacker's session there."""
        for origin in ("https://evil.example", "null", None):
            with self.subTest(origin=origin):
                attempt, code = self.get_code()
                self.assertRefused(
                    self.exchange(attempt, code, origin=origin), "origin_not_allowed", 403
                )
                # The code was not looked at, so this cannot be used to burn codes either.
                self.assertEqual(AppSignInGrant.objects.filter(code_hash__isnull=False).count(), 1)
                AppSignInGrant.objects.all().delete()
        attempt, code = self.get_code()
        form = self.app.post(f"{BASE}/exchange/", attempt.exchange_body(code), HTTP_ORIGIN=FRONTEND)
        self.assertEqual(form.status_code, 415)
        self.assertNotIn("refresh", form.cookies)

    def test_what_changed_between_the_browser_and_the_app_counts(self):
        def suspended():
            User.objects.filter(pk=self.user.pk).update(is_active=False)

        def deleted():
            User.objects.filter(pk=self.user.pk).update(is_active=True, is_deleted=True)

        def two_step():
            UserMFA.objects.create(
                user=self.user, secret_encrypted="x", confirmed_at=timezone.now()
            )

        def new_password():
            self.user.set_password("another-long-password")
            self.user.save()

        def signed_out_everywhere():
            end_other_sessions(self.user)

        for change, error, status in (
            (suspended, "account_inactive", 403),
            (deleted, "account_inactive", 403),
            (two_step, "mfa_password_only", 403),
            (new_password, "invalid_grant", 400),
            (signed_out_everywhere, "invalid_grant", 400),
        ):
            with self.subTest(change.__name__):
                User.objects.filter(pk=self.user.pk).update(is_active=True, is_deleted=False)
                UserMFA.objects.all().delete()
                self.user.refresh_from_db()
                attempt, code = self.get_code()
                change()
                self.assertRefused(self.exchange(attempt, code), error, status)
                self.assertEqual(AppSignInGrant.objects.count(), 0)

    def test_the_seam_for_the_phone(self):
        """MIP-3484 adds one entry; the rest of the flow is the same."""

        class PhoneSession:
            def caller_allowed(self, request):
                return True

            def respond(self, *, user, auth_time):
                return Response({"phone_session_of": str(user.id)})

        with patch.dict(app_signin_views.SESSION_MAKERS, {app_signin.SESSION_APP: PhoneSession()}):
            attempt, code = self.get_code(Attempt(PHONE))
            response = self.exchange(attempt, code, origin=None)
        self.assertEqual(response.data, {"phone_session_of": str(self.user.id)})
        self.assertNotIn("refresh", response.cookies)

    def test_the_code_and_the_secrets_are_hashed_at_rest_and_not_in_the_logs(self):
        attempt = Attempt()
        with _all_logs() as lines:
            self.reach_page(attempt)
            cookie = self.browser.cookies[app_signin.BIND_COOKIE].value
            code = attempt.read_return(self.decide().data["url"])["code"]
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM app_signin_grant")
                stored = str(cursor.fetchall())
            self.exchange(attempt, code, code_verifier="b" * 43)
            attempt2, code2 = self.get_code()
            token = self.exchange(attempt2, code2).data["access"]
        # The refusal and the sign-in were logged, so an empty list cannot pass for a clean one.
        self.assertTrue(any("code_wrong_verifier" in line for line in lines))
        everything = "\n".join(lines) + stored
        for secret in (code, code2, cookie, attempt.verifier, attempt2.verifier, token):
            self.assertNotIn(secret, everything)

    def test_floods_are_limited(self):
        for view, request in (
            (app_signin_views.AppSignInStartThrottle, lambda: self.start(Attempt())),
            (app_signin_views.AppSignInPageThrottle, self.pending),
            (app_signin_views.AppSignInExchangeThrottle, lambda: self.exchange(Attempt(), "x")),
        ):
            with self.subTest(view.scope), patch.object(view, "rate", "1/hour"):
                self.assertTrue(view.fail_closed)
                cache.clear()
                self.assertNotEqual(request().status_code, 429)
                self.assertEqual(request().status_code, 429)


class ConnectTests(_Base):
    def setUp(self):
        super().setUp()
        self.provider.person = ("p-work", "work@example.com", True)
        self.attacker = User.objects.create_user(
            username="Attacker", email="attacker@example.com", password="pw-123456-long"
        )
        self.app.force_authenticate(self.user)

    def connect(self, attempt, client=None, provider="google", **extra):
        return (client or self.app).post(
            f"{BASE}/{provider}/connect/", attempt.start_params(**extra), format="json"
        )

    def open(self, url, browser=None):
        parts = urlparse(url)
        self.assertEqual(f"{parts.scheme}://{parts.netloc}", "https://api.example.test")
        return (browser or self.browser).get(parts.path, _query(url))

    def connect_code(self, attempt, client=None, browser=None):
        started = self.open(self.connect(attempt, client).data["url"], browser)
        self.callback(_query(started["Location"])["state"], browser)
        return attempt.read_return(self.decide(browser=browser).data["url"])["code"]

    def finish(self, attempt, code, client=None, **changes):
        return (client or self.app).post(
            f"{BASE}/connect/finish/",
            {**attempt.exchange_body(code), **changes},
            format="json",
        )

    def connected(self):
        return ConnectedAccount.objects.filter(provider_user_id="p-work")

    def test_connect_from_the_app(self):
        attempt = Attempt()
        started = self.open(self.connect(attempt).data["url"])
        self.assertEqual(_query(started["Location"])["intent"], "connect")
        self.callback(_query(started["Location"])["state"])
        shown = self.pending().data
        self.assertEqual((shown["kind"], shown["account"]["email"]), ("connect", self.user.email))
        code = attempt.read_return(self.decide().data["url"])["code"]
        # Up to here the provider was asked for nothing.
        self.assertEqual((self.provider.exchanged, self.connected().count()), ([], 0))
        response = self.finish(attempt, code)
        self.assertEqual(response.data, {"connected": True, "provider": "google"})
        self.assertEqual(self.provider.exchanged, ["c"])
        self.assertEqual(self.connected().get().user_id, self.user.id)
        self.assertRefused(self.finish(attempt, code))

    def test_a_phone_can_connect_before_it_has_its_own_session(self):
        attempt = Attempt(PHONE)
        self.assertEqual(self.finish(attempt, self.connect_code(attempt)).status_code, 200)

    def test_the_provider_code_is_encrypted_at_rest(self):
        self.connect_code(Attempt())
        with connection.cursor() as cursor:
            cursor.execute("SELECT provider_code FROM app_signin_grant")
            self.assertTrue(cursor.fetchone()[0].startswith("gAAAA"))

    def test_starting_needs_a_signed_in_person(self):
        self.assertEqual(self.connect(Attempt(), APIClient()).status_code, 401)
        self.assertEqual(self.finish(Attempt(), "x", APIClient()).status_code, 401)

    def test_an_attackers_link_authorized_by_a_victim_connects_nothing(self):
        """The attacker starts a connect in their app and sends the link. The victim authorizes
        and even presses Continue. The code is on the victim's device: their app cannot use it,
        and the attacker, who has the secret and the right account, has no code."""
        attackers_app = APIClient()
        attackers_app.force_authenticate(self.attacker)
        attempt = Attempt()
        code = self.connect_code(attempt, client=attackers_app)
        # The victim's own app, even if it ignored the unknown state and knew the secret.
        self.assertRefused(self.finish(attempt, code))
        self.assertEqual((self.provider.exchanged, self.connected().count()), ([], 0))
        self.assertRefused(self.finish(attempt, code, attackers_app))
        self.assertEqual(self.connected().count(), 0)

    def test_the_link_does_not_say_enough_to_finish(self):
        """Whoever holds the link knows who started, nothing more: not the secret."""
        attempt = Attempt()
        self.assertNotIn(attempt.verifier, self.connect(attempt).data["url"])
        code = self.connect_code(attempt)
        self.assertRefused(self.finish(Attempt(), code))
        self.assertEqual(self.provider.exchanged, [])

    def test_a_sign_in_code_does_not_connect_and_a_connect_code_does_not_sign_in(self):
        attempt = Attempt()
        code = self.connect_code(attempt)
        self.assertRefused(self.exchange(attempt, code, client=APIClient()))
        self.provider.person = ("p-1", "person@example.com", True)
        attempt, code = self.get_code()
        self.assertRefused(self.finish(attempt, code))

    def test_a_callback_in_another_browser_keeps_nothing(self):
        started = self.open(self.connect(Attempt()).data["url"])
        back = self.callback(_query(started["Location"])["state"], browser=APIClient())
        self.assertEqual(_query(back["Location"])["error"], "invalid_state")
        self.assertEqual(AppSignInGrant.objects.count(), 0)

    def test_a_start_link_opens_one_browser_flow_once(self):
        url = self.connect(Attempt()).data["url"]
        self.assertTrue(self.open(url)["Location"].startswith("https://provider.test/"))
        for browser in (self.browser, APIClient()):
            again = self.open(url, browser)
            self.assertEqual(again["Location"], f"{FRONTEND}/oauth/app?error=app_request_invalid")
            self.assertNotIn(app_signin.BIND_COOKIE, again.cookies)

    def test_two_presses_of_the_button_make_two_links(self):
        attempt = Attempt()
        first, second = (self.connect(attempt).data["url"] for _ in range(2))
        for url in (first, second):
            self.assertTrue(self.open(url)["Location"].startswith("https://provider.test/"))

    def test_a_start_link_is_refused_when_its_use_cannot_be_recorded(self):
        url = self.connect(Attempt()).data["url"]
        with patch.object(
            AppSignInUsedTicket.objects, "create", side_effect=OperationalError("down")
        ):
            response = self.open(url)
        self.assertEqual(response["Location"], f"{FRONTEND}/oauth/app?error=app_request_invalid")
        self.assertNotIn(app_signin.BIND_COOKIE, response.cookies)

    def test_a_ticket_is_signed_and_for_one_provider(self):
        url = self.connect(Attempt()).data["url"]
        for changed in (url + "x", url.replace("/google/", "/github/")):
            with self.subTest(changed=changed[-20:]):
                self.assertIn("error=app_request_invalid", self.open(changed)["Location"])

    def test_an_account_of_someone_else_is_still_refused(self):
        ConnectedAccount.objects.create(
            user=self.attacker, provider="google", provider_user_id="p-work"
        )
        attempt = Attempt()
        response = self.finish(attempt, self.connect_code(attempt))
        self.assertRefused(response, "already_connected_to_other_user")

    def test_the_same_checks_on_what_the_app_sends(self):
        response = self.connect(Attempt(), redirect_uri="https://evil.example/")
        self.assertRefused(response, "redirect_uri_not_allowed")
        self.assertRefused(
            self.connect(Attempt(), code_challenge_method="plain"), "code_challenge_required"
        )

    def test_the_web_connect_still_refuses_another_browser(self):
        started = self.app.post(
            "/api/v2/oauth/google/initiate/", {"intent": "connect"}, format="json"
        )
        back = self.callback(_query(started.data["url"])["state"], browser=APIClient())
        self.assertEqual(back["Location"], f"{FRONTEND}/oauth/success?error=invalid_state")
        self.assertEqual(self.provider.exchanged, [])


@override_settings(**{**SETTINGS, **GITHUB_APP, "FRONTEND_BASE_URL": FRONTEND})
class ConnectGitHubAppTests(_Base):
    """ "Connect GitHub" with the GitHub App on: the team and the installation go along."""

    fake_provider = False

    def setUp(self):
        super().setUp()
        self.app.force_authenticate(self.user)
        self.team = TeamMaster.objects.create(owner=self.user, team_name="T")

    def _code(self, attempt, **extra):
        started = self.app.post(
            f"{BASE}/github/connect/",
            attempt.start_params(team_id=str(self.team.team_id)),
            format="json",
        )
        self.assertEqual(started.status_code, 200, started.data)
        self.assertIn("/oauth/app/github_app/start/", started.data["url"])
        parts = urlparse(started.data["url"])
        opened = self.browser.get(parts.path, _query(started.data["url"]))
        self.assertIn("github.com/apps/genos-test-app/installations/new", opened["Location"])
        state = _query(opened["Location"])["state"]
        self.callback(state, provider="github_app", **extra)
        self.assertEqual(self.pending().data["provider"], "github")
        return attempt.read_return(self.decide().data["url"])["code"]

    def _finish(self, attempt, code):
        return self.app.post(f"{BASE}/connect/finish/", attempt.exchange_body(code), format="json")

    def test_the_installation_is_linked_only_when_the_app_finishes(self):
        attempt = Attempt()
        with GitHubStub([_installation(77)]) as github:
            code = self._code(attempt, installation_id="77")
            self.assertEqual(github.calls, [])
            response = self._finish(attempt, code)
        self.assertEqual(response.data, {"connected": True, "provider": "github"})
        self.assertEqual(self.team.github_app_installations.count(), 1)

    def test_an_installation_github_does_not_list_links_nothing(self):
        attempt = Attempt()
        with GitHubStub([_installation(77)]):
            response = self._finish(attempt, self._code(attempt, installation_id="99"))
        self.assertRefused(response, "installation_not_confirmed")
        self.assertEqual(ConnectedAccount.objects.filter(provider="github_app").count(), 0)

    def test_the_role_is_checked_again_at_the_end(self):
        attempt = Attempt()
        with GitHubStub([_installation(77)]):
            code = self._code(attempt, installation_id="77")
            other = User.objects.create_user(
                username="New owner", email="owner@example.com", password="pw-123456-long"
            )
            TeamMaster.objects.filter(pk=self.team.pk).update(owner=other)
            self.assertRefused(self._finish(attempt, code), "team_not_allowed")


class CleanupTests(_Base):
    def test_rows_nobody_came_back_for_go(self):
        self.reach_page(Attempt())
        AppSignInGrant.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.reach_page(Attempt(), browser=APIClient())
        self.assertEqual(AppSignInGrant.objects.count(), 1)
        AppSignInGrant.objects.update(expires_at=timezone.now() - timedelta(days=2))
        self.assertEqual(housekeeping_prune.delete_in_batches("app_signin_grants"), 1)

    def test_the_example_client_uses_the_registered_addresses(self):
        for app in (DESKTOP, PHONE):
            self.assertIn(
                app["redirect_uri"], app_signin.NATIVE_APPS[app["client_id"]].redirect_uris
            )
