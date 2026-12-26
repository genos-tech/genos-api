"""Sign in with Apple in the phone app (MIP-3489): the ways in, and each thing that must not work.

Apple is played by `FakeApple`, with real keys: identity tokens are signed with RSA and checked by
the code under test, and the client secret it sends is checked with the public half of the key.
Nothing here talks to Apple.
"""

import io
import json
import os
import time
from datetime import timedelta
from unittest.mock import patch

import jwt
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from origin.models.common.app_session_models import AppSession
from origin.models.common.apple_revocation_models import AppleRevocation
from origin.models.common.invite_models import TeamInvite
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import ConnectedAccount
from origin.services import apple_signin, crypto, passkey_challenges, recent_auth, signup_consent
from origin.services.account_deletion import delete_account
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
        self.revoke_tries = 0
        self.down = False
        self.revoke_down = False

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
            self.revoke_tries += 1
            if self.revoke_down:
                raise requests.ConnectionError("down")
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
    #: Whether the code under test fetches and reads Apple's keys itself.
    real_keys = False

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
        keys = (
            ()
            if self.real_keys
            else (
                ("origin.services.apple_signin._signing_key", lambda token: APPLE_RSA.public_key()),
            )
        )
        for target, fake in (
            *keys,
            ("origin.services.apple_signin.requests.post", self.apple.post),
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

    def test_the_web_has_a_switch_of_its_own(self):
        self.assertFalse(apple_signin.web_is_enabled())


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


class AppleNoAddressTests(_Base):
    """Apple gives no address for a person with no account (MIP-4042): they agreed once before,
    or their Apple Account has none."""

    NO_ADDRESS = ("email", "email_verified", "is_private_email")
    REFUSED = {"error": "email_missing", "code": "invalid_grant"}

    def test_makes_no_account_and_ends_the_permission(self):
        users = User.objects.count()
        response = self.press(drop=self.NO_ADDRESS)
        self.assertEqual((response.status_code, response.json()), (403, self.REFUSED))
        self.assertEqual(User.objects.count(), users)
        self.assertFalse(ConnectedAccount.objects.filter(provider="apple").exists())
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", APP)])
        event = SecurityEvent.objects.get(action=SecurityAction.SIGNIN_FAILED)
        self.assertEqual(event.metadata, {"method": "apple", "reason": "email_missing"})

    def test_an_empty_address_is_none(self):
        self.assertEqual(self.press(email="").json(), self.REFUSED)

    def test_the_next_press_makes_the_account(self):
        self.press(drop=self.NO_ADDRESS)
        user, _ = self.sign_up()
        self.assertEqual((user.email, user.username), (RELAY, "Hanako Yamada"))

    def test_apple_not_answering_the_end_changes_nothing_for_the_person(self):
        self.apple.revoke_down = True
        response = self.press(drop=self.NO_ADDRESS)
        self.assertEqual((response.status_code, response.json()), (403, self.REFUSED))
        self.assertEqual(self.apple.revoke_tries, 1)
        self.assertFalse(AppleRevocation.objects.exists())

    def test_pressed_again_after_leaving_the_terms(self):
        """The name and the address of a moment ago still count, while they are held."""
        self.press()
        again = self.press(name=None, drop=self.NO_ADDRESS)
        self.assertEqual(again.json()["email"], RELAY)
        made = self.create(again.json()["signup_token"])
        user = User.objects.get(pk=made.json()["account"]["user_id"])
        self.assertEqual((user.email, user.username), (RELAY, "Hanako Yamada"))
        self.assertEqual(self.apple.revoked, [])

    def test_what_is_held_is_only_for_the_same_person(self):
        self.press()
        response = self.press(sub="apple-sub-2", drop=self.NO_ADDRESS)
        self.assertEqual(response.json(), self.REFUSED)

    def test_what_is_held_is_encrypted_and_goes_with_the_sign_up(self):
        token = self.press().json()["signup_token"]
        key = apple_signin._held_key("apple-sub-1")
        self.assertNotIn(RELAY, str(cache.get(key)))
        self.create(token)
        self.assertIsNone(cache.get(key))

    def test_the_web_does_not_end_the_permission_of_a_sign_up_that_waits(self):
        token = self.press().json()["signup_token"]
        end = {"sub": "apple-sub-1", "refresh_token": "web", "client_id": "dev.genosai.web"}
        apple_signin.end_unused_grant(**end)
        self.assertEqual(self.apple.revoked, [])
        self.create(token)
        User.objects.filter(primary_auth_provider="apple").delete()
        apple_signin.end_unused_grant(**end)
        self.assertEqual(self.apple.revoked, [("web", "dev.genosai.web")])

    def test_an_address_in_use_ends_the_permission_too(self):
        """So the next press names the address, and the way in, again."""
        User.objects.create(email="taro@example.com", primary_auth_provider="google")
        for number in (1, 2):
            response = self.press(email="taro@example.com")
            self.assertEqual(response.json()["error"], "email_in_use")
            self.assertEqual(self.apple.revoked[-1], (f"apple-refresh-{number}", APP))

    def test_one_that_was_held_without_an_address_makes_no_account_either(self):
        held = apple_signin.hold_signup(
            apple_signin.AppleIdentity(
                sub="apple-sub-1",
                client_id=APP,
                email=None,
                email_verified=False,
                name="Hanako",
                access_token="access",
                refresh_token="held-refresh",
                expires_in=3600,
                vouched_at=int(time.time()),
            )
        )
        users = User.objects.count()
        response = self.create(held)
        self.assertEqual((response.status_code, response.json()), (403, self.REFUSED))
        self.assertEqual(User.objects.count(), users)
        self.assertEqual(self.apple.revoked, [("held-refresh", APP)])

    def test_an_account_made_with_apple_signs_in_and_keeps_its_address(self):
        user, _ = self.sign_up()
        response = self.press(drop=self.NO_ADDRESS)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["account"]["user_id"], str(user.pk))
        self.assertEqual(ConnectedAccount.objects.get(user=user).provider_email, RELAY)
        self.assertEqual(self.apple.revoked, [])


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
        with self.assertLogs("origin.services.apple_signin", "WARNING") as logs:
            self.delete(user)
        self.assertNotIn("apple-refresh-1", "".join(logs.output))
        self.assertFalse(ConnectedAccount.objects.filter(provider="apple").exists())

    def test_an_account_without_apple_asks_apple_nothing(self):
        self.delete(User.objects.create_user("lone@example.com", "lone", "pw-123456789!"))
        self.assertEqual(self.apple.revoked, [])


