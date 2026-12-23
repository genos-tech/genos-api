"""What a request to a route that signs a person in must look like (MIP-3508).

It is a JSON request, and when it names an `Origin` it is one of our frontends. A request with no
`Origin` is accepted, as on the refresh endpoint. Anything else is refused before the handler runs:
no session is minted and no cookie is set.
"""

from __future__ import annotations

import json
from unittest import mock
from urllib.parse import urlencode

from django.test import override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.tests.test_passkey_signin import SIGNIN_OPTIONS, STEP_OPTIONS, PasskeySigninBase
from origin.tests.test_team_invite import _make_invite
from origin.views.common.auth_views import DemoSignInThrottle

OURS = "http://localhost:3000"
THEIRS = "https://elsewhere.example"
JSON = "application/json"

ACCEPTED_HEADERS = {
    "no origin": {},
    "our origin": {"HTTP_ORIGIN": OURS},
    "our origin, same site": {"HTTP_ORIGIN": OURS, "HTTP_SEC_FETCH_SITE": "same-site"},
}
REFUSED_HEADERS = {
    "another origin": {"HTTP_ORIGIN": THEIRS},
    "another origin, same site": {"HTTP_ORIGIN": THEIRS, "HTTP_SEC_FETCH_SITE": "same-site"},
    "null origin": {"HTTP_ORIGIN": "null"},
    "cross-site": {"HTTP_SEC_FETCH_SITE": "cross-site"},
    "cross-site with our origin": {"HTTP_ORIGIN": OURS, "HTTP_SEC_FETCH_SITE": "cross-site"},
}
# content type -> the body as that type carries it
NOT_JSON_BODIES = {
    "application/x-www-form-urlencoded": urlencode,
    MULTIPART_CONTENT: lambda body: encode_multipart(BOUNDARY, body),
    "text/plain": json.dumps,
    "": json.dumps,
}


