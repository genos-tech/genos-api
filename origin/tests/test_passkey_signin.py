"""Signing in, the second step and "Confirm it's you" with a passkey (MIP-2981).

Real WebAuthn verification against a software authenticator; nothing about the assertion is
mocked. The bypass tests of the plan (section 13) are named `test_bypass_*`.
"""

import hashlib
import secrets
from datetime import timedelta
from unittest import mock

import jwt
from django.core.cache import caches
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from webauthn.helpers import base64url_to_bytes

from origin.models.common.mfa_models import UserMFA
from origin.models.common.passkey_models import UserPasskey, WebAuthnUserHandle
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.services import crypto, passkey_challenges, recent_auth, totp
from origin.services.throttles import CacheDown
from origin.tests.passkey_soft_authenticator import SoftAuthenticator
from origin.tests.test_base import BaseAPITestCase

SIGNIN_OPTIONS = "/api/v2/user/signin/passkey/options/"
SIGNIN_VERIFY = "/api/v2/user/signin/passkey/verify/"
STEP_OPTIONS = "/api/v2/user/signin/mfa/passkey/options/"
STEP_VERIFY = "/api/v2/user/signin/mfa/passkey/"
REAUTH_OPTIONS = "/api/v2/user/passkeys/reauth/options/"
CONFIRM = "/api/v2/user/confirm-passkey/"
ALL_ROUTES = [
    SIGNIN_OPTIONS,
    SIGNIN_VERIFY,
    STEP_OPTIONS,
    STEP_VERIFY,
    REAUTH_OPTIONS,
    CONFIRM,
]
PASSWORD = "testpass123"


def _peek(b64url: str) -> bytes:
    return base64url_to_bytes(b64url)