@override_settings(PASSKEYS_ENABLED=True)
class AppleRecentSignInTests(_Base):
    """A person who has just pressed Apple's button has signed in recently, as with Google."""

    def use(self, access):
        self.phone.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    def make_key(self, access):
        self.use(access)
        response = self.phone.post("/api/v2/api-keys/", {"name": "k"}, format="json")
        self.phone.credentials()
        return response

    def assert_just_signed_in(self, session):
        claim = AccessToken(session["access"])[recent_auth.AUTH_TIME_CLAIM]
        self.assertLess(abs(time.time() - claim), 30)
        self.assertNotIn(
            self.make_key(session["access"]).json().get("code"),
            (recent_auth.SIGNIN_CODE, recent_auth.PASSKEY_CODE),
        )

    def test_a_new_account(self):
        _, session = self.sign_up()
        self.assert_just_signed_in(session)

    def test_a_returning_person(self):
        self.sign_up()
        self.assert_just_signed_in(self.press().json())

    def test_the_time_is_when_apple_confirmed_not_when_the_account_was_made(self):
        token = self.press().json()["signup_token"]
        key = apple_signin._SIGNUP_PREFIX + token
        held = json.loads(crypto.decrypt(apple_signin.throttle_cache(breaker=False).get(key)))
        held["vouched_at"] -= 400
        apple_signin.throttle_cache(breaker=False).set(key, crypto.encrypt(json.dumps(held)), 60)

        session = self.create(token).json()

        self.assertEqual(
            AccessToken(session["access"])[recent_auth.AUTH_TIME_CLAIM], held["vouched_at"]
        )
        self.assertEqual(self.make_key(session["access"]).status_code, 403)
        self.assertEqual(
            int(AppSession.objects.get().ts_authenticated_at.timestamp()), held["vouched_at"]
        )


