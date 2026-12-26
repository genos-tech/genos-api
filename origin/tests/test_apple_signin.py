"""Sign in with Apple in the phone app (MIP-3489): the ways in, and each thing that must not work.

Apple is played by `FakeApple`, with real keys: identity tokens are signed with RSA and checked by
the code under test, and the client secret it sends is checked with the public half of the key.
Nothing here talks to Apple.
"""

import os
import time
from unittest.mock import patch

import jwt
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient

from origin.models.common.invite_models import TeamInvite
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import ConnectedAccount
from origin.services import apple_signin, crypto, passkey_challenges, signup_consent
from origin.services.account_deletion import delete_account
from origin.services.oauth.registry import supported_provider_names
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()

BASE = "/api/v2/app/session"
NONCE = f"{BASE}/apple/nonce/"
SIGNIN = f"{BASE}/apple/"
CREATE = f"{BASE}/apple/create/"
RENEW = f"{BASE}/renew/"
APP = "dev.genosai.app"
TEAM = "TEAM123456"
KEY_ID = "KEY1234567"
RELAY = "k7f3q9@privaterelay.appleid.com"

APPLE_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OUR_EC = ec.generate_private_key(ec.SECP256R1())
OUR_PEM = OUR_EC.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()


class _Answer:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self.body = body or {}

    def json(self):
        return self.body


class FakeApple:
    """Apple's two endpoints and the tokens its sheet hands the app."""

    def __init__(self):
        self.codes = {}
        self.exchanged = []
        self.revoked = []
        self.down = False

    def identity_token(self, *, sub="apple-sub-1", key=APPLE_RSA, drop=(), **claims):
        now = int(time.time())
        claims = {
            "iss": "https://appleid.apple.com",
            "aud": APP,
            "iat": now,
            "exp": now + 600,
            "sub": sub,
            "email": RELAY,
            "email_verified": "true",
            "is_private_email": "true",
            **claims,
        }
        for name in drop:
            claims.pop(name, None)
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "apple-1"})

    def code_for(self, token):
        code = f"code-{len(self.codes)}"
        self.codes[code] = token
        return code

    def _check_client_secret(self, data):
        header = jwt.get_unverified_header(data["client_secret"])
        claims = jwt.decode(
            data["client_secret"],
            OUR_EC.public_key(),
            algorithms=["ES256"],
            audience="https://appleid.apple.com",
            issuer=TEAM,
        )
        assert header["kid"] == KEY_ID
        assert claims["sub"] == data["client_id"]

    def post(self, url, data=None, **kwargs):
        assert kwargs["allow_redirects"] is False and kwargs["timeout"]
        if self.down:
            raise requests.ConnectionError("down")
        self._check_client_secret(data)
        if url == apple_signin.REVOKE_URL:
            self.revoked.append((data["token"], data["client_id"]))
            return _Answer(200)
        assert url == apple_signin.TOKEN_URL and data["grant_type"] == "authorization_code"
        token = self.codes.pop(data["code"], None)
        if token is None:
            return _Answer(400, {"error": "invalid_grant"})
        self.exchanged.append(data["code"])
        number = len(self.exchanged)
        return _Answer(
            200,
            {
                "access_token": f"apple-access-{number}",
                "refresh_token": f"apple-refresh-{number}",
                "id_token": token,
                "expires_in": 3600,
            },
        )


