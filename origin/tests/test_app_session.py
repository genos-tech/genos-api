"""The phone app's session (MIP-3484): one test for each thing that must not work, and the ways in.

The passkey tests use the software authenticator of `test_passkey_signin.py`: nothing about an
assertion is mocked. Two requests at the same moment are in `test_app_session_race.py`.
"""

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import OperationalError
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken

from origin.models.common.app_session_models import AppSession
from origin.models.common.mfa_models import UserMFA
from origin.models.common.security_event_models import SecurityEvent
from origin.models.common.team_models import TeamMembers
from origin.services import (
    app_sessions,
    crypto,
    housekeeping_prune,
    recent_auth,
    schedule_defaults,
    totp,
)
from origin.services.account_deletion import delete_account
from origin.services.credential_revocation import end_all_credentials
from origin.services.session_tokens import SessionRefreshToken, end_other_sessions
from origin.tests import test_app_signin
from origin.tests.app_signin_client import PHONE, Attempt
from origin.tests.passkey_soft_authenticator import SoftAuthenticator
from origin.tests.test_base import BaseAPITestCase
from origin.tests.test_passkey_signin import PASSWORD, PasskeySigninBase
from origin.views.common import app_session_views, auth_views

User = get_user_model()
BASE = "/api/v2/app/session"
PASSWORD_URL = f"{BASE}/password/"
MFA = f"{BASE}/mfa/"
PASSKEY_OPTIONS = f"{BASE}/passkey/options/"
PASSKEY_VERIFY = f"{BASE}/passkey/verify/"
STEP_OPTIONS = f"{BASE}/mfa/passkey/options/"
STEP_VERIFY = f"{BASE}/mfa/passkey/"
RENEW = f"{BASE}/renew/"
END = f"{BASE}/end/"
ROUTES = [
    PASSWORD_URL,
    MFA,
    PASSKEY_OPTIONS,
    PASSKEY_VERIFY,
    STEP_OPTIONS,
    STEP_VERIFY,
    RENEW,
    END,
]
ME = "/api/v2/user/me/"
WEB_SIGNIN = "/api/v2/user/signin/"
WEB_REFRESH = "/api/v2/user/signin/refresh/"
ON = dict(APP_SESSION_ENABLED=True, PASSKEYS_ENABLED=True)
OVER = (401, {"error": "session_ended"})


@override_settings(**ON)
class _Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        app_sessions._noted.clear()
        for user in (self.user, self.user2):
            user.is_email_verified = True
            user.save(update_fields=["is_email_verified"])
        self.phone = APIClient()

    def post(self, url, body=None, client=None, **headers):
        return (client or self.phone).post(url, body or {}, format="json", **headers)

    def sign_in(self, email="test@example.com", password=PASSWORD, **headers):
        return self.post(PASSWORD_URL, {"email": email, "password": password}, **headers)

    def signed_in(self) -> dict:
        response = self.sign_in()
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def renew(self, token, **headers):
        return self.post(RENEW, {"renewal_token": token}, **headers)

    def renewed(self, token) -> dict:
        response = self.renew(token)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def use(self, access):
        return APIClient().get(ME, HTTP_AUTHORIZATION=f"Bearer {access}")

    def later(self, **delta):
        """The rest of the test happens this much later."""
        moment = timezone.now() + timedelta(**delta)
        patcher = patch.object(app_sessions.timezone, "now", return_value=moment)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertOver(self, response):
        self.assertEqual((response.status_code, response.json()), OVER)

    def events(self, action):
        return SecurityEvent.objects.filter(action=action)


class SwitchTests(_Base):
    def test_off_by_default(self):
        with override_settings():
            del settings.APP_SESSION_ENABLED
            self.assertFalse(app_sessions.is_enabled())

    def test_every_route_but_the_sign_out_answers_404_while_off(self):
        token = self.signed_in()["renewal_token"]
        with override_settings(APP_SESSION_ENABLED=False):
            for url in ROUTES:
                if url == END:
                    continue
                for body in ({}, {"renewal_token": token}):
                    response = self.post(url, body)
                    self.assertEqual(response.status_code, 404, url)
                    self.assertNotIn(b"session_ended", response.content)
        # Off is a pause: nobody was signed out by it.
        self.renewed(token)

    def test_signing_out_works_while_off(self):
        token = self.signed_in()["renewal_token"]
        with override_settings(APP_SESSION_ENABLED=False):
            for headers in ({"HTTP_ORIGIN": "null"}, {"HTTP_SEC_FETCH_SITE": "none"}):
                refused = self.post(END, {"renewal_token": token}, **headers)
                self.assertEqual(refused.status_code, 403)
            self.assertEqual(AppSession.objects.count(), 1)
            response = self.post(END, {"renewal_token": token})
            self.assertEqual((response.status_code, response.json()), (200, {"ended": True}))
        self.assertEqual(AppSession.objects.count(), 0)
        self.assertEqual(self.events("signout").count(), 1)
        self.assertOver(self.renew(token))

    @override_settings(PASSKEYS_ENABLED=False)
    def test_the_passkey_routes_need_the_passkey_switch_too(self):
        for url in (PASSKEY_OPTIONS, PASSKEY_VERIFY, STEP_OPTIONS, STEP_VERIFY):
            self.assertEqual(self.post(url).status_code, 404, url)