@override_settings(CORS_ALLOWED_ORIGINS=[OURS], CORS_ALLOW_ALL_ORIGINS=False)
class SignInRequestChecks(PasskeySigninBase):
    """Each route has a builder that returns a fresh, valid `(url, body)`."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch("origin.services.demo_seeder.kick_off_demo_reindex")
        patcher.start()
        self.addCleanup(patcher.stop)
        self._invites = 0

    # -- the routes -----------------------------------------------------------------------
    def password(self):
        return "/api/v2/user/signin/", {"email": "test@example.com", "password": "testpass123"}

    def invite_signup(self):
        self._invites += 1
        email = f"invited{self._invites}@example.com"
        _, raw = _make_invite(self.team, email, inviter=self.user)
        return "/api/v2/user/signup/", {
            "username": "Invited",
            "email": email,
            "password": "a-long-enough-pass1",
            "invite_token": raw,
            "accepted_terms": True,
        }

    def demo(self):
        return "/api/v2/user/demo/", {"lang": "en"}

    def two_step_code(self):
        self.turn_on_mfa_once()
        token = self.pending()["mfa_token"]
        return "/api/v2/user/signin/mfa/", {"mfa_token": token, "code": "123456"}

    def passkey(self):
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        return "/api/v2/user/signin/passkey/verify/", {
            "challenge_id": cid,
            "credential": self.device.assert_(challenge),
        }

    def two_step_passkey(self):
        self.turn_on_mfa_once()
        token = self.pending()["mfa_token"]
        cid, challenge, _ = self.begin(STEP_OPTIONS, mfa_token=token)
        return "/api/v2/user/signin/mfa/passkey/", {
            "mfa_token": token,
            "challenge_id": cid,
            "credential": self.device.assert_(challenge),
        }

    def turn_on_mfa_once(self):
        if not hasattr(self.user, "mfa_on"):
            self.turn_on_mfa(self.user)
            self.user.mfa_on = True

    # -- helpers --------------------------------------------------------------------------
    def send(self, url, body, headers, content_type=JSON, encode=json.dumps):
        self.client.cookies.clear()
        return self.client.generic("POST", url, encode(body), content_type=content_type, **headers)

    def sessions(self):
        return (
            OutstandingToken.objects.count(),
            SecurityEvent.objects.filter(action=SecurityAction.SIGNIN_SUCCEEDED).count(),
        )

    def assert_renewal_token_only_in_the_cookie(self, res):
        """The cookie is HttpOnly; the body, which page scripts read, does not carry it too."""
        cookie = res.cookies["refresh"]
        self.assertTrue(cookie.value)
        self.assertTrue(cookie["httponly"])
        self.assertNotIn("refresh", res.json())
        self.assertNotIn(cookie.value, res.content.decode())

    def assert_signs_in(self, route):
        for name, headers in ACCEPTED_HEADERS.items():
            with self.subTest(headers=name):
                url, body = route()
                res = self.send(url, body, headers)
                self.assertIn(res.status_code, (200, 201), res.content)
                self.assertIn("access", res.json())
                self.assert_renewal_token_only_in_the_cookie(res)
        with self.subTest("json with a charset"):
            url, body = route()
            res = self.send(url, body, {}, content_type="application/json; charset=utf-8")
            self.assertIn(res.status_code, (200, 201), res.content)

    def assert_refuses(self, route):
        url, body = route()
        before = self.sessions()
        with mock.patch("origin.services.mfa.verify_second_factor", return_value="totp"):
            cases = [
                (f"json, {name}", 403, headers, JSON, json.dumps)
                for name, headers in REFUSED_HEADERS.items()
            ]
            cases += [
                (f"{content_type or 'no content type'}, {name}", 415, headers, content_type, enc)
                for content_type, enc in NOT_JSON_BODIES.items()
                for name, headers in ACCEPTED_HEADERS.items()
            ]
            cases.append(
                (
                    "form from another origin",
                    403,
                    {"HTTP_ORIGIN": THEIRS},
                    "application/x-www-form-urlencoded",
                    urlencode,
                )
            )
            for name, expected, headers, content_type, encode in cases:
                with self.subTest(name):
                    res = self.send(url, body, headers, content_type, encode)
                    self.assertEqual(res.status_code, expected, res.content)
                    self.assertNotIn("refresh", res.cookies)
                    self.assertNotIn("access", res.json())
        self.assertEqual(self.sessions(), before)

    # -- tests ----------------------------------------------------------------------------
    def test_password_signs_in(self):
        self.assert_signs_in(self.password)

    def test_password_refuses(self):
        self.assert_refuses(self.password)

    def test_invite_signup_signs_in(self):
        self.assert_signs_in(self.invite_signup)

    def test_invite_signup_refuses(self):
        self.assert_refuses(self.invite_signup)

    def test_demo_signs_in(self):
        self.assert_signs_in(self.demo)

    def test_demo_refuses(self):
        self.assert_refuses(self.demo)

    def test_two_step_code_signs_in(self):
        with mock.patch("origin.services.mfa.verify_second_factor", return_value="totp"):
            self.assert_signs_in(self.two_step_code)

    def test_two_step_code_refuses(self):
        self.assert_refuses(self.two_step_code)

    def test_passkey_signs_in(self):
        self.assert_signs_in(self.passkey)

    def test_passkey_refuses(self):
        self.assert_refuses(self.passkey)

    def test_two_step_passkey_signs_in(self):
        self.assert_signs_in(self.two_step_passkey)

    def test_two_step_passkey_refuses(self):
        self.assert_refuses(self.two_step_passkey)

    def test_the_cookie_alone_renews_and_signs_out(self):
        url, body = self.password()
        self.assertEqual(self.send(url, body, {}).status_code, 200)
        renewed = self.client.post("/api/v2/user/signin/refresh/")
        self.assertEqual(renewed.status_code, 200, renewed.content)
        self.assertNotIn("refresh", renewed.json())
        self.assertEqual(self.client.post("/api/v2/user/signout/").status_code, 200)

    def test_a_refused_request_does_not_count_toward_the_rate_limit(self):
        url, body = self.demo()
        with mock.patch.object(DemoSignInThrottle, "rate", "1/hour"):
            for _ in range(3):
                self.assertEqual(self.send(url, body, {"HTTP_ORIGIN": THEIRS}).status_code, 403)
            self.assertEqual(self.send(url, body, {}).status_code, 201)