@override_settings(APP_SESSION_ENABLED=True, APNS_TEAM_ID=TEAM)
class _Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        env = patch.dict(
            os.environ,
            {
                "APPLE_APP_SIGNIN_ENABLED": "true",
                "APPLE_SIGNIN_KEY": OUR_PEM.replace("\n", "\\n"),
                "APPLE_SIGNIN_KEY_ID": KEY_ID,
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.apple = FakeApple()
        for target, fake in (
            ("origin.services.apple_signin.requests.post", self.apple.post),
            ("origin.services.apple_signin._signing_key", lambda token: APPLE_RSA.public_key()),
            ("origin.services.apple_signin._spawn", lambda fn: fn()),
            ("origin.services.apple_signin.REVOKE_PAUSE_SECONDS", 0),
            ("origin.views.common.app_apple_views.kick_off_demo_reindex", lambda *a, **k: None),
        ):
            patcher = patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.phone = APIClient()

    def post(self, url, body=None, **headers):
        return self.phone.post(url, body or {}, format="json", **headers)

    def nonce(self):
        response = self.post(NONCE)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def press(self, *, name="Hanako Yamada", token_nonce=None, challenge_id=None, **claims):
        """One press of Apple's button: what the sheet gives the app, sent to the server."""
        made = self.nonce()
        claims.setdefault("nonce", token_nonce or made["nonce"])
        token = self.apple.identity_token(**claims)
        body = {
            "challenge_id": challenge_id or made["challenge_id"],
            "identity_token": token,
            "authorization_code": self.apple.code_for(token),
        }
        if name:
            body["name"] = name
        return self.post(SIGNIN, body)

    def create(self, signup_token, accepted=True, team_name="Hanako's workspace"):
        return self.post(
            CREATE,
            {"signup_token": signup_token, "accepted_terms": accepted, "team_name": team_name},
        )

    def sign_up(self, **claims):
        asked = self.press(**claims)
        self.assertEqual(asked.status_code, 200, asked.content)
        self.assertTrue(asked.json()["terms_required"])
        made = self.create(asked.json()["signup_token"])
        self.assertEqual(made.status_code, 200, made.content)
        return User.objects.get(pk=made.json()["account"]["user_id"]), made.json()


class AppleSwitchTests(_Base):
    def test_off_means_every_route_is_not_there(self):
        for change in (
            {"APPLE_APP_SIGNIN_ENABLED": ""},
            {"APPLE_SIGNIN_KEY": ""},
            {"APPLE_SIGNIN_KEY_ID": ""},
        ):
            with patch.dict(os.environ, change):
                for url in (NONCE, SIGNIN, CREATE):
                    self.assertEqual(self.post(url).status_code, 404, (change, url))
        with override_settings(APP_SESSION_ENABLED=False):
            self.assertEqual(self.post(NONCE).status_code, 404)

    def test_web_pages_cannot_call_the_routes(self):
        for url in (NONCE, SIGNIN, CREATE):
            response = self.post(url, HTTP_ORIGIN="https://genosai.dev")
            self.assertEqual(response.status_code, 403, url)

    def test_the_web_has_no_apple_sign_in(self):
        self.assertNotIn("apple", supported_provider_names())


class AppleSignUpTests(_Base):
    def test_a_new_person_is_asked_to_agree_before_anything_is_made(self):
        users = User.objects.count()
        response = self.press()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {"terms_required", "signup_token", "email"})
        self.assertEqual(response.json()["email"], RELAY)
        self.assertEqual(User.objects.count(), users)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertFalse(response.cookies)

    def test_the_held_sign_in_is_encrypted(self):
        with patch("origin.services.apple_signin.crypto.encrypt", wraps=crypto.encrypt) as sealed:
            token = self.press().json()["signup_token"]
        held = cache.get("apple:signup:" + token)
        self.assertNotIn(RELAY, str(held))
        self.assertIn("apple-refresh-1", sealed.call_args.args[0])

    def test_agreeing_makes_the_account_its_workspace_and_a_session(self):
        with self.captureOnCommitCallbacks(execute=True):
            user, answer = self.sign_up()
        self.assertEqual(user.primary_auth_provider, "apple")
        self.assertEqual(user.username, "Hanako Yamada")
        self.assertEqual(user.email, RELAY)
        self.assertTrue(user.is_email_verified)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.terms_version, signup_consent.TERMS_VERSION)
        self.assertIsNotNone(user.terms_accepted_at)

        row = ConnectedAccount.objects.get(user=user)
        self.assertEqual((row.provider, row.provider_user_id), ("apple", "apple-sub-1"))
        self.assertTrue(row.is_login_identity)
        self.assertEqual(crypto.decrypt(row.refresh_token_encrypted), "apple-refresh-1")
        self.assertNotIn("apple-refresh-1", row.refresh_token_encrypted)
        self.assertEqual(row.scopes, ["name", "email", f"client:{APP}"])

        team = TeamMaster.objects.get(owner=user)
        self.assertEqual(team.team_name, "Hanako's workspace")
        self.assertEqual(answer["account"]["team_id"], str(team.team_id))
        self.assertEqual(
            self.post(RENEW, {"renewal_token": answer["renewal_token"]}).status_code, 200
        )
        event = SecurityEvent.objects.get(action=SecurityAction.SIGNIN_SUCCEEDED, actor_id=user.pk)
        self.assertEqual((event.metadata["method"], event.metadata["app"]), ("apple", "phone"))

    def test_without_a_yes_to_the_terms_nothing_is_made(self):
        token = self.press().json()["signup_token"]
        users = User.objects.count()
        for no in (False, None, "no", 1):
            response = self.create(token, accepted=no)
            self.assertEqual(response.json(), {"error": "terms_not_accepted"}, no)
        self.assertEqual(User.objects.count(), users)
        # The person can still agree afterwards.
        self.assertEqual(self.create(token).status_code, 200)

    def test_the_signup_token_works_once(self):
        token = self.press().json()["signup_token"]
        self.assertEqual(self.create(token).status_code, 200)
        again = self.create(token)
        self.assertEqual((again.status_code, again.json()), (400, {"error": "invalid_grant"}))

    def test_a_made_up_signup_token_is_refused(self):
        for token in ("", "x" * 40, None, ["a"], "y" * 500):
            self.assertEqual(self.create(token).status_code, 400, token)

    def test_no_name_from_apple_gives_the_address_name(self):
        user, _ = self._sign_up_without_name()
        self.assertEqual(user.username, RELAY.split("@")[0])

    def _sign_up_without_name(self):
        token = self.press(name=None).json()["signup_token"]
        made = self.create(token)
        return User.objects.get(pk=made.json()["account"]["user_id"]), made

    def test_an_invited_person_gets_no_workspace_of_their_own(self):
        TeamInvite.objects.create(
            team=self.team,
            invited_email=RELAY,
            invited_by=self.user,
            token_hash="h" * 64,
            expires_at=self.later(),
        )
        user, answer = self.sign_up()
        self.assertFalse(TeamMembers.objects.filter(attendee=user).exists())
        self.assertIsNone(answer["account"]["team_id"])

    def later(self):
        from datetime import timedelta

        from django.utils import timezone

        return timezone.now() + timedelta(days=1)