class BrowserTests(_Base):
    """A web page must not be able to use these routes, whichever page it is."""

    def test_any_origin_is_refused_on_every_route(self):
        for origin in (settings.FRONTEND_BASE_URL, "https://evil.example", "null", ""):
            for url in ROUTES:
                response = self.post(url, HTTP_ORIGIN=origin)
                self.assertEqual(
                    (response.status_code, response.json()),
                    (403, {"error": "origin_not_allowed"}),
                    (url, origin),
                )

    def test_fetch_metadata_is_refused_without_an_origin(self):
        for name in ("SITE", "MODE", "DEST", "USER"):
            for url in ROUTES:
                response = self.post(url, **{f"HTTP_SEC_FETCH_{name}": "none"})
                self.assertEqual(response.status_code, 403, (url, name))

    def test_a_right_password_from_a_page_makes_no_session(self):
        self.assertEqual(self.sign_in(HTTP_ORIGIN="https://evil.example").status_code, 403)
        self.assertEqual(AppSession.objects.count(), 0)

    def test_a_page_that_holds_a_token_cannot_renew_or_end(self):
        token = self.signed_in()["renewal_token"]
        self.assertEqual(self.renew(token, HTTP_SEC_FETCH_SITE="none").status_code, 403)
        self.assertEqual(
            self.post(END, {"renewal_token": token}, HTTP_ORIGIN="null").status_code, 403
        )
        self.renewed(token)

    def test_only_json_is_read(self):
        token = self.signed_in()["renewal_token"]
        for url in ROUTES:
            for kind in ("application/x-www-form-urlencoded", "text/plain"):
                response = self.phone.post(url, f"renewal_token={token}", content_type=kind)
                self.assertEqual(response.status_code, 415, (url, kind))
            response = self.phone.post(url, {"renewal_token": token})  # multipart
            self.assertEqual(response.status_code, 415, url)

    def test_nothing_but_post(self):
        for url in ROUTES:
            for method in ("get", "put", "patch", "delete"):
                self.assertEqual(getattr(self.phone, method)(url).status_code, 405, url)

    def test_no_answer_lets_another_site_read_it(self):
        response = self.sign_in()
        self.assertNotIn("Access-Control-Allow-Origin", response)

    def test_no_origin_does_not_turn_an_app_token_into_a_web_session(self):
        body = self.signed_in()
        client = APIClient()
        client.cookies["refresh"] = body["renewal_token"]
        self.assertEqual(client.post(WEB_REFRESH).status_code, 403)


class CookieTests(_Base):
    def test_no_route_sets_a_cookie_and_none_may_be_cached(self):
        token = self.signed_in()["renewal_token"]
        for response in (self.sign_in(), self.renew(token), self.post(END), self.post(MFA)):
            self.assertEqual(response.cookies, {})
            self.assertEqual(response["Cache-Control"], "no-store")

    def test_a_cookie_changes_nothing(self):
        """The phone's system may send cookies it still has from a web view."""
        web = SessionRefreshToken.for_user(self.user2)
        self.phone.cookies["refresh"] = str(web)
        body = self.signed_in()
        self.assertEqual(body["account"]["user_id"], str(self.user.pk))
        self.renewed(body["renewal_token"])
        self.assertEqual(self.post(RENEW).status_code, 400)
        client = APIClient()
        client.cookies["refresh"] = str(web)
        self.assertEqual(client.post(WEB_REFRESH).status_code, 200)

    def test_a_bearer_token_is_not_read(self):
        self.phone.credentials(HTTP_AUTHORIZATION="Bearer nonsense")
        self.assertEqual(self.sign_in().status_code, 200)


class TwoKindsOfTokenTests(_Base):
    """The web's tokens and the app's are never accepted in each other's place."""

    def test_an_app_token_is_nothing_at_the_web_doors(self):
        token = self.signed_in()["renewal_token"]
        client = APIClient()
        client.cookies["refresh"] = token
        refused = client.post(WEB_REFRESH)
        self.assertEqual(
            (refused.status_code, refused.json()),
            (403, {"error": "Invalid or expired refresh token"}),
        )
        self.assertEqual(self.use(token).status_code, 401)
        client = APIClient()
        client.cookies["refresh"] = token
        self.assertIn(client.get("/media/chat/x.png").status_code, (401, 403, 404))
        # And the attempt did not end the app's session.
        self.renewed(token)

    def test_media_does_not_read_an_app_token_as_a_person(self):
        from origin.views.common.media_views import _media_request_user

        request = type("R", (), {})()
        request.META, request.headers = {}, {}
        request.COOKIES = {"refresh": self.signed_in()["renewal_token"]}
        self.assertFalse(getattr(_media_request_user(request), "pk", None))

    def test_a_web_token_is_nothing_at_the_app_doors_and_stays_good(self):
        client = APIClient()
        client.post(WEB_SIGNIN, {"email": "test@example.com", "password": PASSWORD}, format="json")
        web = client.cookies["refresh"].value
        access = str(AccessToken.for_user(self.user))
        with self.assertNumQueries(0):
            self.assertOver(self.renew(web))
            self.assertOver(self.renew(access))
        self.assertEqual(self.post(END, {"renewal_token": web}).status_code, 200)
        self.assertEqual(client.post(WEB_REFRESH).status_code, 200)

    def test_signing_in_makes_no_web_token(self):
        body = self.signed_in()
        self.assertEqual(OutstandingToken.objects.count(), 0)
        self.assertEqual(set(body), {"access", "expires_in", "renewal_token", "account"})
        self.assertEqual(body["renewal_token"].count("."), 1)  # not a JWT

    def test_an_access_token_does_not_renew(self):
        self.assertOver(self.renew(self.signed_in()["access"]))