class AppleRevocationTests(_Base):
    """The end of the grant at Apple is kept until Apple has taken it."""

    def delete(self, user):
        with self.captureOnCommitCallbacks(execute=True):
            delete_account(user)

    def retry(self, later=timedelta(days=2)):
        return apple_signin.retry_revocations(now=timezone.now() + later)

    def delete_while_apple_is_down(self):
        user, _ = self.sign_up()
        self.apple.down = True
        with self.assertLogs("origin.services.apple_signin", "WARNING"):
            self.delete(user)
        self.apple.down = False
        return AppleRevocation.objects.get()

    def test_a_grant_apple_took_leaves_nothing_behind(self):
        user, _ = self.sign_up()
        self.delete(user)
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", APP)])
        self.assertFalse(AppleRevocation.objects.exists())

    def test_a_failed_one_is_kept_encrypted_and_tried_again(self):
        row = self.delete_while_apple_is_down()
        self.assertEqual((row.attempts, row.client_id), (1, APP))
        self.assertNotIn("apple-refresh-1", row.refresh_token_encrypted)
        self.assertGreater(row.ts_next_attempt_at, timezone.now())

        self.assertEqual(self.retry(), 1)

        self.assertEqual(self.apple.revoked, [("apple-refresh-1", APP)])
        self.assertFalse(AppleRevocation.objects.exists())

    def test_it_is_not_tried_before_it_is_due(self):
        self.delete_while_apple_is_down()
        self.assertEqual(self.retry(later=timedelta(0)), 0)
        self.assertEqual(self.apple.revoked, [])

    def test_the_pause_grows_and_ends_at_a_day(self):
        self.delete_while_apple_is_down()
        self.apple.down = True
        pauses, now = [], timezone.now()
        for _ in range(8):
            now = AppleRevocation.objects.get().ts_next_attempt_at
            with self.assertLogs("origin.services.apple_signin", "WARNING"):
                apple_signin.retry_revocations(now=now)
            pauses.append(AppleRevocation.objects.get().ts_next_attempt_at - now)
        self.assertEqual(pauses, sorted(pauses))
        self.assertEqual(pauses[-1], timedelta(days=1))

    def test_one_that_waited_more_than_a_day_is_an_error(self):
        self.delete_while_apple_is_down()
        self.apple.down = True
        with self.assertLogs("origin.services.apple_signin", "ERROR") as logs:
            self.retry()
        self.assertIn("overdue", "".join(logs.output))
        self.assertNotIn("apple-refresh-1", "".join(logs.output))

    def test_a_restart_before_the_first_try_loses_nothing(self):
        user, _ = self.sign_up()
        with patch("origin.services.apple_signin._spawn", lambda fn: None):
            self.delete(user)

        self.assertEqual(self.retry(later=timedelta(minutes=1)), 1)

        self.assertEqual(self.apple.revoked, [("apple-refresh-1", APP)])

    def test_a_deletion_that_is_undone_asks_apple_nothing(self):
        user, _ = self.sign_up()
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                apple_signin.revoke_for_deletion(user)
                transaction.set_rollback(True)
        self.assertFalse(AppleRevocation.objects.exists())
        self.assertEqual(self.apple.revoked, [])

    def test_two_runs_do_not_send_the_same_one(self):
        row = self.delete_while_apple_is_down()
        later = timezone.now() + timedelta(days=2)
        self.assertTrue(apple_signin._claim(row, now=later))
        self.assertEqual(apple_signin.retry_revocations(now=later), 0)
        self.assertEqual(self.apple.revoked, [])

    def test_without_the_key_nothing_is_counted_or_lost(self):
        self.delete_while_apple_is_down()
        with patch.dict(os.environ, {"APPLE_SIGNIN_KEY": ""}):
            with self.assertLogs("origin.services.apple_signin", "ERROR"):
                self.assertEqual(self.retry(), 0)
        self.assertEqual(AppleRevocation.objects.get().attempts, 1)

    def test_one_that_cannot_be_read_is_kept_and_does_not_stop_the_others(self):
        self.delete_while_apple_is_down()
        AppleRevocation.objects.create(
            refresh_token_encrypted="not-a-token",
            client_id=APP,
            ts_next_attempt_at=timezone.now(),
        )
        with self.assertLogs("origin.services.apple_signin", "ERROR") as logs:
            self.retry()
        self.assertIn("unreadable", "".join(logs.output))
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", APP)])
        self.assertEqual(AppleRevocation.objects.get().refresh_token_encrypted, "not-a-token")

    def test_the_schedule_cron_tries_them(self):
        self.delete_while_apple_is_down()
        AppleRevocation.objects.update(ts_next_attempt_at=timezone.now())
        call_command("schedule_tick", stdout=io.StringIO())
        self.assertEqual(self.apple.revoked, [("apple-refresh-1", APP)])
        self.assertFalse(AppleRevocation.objects.exists())

    def test_a_dry_run_tries_nothing(self):
        self.delete_while_apple_is_down()
        AppleRevocation.objects.update(ts_next_attempt_at=timezone.now())
        call_command("schedule_tick", "--dry-run", stdout=io.StringIO())
        self.assertEqual(self.apple.revoked, [])