class AppleReturningTests(_Base):
    def test_the_same_apple_account_signs_in_without_being_asked_again(self):
        user, _ = self.sign_up()
        response = self.press(name=None)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["account"]["user_id"], str(user.pk))
        self.assertIn("renewal_token", response.json())
        # The newest grant is kept: that is the one to end at Apple.
        row = ConnectedAccount.objects.get(user=user)
        self.assertEqual(crypto.decrypt(row.refresh_token_encrypted), "apple-refresh-2")

    def test_it_is_apples_id_that_counts_not_the_address(self):
        user, _ = self.sign_up()
        response = self.press(email="new-relay@privaterelay.appleid.com")
        self.assertEqual(response.json()["account"]["user_id"], str(user.pk))

    def test_a_suspended_account_does_not_sign_in(self):
        user, _ = self.sign_up()
        User.objects.filter(pk=user.pk).update(is_active=False)
        response = self.press()
        self.assertEqual(
            (response.status_code, response.json()), (403, {"error": "account_inactive"})
        )


class AppleJoiningTests(_Base):
    """The rule of Google and GitHub: an address alone never opens an account."""

    def test_an_address_with_a_password_account_is_not_joined(self):
        response = self.press(email=self.user.email, email_verified=True)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"error": "email_in_use", "primary": "email"})
        self.assertFalse(ConnectedAccount.objects.filter(provider="apple").exists())

    def test_the_answer_names_how_the_account_signs_in(self):
        User.objects.filter(pk=self.user.pk).update(primary_auth_provider="google")
        response = self.press(email=self.user.email)
        self.assertEqual(response.json(), {"error": "email_in_use", "primary": "google"})

    def test_an_address_apple_did_not_verify_is_refused_before_it_is_looked_up(self):
        for email in (self.user.email, "nobody@example.com"):
            for unverified in ("false", False, None):
                response = self.press(email=email, email_verified=unverified)
                self.assertEqual(
                    response.json(), {"error": "email_not_verified"}, (email, unverified)
                )