@override_settings(PASSKEYS_ENABLED=True, FRONTEND_BASE_URL="http://localhost:3000")
class PasskeySigninBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)
        for user in (self.user, self.user2):
            user.is_email_verified = True
            user.save(update_fields=["is_email_verified"])
        self.device = self.add_passkey(self.user)
        self.device2 = self.add_passkey(self.user2)

    # -- fixtures ------------------------------------------------------------------------
    def add_passkey(self, user, device=None, **fields) -> SoftAuthenticator:
        device = device or SoftAuthenticator()
        handle, _ = WebAuthnUserHandle.objects.get_or_create(
            user=user, defaults={"handle": secrets.token_bytes(32)}
        )
        device.user_handle = bytes(handle.handle)
        UserPasskey.objects.create(
            user=user,
            credential_id=device.credential_id,
            public_key=device._cose_key(),
            label="Test device",
            **fields,
        )
        return device

    def turn_on_mfa(self, user):
        UserMFA.objects.create(
            user=user,
            secret_encrypted=crypto.encrypt(totp.generate_secret()),
            confirmed_at=timezone.now(),
        )

    # -- ceremonies ----------------------------------------------------------------------
    def begin(self, url, **body):
        res = self.client.post(url, body, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        return data["challenge_id"], _peek(data["publicKey"]["challenge"]), data

    def signin(self, make=None, challenge_id=None, **assert_kw):
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        credential = (make or self.device).assert_(challenge, **assert_kw)
        return self.client.post(
            SIGNIN_VERIFY,
            {"challenge_id": challenge_id or cid, "credential": credential},
            format="json",
        )

    def pending(self, user=None):
        user = user or self.user
        password = PASSWORD if user == self.user else "otherpass123"
        res = self.client.post(
            reverse("token_obtain_pair"), {"email": user.email, "password": password}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def step(self, token, device=None, **assert_kw):
        cid, challenge, _ = self.begin(STEP_OPTIONS, mfa_token=token)
        credential = (device or self.device).assert_(challenge, **assert_kw)
        return self.client.post(
            STEP_VERIFY,
            {"mfa_token": token, "challenge_id": cid, "credential": credential},
            format="json",
        )


class TestSwitch(PasskeySigninBase):
    @override_settings(PASSKEYS_ENABLED=False)
    def test_bypass_switch_off_answers_404_on_every_route(self):
        for url in ALL_ROUTES:
            self.assertEqual(self.client.post(url, {}, format="json").status_code, 404, url)
        self.authenticate()
        for url in ALL_ROUTES:
            self.assertEqual(self.client.post(url, {}, format="json").status_code, 404, url)

    @override_settings(PASSKEYS_ENABLED=False)
    def test_switch_off_leaves_the_signin_answer_without_a_passkey_method(self):
        self.turn_on_mfa(self.user)
        self.assertEqual(self.pending()["methods"], ["totp"])


class TestSigninOptions(PasskeySigninBase):
    def test_options_take_no_account_and_list_no_credentials(self):
        res = self.client.post(SIGNIN_OPTIONS, {"email": "test@example.com"}, format="json")
        self.assertEqual(res.status_code, 200)
        key = res.json()["publicKey"]
        self.assertEqual(key["rpId"], "localhost")
        self.assertEqual(key["userVerification"], "required")
        self.assertEqual(key.get("allowCredentials", []), [])
        self.assertEqual(res["Cache-Control"], "no-store")

    def test_the_same_answer_shape_whoever_asks(self):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer junk")  # no token is read here
        self.assertEqual(self.client.post(SIGNIN_OPTIONS, {}, format="json").status_code, 200)

    def test_cache_down_refuses(self):
        with mock.patch.object(passkey_challenges, "throttle_cache", side_effect=CacheDown):
            res = self.client.post(SIGNIN_OPTIONS, {}, format="json")
        self.assertEqual(res.status_code, 503)


class TestSignin(PasskeySigninBase):
    def test_signs_in_with_the_same_body_and_cookie_as_a_password(self):
        passkey_res = self.signin()
        self.assertEqual(passkey_res.status_code, 200, passkey_res.content)
        password_res = self.client.post(
            reverse("token_obtain_pair"),
            {"email": "other@example.com", "password": "otherpass123"},
            format="json",
        )
        self.assertEqual(set(passkey_res.json()), set(password_res.json()))
        self.assertEqual(passkey_res.json()["user_id"], str(self.user.pk))
        self.assertEqual(set(passkey_res.cookies), set(password_res.cookies))
        claims = jwt.decode(passkey_res.json()["access"], options={"verify_signature": False})
        self.assertIn("fam", claims)

    def test_records_the_event_and_the_use(self):
        self.signin()
        event = SecurityEvent.objects.get(action=SecurityAction.SIGNIN_SUCCEEDED)
        self.assertEqual(event.metadata["method"], "passkey")
        self.assertIsNotNone(UserPasskey.objects.get(user=self.user).last_used_at)

    def test_bypass_a_passkey_sign_in_never_answers_mfa_required(self):
        self.turn_on_mfa(self.user)
        res = self.signin()
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("mfa_required", res.json())
        self.assertIn("access", res.json())

    def test_bypass_a_password_change_ends_a_passkey_session(self):
        access = self.signin().json()["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(self.client.get("/api/v2/user/passkeys/").status_code, 200)
        self.user.set_password("a-brand-new-password-42")
        self.user.save()
        self.assertEqual(self.client.get("/api/v2/user/passkeys/").status_code, 401)

    def _all_refusals_alike(self, results):
        bodies = {(r.status_code, tuple(sorted(r.json().items()))) for r in results}
        self.assertEqual(len(bodies), 1, bodies)
        status_code, items = next(iter(bodies))
        self.assertEqual(status_code, 401)
        self.assertEqual(dict(items)["code"], "passkey_not_accepted")
        for r in results:
            self.assertEqual(len(r.cookies), 0)
            self.assertNotIn("access", r.json())

    def test_bypass_every_failure_is_the_same_answer(self):
        results = []
        results.append(self.signin(make=SoftAuthenticator()))  # unknown credential
        stranger = SoftAuthenticator(credential_id=self.device.credential_id)
        results.append(self.signin(make=stranger))  # known id, wrong key
        results.append(self.signin(origin="https://evil.example"))  # wrong origin
        results.append(self.signin(rp_id="evil.example"))  # wrong RP ID hash
        results.append(self.signin(user_verified=False))  # no user verification
        results.append(self.signin(challenge_id="nope"))  # unknown challenge
        # replayed: the same challenge spent twice
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        credential = self.device.assert_(challenge)
        body = {"challenge_id": cid, "credential": credential}
        self.assertEqual(self.client.post(SIGNIN_VERIFY, body, format="json").status_code, 200)
        results.append(self.client.post(SIGNIN_VERIFY, body, format="json"))
        # expired: the entry is gone
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        passkey_challenges.consume(cid, "signin")
        results.append(
            self.client.post(
                SIGNIN_VERIFY,
                {"challenge_id": cid, "credential": self.device.assert_(challenge)},
                format="json",
            )
        )
        # a challenge issued for another ceremony
        issued = passkey_challenges.issue("reauth", self.user.pk)
        results.append(
            self.client.post(
                SIGNIN_VERIFY,
                {
                    "challenge_id": issued.challenge_id,
                    "credential": self.device.assert_(issued.challenge),
                },
                format="json",
            )
        )
        # a credential that is not an object
        cid, _, _ = self.begin(SIGNIN_OPTIONS)
        results.append(
            self.client.post(SIGNIN_VERIFY, {"challenge_id": cid, "credential": "x"}, format="json")
        )
        self._all_refusals_alike(results)

    def test_bypass_inactive_and_paused_passkeys_get_the_same_answer(self):
        results = []
        UserPasskey.objects.filter(user=self.user).update(suspended_at=timezone.now())
        results.append(self.signin())
        UserPasskey.objects.filter(user=self.user).update(suspended_at=None)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        results.append(self.signin())
        self._all_refusals_alike(results)

    def test_bypass_a_user_handle_of_another_person_is_refused(self):
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        res = self.client.post(
            SIGNIN_VERIFY,
            {
                "challenge_id": cid,
                "credential": self.device.assert_(challenge, user_handle=self.device2.user_handle),
            },
            format="json",
        )
        self._all_refusals_alike([res])

    def test_the_right_user_handle_is_accepted(self):
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        res = self.client.post(
            SIGNIN_VERIFY,
            {
                "challenge_id": cid,
                "credential": self.device.assert_(challenge, user_handle=self.device.user_handle),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)

    def test_failures_are_recorded_against_the_owner_with_the_reason(self):
        self.signin(origin="https://evil.example")
        event = SecurityEvent.objects.get(action=SecurityAction.SIGNIN_FAILED)
        self.assertEqual(event.metadata["method"], "passkey")
        self.assertEqual(event.metadata["reason"], "bad_assertion")
        self.assertEqual(str(event.target_id), str(self.user.pk))

    def test_cache_down_refuses(self):
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        with mock.patch.object(passkey_challenges, "throttle_cache", side_effect=CacheDown):
            res = self.client.post(
                SIGNIN_VERIFY,
                {"challenge_id": cid, "credential": self.device.assert_(challenge)},
                format="json",
            )
        self.assertEqual(res.status_code, 503)


class TestCounter(PasskeySigninBase):
    def row(self):
        return UserPasskey.objects.get(user=self.user)

    def test_zero_on_both_sides_is_allowed(self):
        self.assertEqual(self.signin(sign_count=0).status_code, 200)
        self.assertEqual(self.signin(sign_count=0).status_code, 200)

    def test_a_counter_that_goes_forward_is_stored(self):
        self.assertEqual(self.signin(sign_count=5).status_code, 200)
        self.assertEqual(self.row().sign_count, 5)
        self.assertEqual(self.signin(sign_count=6).status_code, 200)
        self.assertEqual(self.row().sign_count, 6)

    def _regress(self):
        self.assertEqual(self.signin(sign_count=9).status_code, 200)
        return self.signin(sign_count=9)

    @override_settings(CREDENTIAL_AUTOSUSPEND_MODE="enforce")
    def test_backwards_is_refused_and_pauses_the_passkey_in_enforce(self):
        res = self._regress()
        self.assertEqual(res.status_code, 401)
        self.assertTrue(self.row().is_suspended)
        self.assertEqual(self.row().suspended_reason, "counter")
        event = SecurityEvent.objects.get(action=SecurityAction.PASSKEY_SUSPENDED)
        self.assertTrue(event.metadata["paused"])
        # and a paused passkey cannot sign in, even with a good counter
        self.assertEqual(self.signin(sign_count=50).status_code, 401)

    @override_settings(CREDENTIAL_AUTOSUSPEND_MODE="shadow")
    def test_backwards_is_refused_but_only_recorded_in_shadow(self):
        self.assertEqual(self._regress().status_code, 401)
        self.assertFalse(self.row().is_suspended)
        event = SecurityEvent.objects.get(action=SecurityAction.PASSKEY_SUSPENDED)
        self.assertFalse(event.metadata["paused"])

    @override_settings(CREDENTIAL_AUTOSUSPEND_MODE="off")
    def test_backwards_is_refused_and_nothing_else_when_off(self):
        self.assertEqual(self._regress().status_code, 401)
        self.assertFalse(self.row().is_suspended)
        self.assertFalse(SecurityEvent.objects.filter(action=SecurityAction.PASSKEY_SUSPENDED))


class TestHardening(PasskeySigninBase):
    def test_a_counter_reported_as_zero_after_counting_is_refused(self):
        self.assertEqual(self.signin(sign_count=5).status_code, 200)
        self.assertEqual(self.signin(sign_count=0).status_code, 401)

    def test_a_malformed_response_is_a_refusal_not_a_crash(self):
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        credential = self.device.assert_(challenge)
        credential["response"] = ["x"]
        res = self.client.post(
            SIGNIN_VERIFY, {"challenge_id": cid, "credential": credential}, format="json"
        )
        self.assertEqual(res.status_code, 401)

    def test_an_unverified_email_account_cannot_sign_in_with_a_passkey(self):
        self.user.is_email_verified = False
        self.user.save(update_fields=["is_email_verified"])
        self.assertEqual(self.signin().status_code, 401)


class TestSecondStep(PasskeySigninBase):
    def setUp(self):
        super().setUp()
        self.turn_on_mfa(self.user)
        self.turn_on_mfa(self.user2)

    def test_methods_lists_the_passkey_only_when_there_is_one(self):
        self.assertEqual(self.pending()["methods"], ["totp", "passkey"])
        UserPasskey.objects.filter(user=self.user).delete()
        self.assertEqual(self.pending()["methods"], ["totp"])

    def test_a_paused_passkey_is_not_offered(self):
        UserPasskey.objects.filter(user=self.user).update(suspended_at=timezone.now())
        self.assertEqual(self.pending()["methods"], ["totp"])

    def test_a_passkey_passes_the_second_step(self):
        token = self.pending()["mfa_token"]
        res = self.step(token)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIn("access", res.json())
        event = SecurityEvent.objects.get(action=SecurityAction.SIGNIN_SUCCEEDED)
        self.assertEqual(event.metadata["second_factor"], "passkey")

    def test_the_options_list_only_that_persons_passkeys(self):
        token = self.pending()["mfa_token"]
        _, _, data = self.begin(STEP_OPTIONS, mfa_token=token)
        ids = [c["id"] for c in data["publicKey"]["allowCredentials"]]
        self.assertEqual([base64url_to_bytes(i) for i in ids], [self.device.credential_id])

    def test_the_options_need_the_pending_token(self):
        for token in ("", "junk", None):
            res = self.client.post(STEP_OPTIONS, {"mfa_token": token}, format="json")
            self.assertEqual(res.status_code, 401)
            self.assertEqual(res.json()["code"], "mfa_token_invalid")

    def test_bypass_a_passkey_of_another_person_cannot_pass_the_second_step(self):
        token = self.pending()["mfa_token"]  # the password step of the first person passed
        res = self.step(token, device=self.device2)
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.json()["code"], "passkey_not_accepted")
        self.assertNotIn("access", res.json())
        self.assertEqual(len(res.cookies), 0)

    def test_bypass_a_signin_challenge_cannot_be_spent_on_the_second_step(self):
        token = self.pending()["mfa_token"]
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        res = self.client.post(
            STEP_VERIFY,
            {
                "mfa_token": token,
                "challenge_id": cid,
                "credential": self.device.assert_(challenge),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 401)

    def test_bypass_the_pending_token_still_authenticates_nothing(self):
        token = self.pending()["mfa_token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(self.client.get("/api/v2/user/passkeys/").status_code, 401)

    def test_bypass_a_passkey_sign_in_is_not_the_password_step(self):
        # Nothing about the second-step endpoint works without the password step: no token, no go.
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        res = self.client.post(
            STEP_VERIFY,
            {"challenge_id": cid, "credential": self.device.assert_(challenge)},
            format="json",
        )
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.json()["code"], "mfa_token_invalid")

    def test_bypass_failures_count_toward_the_existing_lock(self):
        token = self.pending()["mfa_token"]
        for _ in range(5):
            self.assertEqual(self.step(token, device=self.device2).status_code, 401)
        row = UserMFA.objects.get(user=self.user)
        self.assertEqual(row.failed_attempts, 5)
        self.assertIsNotNone(row.locked_until)
        # locked: even the right passkey is not checked
        res = self.client.post(STEP_OPTIONS, {"mfa_token": token}, format="json")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.json()["code"], "mfa_locked")

    def test_a_wrong_code_and_a_wrong_passkey_share_one_count(self):
        token = self.pending()["mfa_token"]
        self.client.post(
            reverse("signin_mfa"), {"mfa_token": token, "code": "000000"}, format="json"
        )
        self.step(token, device=self.device2)
        self.assertEqual(UserMFA.objects.get(user=self.user).failed_attempts, 2)

    def test_a_right_passkey_clears_the_count(self):
        token = self.pending()["mfa_token"]
        self.step(token, device=self.device2)
        self.assertEqual(self.step(token).status_code, 200)
        self.assertEqual(UserMFA.objects.get(user=self.user).failed_attempts, 0)

    def test_a_password_change_kills_the_pending_token(self):
        token = self.pending()["mfa_token"]
        self.user.set_password("a-brand-new-password-42")
        self.user.save()
        res = self.client.post(STEP_OPTIONS, {"mfa_token": token}, format="json")
        self.assertEqual(res.status_code, 401)

    def test_no_passkey_means_a_plain_refusal(self):
        UserPasskey.objects.filter(user=self.user).delete()
        token = self.pending()["mfa_token"]
        res = self.client.post(STEP_OPTIONS, {"mfa_token": token}, format="json")
        self.assertEqual(res.status_code, 400)


class TestPasswordReset(PasskeySigninBase):
    def test_a_reset_keeps_passkeys_and_ends_the_old_sessions(self):
        # Older than the review window; a recent one is paused (test_passkey_reset_review).
        UserPasskey.objects.update(ts_created_at=timezone.now() - timedelta(days=30))
        access = self.signin().json()["access"]
        raw = "reset-token-under-test"
        self.user.password_reset_token_hash = hashlib.sha256(raw.encode()).hexdigest()
        self.user.password_reset_token_expires_at = timezone.now() + timedelta(hours=1)
        self.user.save(
            update_fields=["password_reset_token_hash", "password_reset_token_expires_at"]
        )
        res = self.client.post(
            reverse("password_reset_confirm"),
            {"token": raw, "new_password": "a-brand-new-password-42"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        # the passkey is still there and still signs in; the old session is dead
        self.assertEqual(UserPasskey.objects.filter(user=self.user).count(), 1)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(self.client.get("/api/v2/user/passkeys/").status_code, 401)
        self.client.credentials()
        self.assertEqual(self.signin().status_code, 200)


class TestConfirmPasskey(PasskeySigninBase):
    recent_auth_gate = True

    def setUp(self):
        super().setUp()
        self.authenticate()

    def confirm(self, device=None, **assert_kw):
        cid, challenge, _ = self.begin(REAUTH_OPTIONS)
        return self.client.post(
            CONFIRM,
            {
                "challenge_id": cid,
                "credential": (device or self.device).assert_(challenge, **assert_kw),
            },
            format="json",
        )

    def test_needs_a_session(self):
        self.unauthenticate()
        self.assertEqual(self.client.post(REAUTH_OPTIONS, {}, format="json").status_code, 401)
        self.assertEqual(self.client.post(CONFIRM, {}, format="json").status_code, 401)

    def test_issues_the_token_the_gate_accepts(self):
        res = self.confirm()
        self.assertEqual(res.status_code, 200, res.content)
        token = res.json()["recent_auth_token"]
        self.assertTrue(recent_auth.is_valid(self.user, token))
        self.assertEqual(res.json()["expires_in"], recent_auth.WINDOW_SECONDS)
        self.assertTrue(SecurityEvent.objects.filter(action=SecurityAction.PASSKEY_REAUTH))
        # a consumer of the token: creating an API key
        res = self.client.post(
            "/api/v2/user/api-keys/", {"name": "k", "recent_auth_token": token}, format="json"
        )
        self.assertNotEqual(res.status_code, 403, res.content)

    def test_bypass_the_token_dies_on_a_password_change(self):
        token = self.confirm().json()["recent_auth_token"]
        self.user.set_password("a-brand-new-password-42")
        self.user.save()
        self.assertFalse(recent_auth.is_valid(self.user, token))

    def test_bypass_a_passkey_of_another_person_does_not_confirm(self):
        res = self.confirm(device=self.device2)
        self.assertEqual(res.status_code, 401)
        self.assertNotIn("recent_auth_token", res.json())
        self.assertTrue(SecurityEvent.objects.filter(action=SecurityAction.RECENT_AUTH_FAILED))

    def test_bypass_a_signin_challenge_cannot_be_spent_here(self):
        cid, challenge, _ = self.begin(SIGNIN_OPTIONS)
        res = self.client.post(
            CONFIRM,
            {"challenge_id": cid, "credential": self.device.assert_(challenge)},
            format="json",
        )
        self.assertEqual(res.status_code, 401)

    def test_options_need_a_passkey(self):
        UserPasskey.objects.filter(user=self.user).delete()
        res = self.client.post(REAUTH_OPTIONS, {}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_options_list_only_the_callers_passkeys(self):
        _, _, data = self.begin(REAUTH_OPTIONS)
        ids = [base64url_to_bytes(c["id"]) for c in data["publicKey"]["allowCredentials"]]
        self.assertEqual(ids, [self.device.credential_id])