def _jwk(key, kid):
    return {
        **jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True),
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
    }


class AppleKeyTests(_Base):
    """Apple's keys are read for real here, from what `self.published` holds."""

    real_keys = True

    def setUp(self):
        super().setUp()
        self.published = json.dumps({"keys": [_jwk(APPLE_RSA, "apple-1")]}).encode()
        self.fetches = 0
        self.later = 0.0
        real_monotonic = time.monotonic
        for target, fake in (
            ("urllib.request.OpenerDirector.open", self.open_keys),
            ("time.monotonic", lambda: real_monotonic() + self.later),
            ("origin.services.apple_signin._keys", apple_signin._new_keys()),
        ):
            patcher = patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def open_keys(self, request, *args, **kwargs):
        self.fetches += 1
        if isinstance(self.published, Exception):
            raise self.published
        return io.BytesIO(self.published)

    def test_a_published_key_signs_in_and_is_not_fetched_each_time(self):
        for _ in range(3):
            self.assertEqual(self.press().status_code, 200)
        self.assertEqual(self.fetches, 1)

    def test_a_key_apple_no_longer_publishes_stops_working_within_the_hour(self):
        self.assertEqual(self.press().status_code, 200)
        self.published = json.dumps({"keys": [_jwk(OTHER_RSA, "apple-2")]}).encode()
        self.later = 3601.0
        with self.assertLogs("origin.views.common.app_apple_views", "WARNING"):
            response = self.press()
        self.assertEqual(response.status_code, 400, response.content)

    def test_a_key_that_was_never_published_is_a_refused_token(self):
        self.published = json.dumps({"keys": [_jwk(OTHER_RSA, "apple-2")]}).encode()
        with self.assertLogs("origin.views.common.app_apple_views", "WARNING"):
            self.assertEqual(self.press().json(), {"error": "invalid_grant"})

    def test_a_garbled_answer_is_apples_trouble_not_a_bad_token(self):
        for answer in (
            b"<html>error</html>",
            b"\xff\xfe",
            b"[]",
            b"{}",
            b'{"keys": []}',
            b'{"keys": "soon"}',
            b'{"keys": [{"kty": "none"}]}',
            ConnectionResetError("reset"),
        ):
            with self.subTest(answer=answer):
                self.published = answer
                with patch("origin.services.apple_signin._keys", apple_signin._new_keys()):
                    response = self.press()
                self.assertEqual(
                    (response.status_code, response.json()),
                    (503, {"error": "apple_unavailable"}),
                )


class AppleGarbledTokenAnswerTests(_Base):
    def answered(self, answer):
        with patch("origin.services.apple_signin.requests.post", lambda *a, **k: answer):
            return self.press()

    def test_an_answer_that_is_not_what_apple_sends_is_503(self):
        class NotJson(_Answer):
            def json(self):
                raise ValueError("not json")

        complete = {"access_token": "a", "refresh_token": "r", "id_token": "junk"}
        for answer in (
            NotJson(200),
            _Answer(200, ["a"]),
            _Answer(200, {}),
            _Answer(200, complete),
            _Answer(200, {**complete, "id_token": 7}),
            _Answer(502, ["a"]),
            _Answer(400, {"error": ["invalid_grant"]}),
        ):
            with self.subTest(answer=(answer.status_code, answer.body)):
                response = self.answered(answer)
                self.assertEqual(
                    (response.status_code, response.json()),
                    (503, {"error": "apple_unavailable"}),
                )

    def test_a_key_of_ours_that_cannot_sign_is_503_too(self):
        with patch.dict(os.environ, {"APPLE_SIGNIN_KEY": "not a key"}):
            with self.assertLogs("origin.services.apple_signin", "WARNING"):
                response = self.press()
        self.assertEqual(response.status_code, 503)