class PasswordTests(_Base):
    def test_the_answer(self):
        body = self.signed_in()
        self.assertEqual(body["expires_in"], settings.SIMPLE_JWT["ACCESS_TOKEN_LIFETIME"].seconds)
        self.assertEqual(
            body["account"],
            {
                "user_id": str(self.user.pk),
                "name": self.user.username,
                "email": self.user.email,
                "team_id": str(self.team.team_id),
            },
        )
        me = self.use(body["access"])
        self.assertEqual(me.status_code, 200)

    def test_the_team_is_never_guessed(self):
        TeamMembers.objects.filter(attendee=self.user).delete()
        self.assertIsNone(self.signed_in()["account"]["team_id"])

    def test_wrong_password_and_unknown_address_answer_the_same(self):
        wrong = self.sign_in(password="wrong")
        unknown = self.sign_in(email="nobody@example.com")
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual((unknown.status_code, unknown.json()), (401, wrong.json()))
        # A refused password must not look like a session that is over.
        self.assertNotEqual(wrong.json(), OVER[1])
        self.assertEqual(AppSession.objects.count(), 0)

    def test_an_address_that_is_not_confirmed(self):
        User.objects.filter(pk=self.user.pk).update(is_email_verified=False)
        response = self.sign_in()
        self.assertEqual(
            (response.status_code, response.json()["detail"]), (403, "email_not_verified")
        )

    def test_a_deactivated_account(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.sign_in().status_code, 401)

    def test_the_human_check_is_asked_as_on_the_web(self):
        from django.http import JsonResponse

        refused = JsonResponse({"code": "human_check_failed"}, status=400)
        with patch.object(auth_views.turnstile, "refusal", return_value=refused) as check:
            self.assertEqual(self.sign_in().json(), {"code": "human_check_failed"})
        check.assert_called_once()

    def test_wrong_passwords_on_both_doors_fill_one_lock(self):
        """The app's route must not give a second set of tries."""
        web = APIClient()
        status = None
        for i in range(60):
            cache_free = {"REMOTE_ADDR": f"10.0.0.{i}"}  # past the limit per address
            if i % 2:
                status = self.sign_in(password="wrong", **cache_free).status_code
            else:
                status = web.post(
                    WEB_SIGNIN,
                    {"email": "test@example.com", "password": "wrong"},
                    format="json",
                    **cache_free,
                ).status_code
            if status == 429:
                break
        self.assertEqual(status, 429)
        for response in (
            self.sign_in(REMOTE_ADDR="10.9.9.9"),
            web.post(
                WEB_SIGNIN,
                {"email": "test@example.com", "password": PASSWORD},
                format="json",
                REMOTE_ADDR="10.9.9.8",
            ),
        ):
            self.assertEqual(response.status_code, 429)
            self.assertNotEqual(response.json(), OVER[1])

    def test_the_limits_are_the_web_ones(self):
        for app, web in (
            (app_session_views.AppPasswordView, auth_views.CustomTokenObtainPairView),
            (app_session_views.AppMfaView, app_session_views.SignInMfaView),
            (app_session_views.AppPasskeyVerifyView, app_session_views.PasskeySignInVerifyView),
            (app_session_views.AppSecondStepView, app_session_views.PasskeySecondStepView),
        ):
            self.assertTrue(web.throttle_classes)
            self.assertIs(app.throttle_classes, web.throttle_classes)

    def test_it_is_in_the_security_log(self):
        self.signed_in()
        event = self.events("signin.succeeded").get()
        self.assertEqual((event.actor_id, event.metadata["app"]), (self.user.pk, "phone"))
        self.sign_in(password="wrong")
        self.assertEqual(self.events("signin.failed").count(), 1)


class SecondStepTests(_Base):
    def setUp(self):
        super().setUp()
        self.secret = totp.generate_secret()
        UserMFA.objects.create(
            user=self.user,
            secret_encrypted=crypto.encrypt(self.secret),
            confirmed_at=timezone.now(),
        )

    def test_the_password_alone_opens_nothing(self):
        body = self.sign_in().json()
        self.assertTrue(body["mfa_required"])
        self.assertNotIn("access", body)
        self.assertNotIn("renewal_token", body)
        self.assertEqual(AppSession.objects.count(), 0)
        self.assertOver(self.renew(body["mfa_token"]))
        self.assertEqual(self.use(body["mfa_token"]).status_code, 401)

    def test_a_wrong_code_and_then_the_right_one(self):
        token = self.sign_in().json()["mfa_token"]
        wrong = self.post(MFA, {"mfa_token": token, "code": "000000"})
        self.assertEqual(wrong.status_code, 401)
        self.assertNotEqual(wrong.json(), OVER[1])
        self.assertEqual(AppSession.objects.count(), 0)
        right = self.post(MFA, {"mfa_token": token, "code": totp.totp(self.secret)})
        self.assertEqual(right.status_code, 200, right.content)
        self.renewed(right.json()["renewal_token"])
        event = self.events("signin.succeeded").get()
        self.assertEqual(
            (event.metadata["second_factor"], event.metadata["app"]), ("totp", "phone")
        )
        self.assertEqual(OutstandingToken.objects.count(), 0)

    def test_a_made_up_pending_token(self):
        response = self.post(MFA, {"mfa_token": "x", "code": totp.totp(self.secret)})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(AppSession.objects.count(), 0)