class AppleTokenTests(_Base):
    def assert_refused(self, response, *, exchanged=0):
        self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_grant"}))
        self.assertEqual(len(self.apple.exchanged), exchanged)
        self.assertEqual(User.objects.count(), self.users)

    def setUp(self):
        super().setUp()
        self.users = User.objects.count()

    def test_every_part_of_the_token_is_checked(self):
        now = int(time.time())
        for why, claims in (
            ("signature", {"key": OTHER_RSA}),
            ("issuer", {"iss": "https://example.com"}),
            ("another app", {"aud": "com.example.other"}),
            ("two audiences", {"aud": [APP, "com.example.other"]}),
            ("expired", {"exp": now - 60}),
            ("no expiry", {"drop": ("exp",)}),
            ("no subject", {"drop": ("sub",)}),
            ("no nonce", {"drop": ("nonce",)}),
            ("another nonce", {"token_nonce": "somebody-elses"}),
        ):
            with self.subTest(why):
                self.assert_refused(self.press(**claims))

    def test_a_token_without_a_signature_is_refused(self):
        made = self.nonce()
        token = jwt.encode({"sub": "x", "nonce": made["nonce"], "aud": APP}, None, algorithm="none")
        response = self.post(
            SIGNIN,
            {
                "challenge_id": made["challenge_id"],
                "identity_token": token,
                "authorization_code": "c",
            },
        )
        self.assert_refused(response)

    def test_a_token_signed_with_a_shared_secret_is_refused(self):
        made = self.nonce()
        token = jwt.encode({"sub": "x", "nonce": made["nonce"]}, "s" * 64, algorithm="HS256")
        response = self.post(
            SIGNIN, {"challenge_id": made["challenge_id"], "identity_token": token}
        )
        self.assert_refused(response)

    def test_the_nonce_works_once(self):
        made = self.nonce()
        token = self.apple.identity_token(nonce=made["nonce"])
        body = {"challenge_id": made["challenge_id"], "identity_token": token}
        first = self.post(SIGNIN, {**body, "authorization_code": self.apple.code_for(token)})
        self.assertEqual(first.status_code, 200)
        replay = self.post(SIGNIN, {**body, "authorization_code": self.apple.code_for(token)})
        self.assert_refused(replay, exchanged=1)

    def test_a_challenge_made_for_something_else_is_not_a_nonce(self):
        other = passkey_challenges.issue("app_signin")
        self.assert_refused(self.press(challenge_id=other.challenge_id))

    def test_a_code_apple_refuses(self):
        made = self.nonce()
        response = self.post(
            SIGNIN,
            {
                "challenge_id": made["challenge_id"],
                "identity_token": self.apple.identity_token(nonce=made["nonce"]),
                "authorization_code": "used-or-made-up",
            },
        )
        self.assert_refused(response)

    def test_another_persons_code_is_refused(self):
        made = self.nonce()
        theirs = self.apple.identity_token(sub="someone-else", nonce=made["nonce"])
        response = self.post(
            SIGNIN,
            {
                "challenge_id": made["challenge_id"],
                "identity_token": self.apple.identity_token(nonce=made["nonce"]),
                "authorization_code": self.apple.code_for(theirs),
            },
        )
        self.assert_refused(response, exchanged=1)

    def test_apple_being_down_is_not_a_wrong_token(self):
        self.apple.down = True
        response = self.press()
        self.assertEqual(
            (response.status_code, response.json()), (503, {"error": "apple_unavailable"})
        )

    def test_a_body_that_is_no_sign_in_at_all(self):
        for body in ({}, {"challenge_id": 3, "identity_token": {}, "authorization_code": []}):
            self.assert_refused(self.post(SIGNIN, body))


class AppleDeletionTests(_Base):
    def delete(self, user):
        with self.captureOnCommitCallbacks(execute=True):
            delete_account(user)

    def test_deleting_the_account_ends_the_grant_at_apple(self):
        user, _ = self.sign_up()
        self.delete(user)
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", APP)])
        self.assertFalse(ConnectedAccount.objects.filter(provider="apple").exists())

    def test_also_with_the_switches_off(self):
        user, _ = self.sign_up()
        with patch.dict(os.environ, {"APPLE_APP_SIGNIN_ENABLED": ""}):
            self.delete(user)
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", APP)])

    def test_apple_being_down_does_not_keep_the_account(self):
        user, _ = self.sign_up()
        self.apple.down = True
        with self.assertLogs("origin.services.apple_signin", "ERROR") as logs:
            self.delete(user)
        self.assertNotIn("apple-refresh-1", "".join(logs.output))
        self.assertFalse(ConnectedAccount.objects.filter(provider="apple").exists())

    def test_an_account_without_apple_asks_apple_nothing(self):
        self.delete(User.objects.create_user("lone@example.com", "lone", "pw-123456789!"))
        self.assertEqual(self.apple.revoked, [])