class PasskeyTests(PasskeySigninBase):
    """The challenge of a web page is not good on the app's routes, nor the other way round."""

    WEB = "/api/v2/user/signin"

    def setUp(self):
        super().setUp()
        on = override_settings(**ON)
        on.enable()
        self.addCleanup(on.disable)

    def answer(self, options_url, verify_url, device=None, **extra):
        cid, challenge, _ = self.begin(options_url, **extra)
        credential = (device or self.device).assert_(challenge)
        return self.client.post(
            verify_url, {"challenge_id": cid, "credential": credential, **extra}, format="json"
        )

    def test_a_passkey_signs_in(self):
        response = self.answer(PASSKEY_OPTIONS, PASSKEY_VERIFY)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["account"]["user_id"], str(self.user.pk))
        self.assertEqual(response.cookies, {})
        self.assertEqual(OutstandingToken.objects.count(), 0)
        self.assertEqual(
            self.client.post(
                RENEW, {"renewal_token": body["renewal_token"]}, format="json"
            ).status_code,
            200,
        )

    def test_challenges_do_not_cross(self):
        for options_url, verify_url in (
            (f"{self.WEB}/passkey/options/", PASSKEY_VERIFY),
            (PASSKEY_OPTIONS, f"{self.WEB}/passkey/verify/"),
        ):
            response = self.answer(options_url, verify_url)
            self.assertIn(response.status_code, (400, 401), response.content)
            self.assertNotIn("refresh", response.cookies)
        self.assertEqual(AppSession.objects.count(), 0)

    def test_second_step_challenges_do_not_cross(self):
        self.turn_on_mfa(self.user)
        web, app = f"{self.WEB}/mfa/passkey/options/", f"{self.WEB}/mfa/passkey/"
        token = self.pending()["mfa_token"]
        for options_url, verify_url in ((web, STEP_VERIFY), (STEP_OPTIONS, app)):
            response = self.answer(options_url, verify_url, mfa_token=token)
            self.assertIn(response.status_code, (400, 401), response.content)
        self.assertEqual(AppSession.objects.count(), 0)

    def test_a_passkey_as_the_second_step(self):
        self.turn_on_mfa(self.user)
        token = self.pending()["mfa_token"]
        response = self.answer(STEP_OPTIONS, STEP_VERIFY, mfa_token=token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("renewal_token", response.json())

    def test_the_second_step_needs_that_persons_passkey(self):
        self.turn_on_mfa(self.user)
        token = self.pending()["mfa_token"]
        response = self.answer(STEP_OPTIONS, STEP_VERIFY, device=self.device2, mfa_token=token)
        self.assertIn(response.status_code, (400, 401))
        self.assertEqual(AppSession.objects.count(), 0)

    def test_an_answer_works_once(self):
        cid, challenge, _ = self.begin(PASSKEY_OPTIONS)
        body = {"challenge_id": cid, "credential": self.device.assert_(challenge)}
        self.assertEqual(self.client.post(PASSKEY_VERIFY, body, format="json").status_code, 200)
        again = self.client.post(PASSKEY_VERIFY, body, format="json")
        self.assertIn(again.status_code, (400, 401))
        self.assertEqual(AppSession.objects.count(), 1)

    def test_a_passkey_of_another_site(self):
        stranger = SoftAuthenticator(origin="https://evil.example")
        stranger.credential_id, stranger.key = self.device.credential_id, self.device.key
        stranger.user_handle = self.device.user_handle
        self.assertIn(
            self.answer(PASSKEY_OPTIONS, PASSKEY_VERIFY, stranger).status_code, (400, 401)
        )
        self.assertEqual(AppSession.objects.count(), 0)


class RenewTests(_Base):
    def test_every_renewal_gives_a_new_token_and_a_working_access_token(self):
        token, seen = self.signed_in()["renewal_token"], set()
        for _ in range(4):
            body = self.renewed(token)
            self.assertEqual(set(body), {"access", "expires_in", "renewal_token"})
            token = body["renewal_token"]
            seen.add(token)
            self.assertEqual(self.use(body["access"]).status_code, 200)
        self.assertEqual(len(seen), 4)
        self.assertEqual(AppSession.objects.count(), 1)

    def test_a_used_token_ends_the_session_for_everybody(self):
        first = self.signed_in()["renewal_token"]
        second = self.renewed(first)["renewal_token"]
        third = self.renewed(second)["renewal_token"]
        self.later(seconds=61)
        self.assertOver(self.renew(first))
        self.assertOver(self.renew(third))
        self.assertEqual(AppSession.objects.count(), 0)
        event = self.events("session.refresh_reused").get()
        self.assertEqual((event.actor_id, event.metadata), (self.user.pk, {"app": "phone"}))

    def test_reuse_touches_no_other_session(self):
        web = APIClient()
        web.post(WEB_SIGNIN, {"email": "test@example.com", "password": PASSWORD}, format="json")
        other = self.signed_in()["renewal_token"]
        first = self.signed_in()["renewal_token"]
        second = self.renewed(first)["renewal_token"]
        self.renewed(second)
        self.later(seconds=61)
        self.assertOver(self.renew(first))
        self.renewed(other)
        self.assertEqual(web.post(WEB_REFRESH).status_code, 200)

    def test_a_copied_token_used_after_the_app_got_the_next_one(self):
        first = self.signed_in()["renewal_token"]
        body = self.renewed(first)
        self.use(body["access"])  # the app has the new token
        self.later(seconds=61)
        self.assertOver(self.renew(first))
        self.assertOver(self.renew(body["renewal_token"]))
        self.assertEqual(self.use(body["access"]).status_code, 401)

    def test_a_copied_token_used_first_is_found_when_the_app_comes_back(self):
        """The thief renews, uses the session, and the app then sends the token it still has."""
        first = self.signed_in()["renewal_token"]
        stolen = self.renewed(first)
        self.use(stolen["access"])
        self.later(minutes=30)
        self.assertOver(self.renew(first))
        self.assertOver(self.renew(stolen["renewal_token"]))

    def test_two_holders_who_both_renew_without_using_anything(self):
        first = self.signed_in()["renewal_token"]
        thief = self.renewed(first)["renewal_token"]
        app = self.renewed(first)["renewal_token"]
        self.assertNotEqual(thief, app)
        next_of_thief = self.renewed(thief)["renewal_token"]
        self.assertOver(self.renew(app))
        self.assertOver(self.renew(next_of_thief))
        self.assertEqual(self.events("session.renewals_crossed").count(), 1)

    def test_a_made_up_token_ends_nothing(self):
        token = self.signed_in()["renewal_token"]
        session_id = token.split(".")[0]
        signature = token.split(":")[1]
        for made_up in (
            f"{session_id}.{'a' * 43}:{signature}",
            f"{session_id}.{'a' * 43}:{'b' * 43}",
            token[:-1] + ("A" if token[-1] != "A" else "B"),
            token.upper(),
        ):
            self.assertOver(self.renew(made_up))
            self.post(END, {"renewal_token": made_up})
        self.assertEqual(self.events("session.refresh_reused").count(), 0)
        self.renewed(token)

    def test_a_token_signed_for_something_else(self):
        from django.core import signing

        token = self.signed_in()["renewal_token"]
        value = token.split(":")[0].split(".")[0] + "." + "c" * 43
        self.assertOver(self.renew(signing.Signer(salt="something.else").sign(value)))
        self.renewed(token)

    def test_the_token_is_not_in_the_database(self):
        body = self.signed_in()
        next_body = self.renewed(body["renewal_token"])
        row = json.dumps(list(AppSession.objects.values()), default=str)
        for token in (body["renewal_token"], next_body["renewal_token"]):
            self.assertNotIn(token, row)
            self.assertNotIn(token.split(".")[1].split(":")[0], row)

    def test_no_token_is_logged(self):
        with test_app_signin._all_logs() as lines:
            first = self.signed_in()["renewal_token"]
            second = self.renewed(first)["renewal_token"]
            self.renewed(second)
            self.later(seconds=61)
            self.renew(first)
        text = "\n".join(lines)
        self.assertIn("app session not renewed: reused", text)
        for token in (first, second):
            self.assertNotIn(token.split(".")[1][:20], text)

    def test_input_that_is_not_a_token(self):
        for url in (RENEW, END):
            for value in (None, "", 5, True, ["x"], {"a": 1}):
                response = self.post(url, {"renewal_token": value})
                self.assertEqual(
                    (response.status_code, response.json()),
                    (400, {"error": "renewal_token_required"}),
                    (url, value),
                )
        for text in (
            "x",
            "\x00",
            "a" * 100_000,
            "é" * 120,
            "٣" * 32 + "." + "a" * 43 + ":" + "a" * 43,
        ):
            self.assertOver(self.renew(text))
            self.assertEqual(self.post(END, {"renewal_token": text}).status_code, 200)

    def test_malformed_input_on_the_sign_in_routes(self):
        odd = [None, 5, True, ["x"], {"a": 1}, "\x00", "x" * 10_000]
        for url in ROUTES[:6]:
            for value in odd:
                body = dict.fromkeys(
                    ("email", "password", "mfa_token", "code", "challenge_id", "credential"), value
                )
                cache.clear()
                response = self.post(url, body)
                self.assertLess(response.status_code, 500, (url, str(value)[:20]))
                self.assertNotIn(b"renewal_token", response.content)
        self.assertEqual(AppSession.objects.count(), 0)


class LostAnswerTests(_Base):
    """A phone in a tunnel, or an app closed before it could store the answer."""

    def test_the_old_token_works_until_the_new_one_arrived(self):
        old = self.signed_in()["renewal_token"]
        for _ in range(5):
            self.renewed(old)  # and the answer is lost
        body = self.renewed(old)
        self.assertEqual(self.use(body["access"]).status_code, 200)
        self.renewed(body["renewal_token"])
        self.assertEqual(self.events("session.refresh_reused").count(), 0)

    def test_also_days_later(self):
        old = self.signed_in()["renewal_token"]
        self.renewed(old)
        self.later(days=6)
        self.renewed(old)

    def test_a_copy_that_overtakes_the_first_use_does_not_sign_out(self):
        """The app has its answer; a delayed copy of its request is worked on before it used it."""
        old = self.signed_in()["renewal_token"]
        body = self.renewed(old)
        self.renewed(old)  # nobody gets this answer
        self.assertEqual(self.use(body["access"]).status_code, 200)
        self.later(minutes=30)
        self.renewed(body["renewal_token"])
        self.assertEqual(self.events("session.refresh_reused").count(), 0)

    def test_a_token_that_never_arrived_is_dead_once_another_one_did(self):
        old = self.signed_in()["renewal_token"]
        lost = self.renewed(old)
        self.use(self.renewed(old)["access"])
        self.assertOver(self.renew(lost["renewal_token"]))

    def test_the_access_token_of_a_dead_one_brings_nothing_back(self):
        old = self.signed_in()["renewal_token"]
        lost, got = self.renewed(old), self.renewed(old)
        self.use(got["access"])
        before = AppSession.objects.values().get()
        self.use(lost["access"])
        self.assertEqual(AppSession.objects.values().get(), before)
        self.renewed(got["renewal_token"])

    def test_only_the_last_few_are_kept(self):
        old = self.signed_in()["renewal_token"]
        made = [self.renewed(old)["renewal_token"] for _ in range(app_sessions.MAX_SUCCESSORS + 1)]
        self.assertEqual(len(AppSession.objects.get().successors), app_sessions.MAX_SUCCESSORS)
        self.renewed(made[1])
        self.assertOver(self.renew(made[0]))

    def test_a_late_copy_of_a_request_does_not_sign_out(self):
        old = self.signed_in()["renewal_token"]
        body = self.renewed(old)
        self.use(body["access"])
        late = self.renew(old)
        self.assertEqual((late.status_code, late.json()), (409, {"error": "try_again"}))
        self.renewed(body["renewal_token"])

    def test_using_the_access_token_is_written_down_once(self):
        body = self.renewed(self.signed_in()["renewal_token"])
        with patch.object(
            AppSession.objects, "select_for_update", wraps=AppSession.objects.select_for_update
        ) as looked:
            for _ in range(3):
                self.use(body["access"])
        self.assertEqual(looked.call_count, 1)
        self.assertEqual(AppSession.objects.get().successors, [])

    def test_a_web_access_token_costs_no_query_more(self):
        with patch.object(app_sessions, "note_delivered") as noted:
            self.use(str(SessionRefreshToken.for_user(self.user).access_token))
        noted.assert_not_called()

    def test_the_memory_of_a_process_does_not_grow_for_ever(self):
        body = self.signed_in()
        with patch.object(app_sessions, "_NOTED_MAX", 3):
            app_sessions._noted.update((str(i), 1) for i in range(3))
            self.use(body["access"])
        self.assertEqual(len(app_sessions._noted), 1)


class CrossedRenewalTests(_Base):
    """Two renewals answered for one token: the app can go on with one of them only."""

    def test_the_other_one_ends_the_session_under_its_own_name(self):
        old = self.signed_in()["renewal_token"]
        lost = self.renewed(old)
        got = self.renewed(old)
        self.use(got["access"])
        self.later(days=1)
        self.assertOver(self.renew(lost["renewal_token"]))
        self.assertOver(self.renew(got["renewal_token"]))
        event = self.events("session.renewals_crossed").get()
        self.assertEqual((event.actor_id, event.metadata), (self.user.pk, {"app": "phone"}))
        self.assertEqual(self.events("session.refresh_reused").count(), 0)

    def test_also_when_it_was_one_too_many_to_keep(self):
        old = self.signed_in()["renewal_token"]
        made = [self.renewed(old)["renewal_token"] for _ in range(app_sessions.MAX_SUCCESSORS + 1)]
        self.assertOver(self.renew(made[0]))
        self.assertEqual(self.events("session.renewals_crossed").count(), 1)

    def test_a_replaced_token_keeps_its_name(self):
        """It was held, so it did arrive: that is a used token, also next to a dropped one."""
        first = self.signed_in()["renewal_token"]
        self.renewed(first)
        second = self.renewed(first)["renewal_token"]
        self.renewed(second)
        self.later(seconds=61)
        self.assertOver(self.renew(first))
        self.assertEqual(self.events("session.refresh_reused").count(), 1)
        self.assertEqual(self.events("session.renewals_crossed").count(), 0)

    def test_the_list_does_not_grow_for_ever(self):
        token = self.signed_in()["renewal_token"]
        with patch.object(app_sessions, "MAX_DROPPED", 3):
            for _ in range(5):
                self.renewed(token)
                last_lost = self.renewed(token)["renewal_token"]
                token = self.renewed(token)["renewal_token"]
                self.renewed(token)
        self.assertEqual(len(AppSession.objects.get().dropped), 3)
        self.assertOver(self.renew(last_lost))
        self.assertEqual(self.events("session.renewals_crossed").count(), 1)


class DroppedAccessTokenTests(_Base):
    """The access token of a renewal that was dropped goes on working, and is written down."""

    ACTION = "session.dropped_token_used"

    def crossed(self):
        old = self.signed_in()["renewal_token"]
        lost, got = self.renewed(old), self.renewed(old)
        self.use(got["access"])
        return lost, got

    def test_it_is_in_the_security_log_and_ends_nothing(self):
        lost, got = self.crossed()
        self.assertEqual(self.events(self.ACTION).count(), 0)
        self.assertEqual(self.use(lost["access"]).status_code, 200)
        event = self.events(self.ACTION).get()
        self.assertEqual((event.actor_id, event.metadata), (self.user.pk, {"app": "phone"}))
        self.renewed(got["renewal_token"])

    def test_once_however_often_and_on_however_many_processes(self):
        lost, _ = self.crossed()
        for _ in range(3):
            self.use(lost["access"])
            app_sessions._noted.clear()  # another process
        self.assertEqual(self.events(self.ACTION).count(), 1)

    def test_an_ordinary_older_access_token_is_not_one(self):
        first = self.signed_in()
        second = self.renewed(first["renewal_token"])
        self.use(second["access"])
        third = self.renewed(second["renewal_token"])
        self.use(third["access"])
        for body in (first, second, third):
            self.assertEqual(self.use(body["access"]).status_code, 200)
        self.assertEqual(self.events(self.ACTION).count(), 0)

    def test_nor_is_one_whose_session_is_over(self):
        body = self.signed_in()
        self.post(END, {"renewal_token": body["renewal_token"]})
        self.assertEqual(self.use(body["access"]).status_code, 401)
        self.assertEqual(self.events(self.ACTION).count(), 0)


class NotingNeverBreaksARequestTests(_Base):
    def test_a_database_error(self):
        for broken in ("filter", "select_for_update"):
            body = self.renewed(self.signed_in()["renewal_token"])
            with (
                patch.object(AppSession.objects, broken, side_effect=OperationalError("gone")),
                self.assertLogs(app_sessions.logger, "ERROR") as logs,
            ):
                self.assertEqual(self.use(body["access"]).status_code, 200, broken)
            self.assertEqual(len(logs.records), 1)
            # Not remembered as done: the next request does it.
            self.assertEqual(self.use(body["access"]).status_code, 200)
            session = AppSession.objects.get(successors=[], generation=2)
            self.assertNotEqual(session.replaced_hash, "")
            session.delete()

    def test_no_lock_when_there_is_nothing_to_write(self):
        body = self.signed_in()
        with patch.object(
            AppSession.objects, "select_for_update", wraps=AppSession.objects.select_for_update
        ) as locked:
            self.use(body["access"])
        locked.assert_not_called()


class LifetimeTests(_Base):
    def test_a_month_unused_is_the_end(self):
        token = self.signed_in()["renewal_token"]
        self.later(days=29)
        token = self.renewed(token)["renewal_token"]
        self.later(days=30, seconds=1)
        self.assertOver(self.renew(token))
        self.assertEqual(AppSession.objects.count(), 0)
        self.assertEqual(self.events("session.refresh_reused").count(), 0)

    def test_a_used_one_goes_on_but_not_for_ever(self):
        token, start, days = self.signed_in()["renewal_token"], timezone.now(), 0
        with patch.object(app_sessions.timezone, "now") as now:
            while days < 174:
                days += 29
                now.return_value = start + timedelta(days=days)
                token = self.renewed(token)["renewal_token"]
            now.return_value = start + timedelta(days=180, seconds=5)
            self.assertOver(self.renew(token))

    def test_old_rows_are_cleaned_up(self):
        self.signed_in()
        sets = {s.name: s for s in housekeeping_prune.SETS}
        find = sets["app_sessions"].queryset
        self.assertEqual(find(timezone.now()).count(), 0)
        self.assertEqual(find(timezone.now() + timedelta(days=29)).count(), 0)
        self.assertEqual(find(timezone.now() + timedelta(days=31)).count(), 1)


class EndTests(_Base):
    def test_sign_out(self):
        body, other = self.signed_in(), self.signed_in()
        token = body["renewal_token"]
        response = self.post(END, {"renewal_token": token})
        self.assertEqual((response.status_code, response.json()), (200, {"ended": True}))
        self.assertOver(self.renew(token))
        self.assertEqual(self.use(body["access"]).status_code, 401)
        self.assertEqual(self.use(other["access"]).status_code, 200)
        self.assertEqual(self.events("signout").count(), 1)

    def test_again_and_unknown_answer_the_same(self):
        token = self.signed_in()["renewal_token"]
        self.post(END, {"renewal_token": token})
        for value in (token, "nothing"):
            response = self.post(END, {"renewal_token": value})
            self.assertEqual((response.status_code, response.json()), (200, {"ended": True}))
        self.assertEqual(self.events("signout").count(), 1)

    def test_with_a_token_whose_replacement_was_lost(self):
        old = self.signed_in()["renewal_token"]
        self.renewed(old)
        self.post(END, {"renewal_token": old})
        self.assertEqual(AppSession.objects.count(), 0)

    def test_only_this_phone(self):
        one, two = self.signed_in()["renewal_token"], self.signed_in()["renewal_token"]
        self.post(END, {"renewal_token": one})
        self.renewed(two)


class EndedElsewhereTests(_Base):
    def test_a_new_password(self):
        body = self.signed_in()
        self.user.refresh_from_db()
        self.user.set_password("another-pass-1234")
        self.user.save()
        self.assertEqual(self.use(body["access"]).status_code, 401)
        self.assertOver(self.renew(body["renewal_token"]))

    def test_a_new_server_key_signs_nobody_out_while_the_old_one_is_still_known(self):
        used, unused = self.signed_in()["renewal_token"], self.signed_in()["renewal_token"]
        old_key = settings.SECRET_KEY
        with override_settings(SECRET_KEY="k" * 60, SECRET_KEY_FALLBACKS=[old_key]):
            used = self.renewed(used)["renewal_token"]
        with override_settings(SECRET_KEY="k" * 60, SECRET_KEY_FALLBACKS=[]):
            self.renewed(used)
            self.assertOver(self.renew(unused))

    def test_the_password_reset_path(self):
        body = self.signed_in()
        self.user.refresh_from_db()
        self.user.set_password("another-pass-1234")
        self.user.save()
        end_all_credentials(self.user, by="password_reset")
        self.assertOver(self.renew(body["renewal_token"]))

    def test_sign_out_everywhere(self):
        body = self.signed_in()
        end_other_sessions(self.user)
        self.assertEqual(self.use(body["access"]).status_code, 401)
        self.assertOver(self.renew(body["renewal_token"]))

    def test_sign_out_everywhere_else_keeps_the_phone_that_asked(self):
        asked, other = self.signed_in(), self.signed_in()
        family = AccessToken(asked["access"])["fam"]
        end_other_sessions(self.user, keep_family=family)
        self.assertEqual(self.use(asked["access"]).status_code, 200)
        self.renewed(self.renewed(asked["renewal_token"])["renewal_token"])
        self.assertOver(self.renew(other["renewal_token"]))

    def test_a_deactivated_and_a_deleted_account(self):
        for field, value in (("is_active", False), ("is_deleted", True)):
            token = self.signed_in()["renewal_token"]
            User.objects.filter(pk=self.user.pk).update(**{field: value})
            self.assertOver(self.renew(token))
            User.objects.filter(pk=self.user.pk).update(is_active=True, is_deleted=False)

    def test_deleting_an_account_deletes_its_phones(self):
        body = self.sign_in("other@example.com", "otherpass123").json()
        keep = self.signed_in()["renewal_token"]
        delete_account(self.user2)
        self.assertFalse(AppSession.objects.filter(user_id=self.user2.pk).exists())
        self.assertOver(self.renew(body["renewal_token"]))
        self.renewed(keep)

    def test_the_operator_cut_off_ends_them_also_when_already_deactivated(self):
        for active in (True, False):
            User.objects.filter(pk=self.user.pk).update(is_active=True)
            token = self.signed_in()["renewal_token"]
            User.objects.filter(pk=self.user.pk).update(is_active=active)
            call_command(
                "operator_cutoff", "user", str(self.user.pk), "--reason", "test", stdout=StringIO()
            )
            self.assertFalse(AppSession.objects.filter(user=self.user).exists(), active)
            event = self.events("operator.user_deactivated").first()
            self.assertEqual(event.metadata["phone_sessions_ended"], 1)
            self.assertOver(self.renew(token))


class AnswerTests(_Base):
    """Only `session_ended` may sign the person out, so nothing else may look like it."""

    def test_too_many_tries(self):
        token = self.signed_in()["renewal_token"]
        with patch.object(app_session_views.AppRenewThrottle, "rate", "2/hour"):
            answers = [self.renew("x") for _ in range(3)]
        self.assertEqual(answers[-1].status_code, 429)
        self.assertNotIn(b"session_ended", answers[-1].content)
        cache.clear()
        self.renewed(token)

    def test_a_server_error_ends_nothing(self):
        token = self.signed_in()["renewal_token"]
        client = APIClient(raise_request_exception=False)
        with patch.object(app_sessions, "_tokens", side_effect=RuntimeError):
            response = self.post(RENEW, {"renewal_token": token}, client=client)
        self.assertEqual(response.status_code, 500)
        self.assertNotIn(b"session_ended", response.content)
        self.renewed(token)
        self.assertEqual(AppSession.objects.get().generation, 2)


class ScheduleDefaultsTests(_Base):
    def test_a_person_who_only_uses_the_phone_counts_as_active(self):
        self.assertNotIn(self.user, schedule_defaults.pending_members())
        self.signed_in()
        self.assertIn(self.user, schedule_defaults.pending_members())


@override_settings(**ON)
class BrowserCodeTests(test_app_signin._Base):
    """Google and GitHub: the one-time code of the browser sign-in, swapped for this session."""

    def phone_code(self):
        return self.get_code(Attempt(PHONE))

    def test_the_code_opens_an_app_session(self):
        attempt, code = self.phone_code()
        response = self.exchange(attempt, code, origin=None)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(set(response.json()), {"access", "expires_in", "renewal_token", "account"})
        self.assertEqual(response.cookies, {})
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(OutstandingToken.objects.count(), 0)

    def test_a_page_cannot_swap_the_code_and_does_not_use_it_up(self):
        attempt, code = self.phone_code()
        for headers in ({"origin": test_app_signin.FRONTEND}, {"origin": "https://evil.example"}):
            response = self.exchange(attempt, code, **headers)
            self.assertRefused(response, "origin_not_allowed", 403)
        self.assertEqual(self.exchange(attempt, code, origin=None).status_code, 200)

    def test_a_desktop_code_does_not_open_an_app_session(self):
        attempt, code = self.get_code()
        response = self.exchange(attempt, code, origin=None, **PHONE)
        self.assertRefused(response)
        self.assertEqual(AppSession.objects.count(), 0)

    def test_the_moment_of_the_sign_in_stays_through_renewals(self):
        attempt, code = self.phone_code()
        body = self.exchange(attempt, code, origin=None).json()
        at = AccessToken(body["access"])[recent_auth.AUTH_TIME_CLAIM]
        self.assertAlmostEqual(at, timezone.now().timestamp(), delta=30)
        AppSession.objects.update(
            ts_authenticated_at=timezone.now() - timedelta(hours=3),
        )
        renewed = self.app.post(
            RENEW, {"renewal_token": body["renewal_token"]}, format="json"
        ).json()
        old = AccessToken(renewed["access"])[recent_auth.AUTH_TIME_CLAIM]
        self.assertAlmostEqual(old, timezone.now().timestamp() - 3 * 3600, delta=30)

    @override_settings(APP_SESSION_ENABLED=False)
    def test_refused_at_the_start_and_at_the_end_while_off(self):
        started = self.start(Attempt(PHONE))
        self.assertNotIn("provider.test", started.get("Location", ""))
        with override_settings(APP_SESSION_ENABLED=True):
            attempt, code = self.phone_code()
        self.assertRefused(self.exchange(attempt, code, origin=None), "invalid_client")

    def test_a_password_sign_in_has_no_such_moment(self):
        """So "Confirm it's you" goes on asking for the password."""
        self.user.set_password(PASSWORD)
        self.user.is_email_verified = True
        self.user.save()
        body = self.app.post(
            PASSWORD_URL,
            {"email": "person@example.com", "password": PASSWORD},
            format="json",
        ).json()
        self.assertNotIn(recent_auth.AUTH_TIME_CLAIM, AccessToken(body["access"]))
