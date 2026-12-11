"""Registering a passkey (MIP-2980). Real WebAuthn verification against a software authenticator."""

import time
from unittest import mock

from django.core import mail
from django.core.cache import caches
from django.test import override_settings
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.common.passkey_models import UserPasskey, WebAuthnUserHandle
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.services import passkey_challenges, recent_auth
from origin.services.throttles import CacheDown
from origin.tests.passkey_soft_authenticator import SoftAuthenticator
from origin.tests.test_base import BaseAPITestCase

OPTIONS = "/api/v2/user/passkeys/register/options/"
VERIFY = "/api/v2/user/passkeys/register/verify/"
IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
)


@override_settings(PASSKEYS_ENABLED=True, FRONTEND_BASE_URL="http://localhost:3000")
class PasskeyRegisterBase(BaseAPITestCase):
    recent_auth_gate = True

    def setUp(self):
        super().setUp()
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)
        self.authenticate()
        self.token = recent_auth.issue(self.user, by=recent_auth.BY_PASSWORD)
        self.device = SoftAuthenticator()

    def options(self, token=None, **kw):
        return self.client.post(
            OPTIONS, {"recent_auth_token": token or self.token}, format="json", **kw
        )

    def begin(self):
        res = self.options()
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        challenge = passkey_challenges_peek(body["publicKey"]["challenge"])
        return body["challenge_id"], challenge

    def verify(self, challenge_id, credential, **extra):
        body = {"challenge_id": challenge_id, "credential": credential, **extra}
        return self.client.post(VERIFY, body, format="json", HTTP_USER_AGENT=IPHONE)

    def register_ok(self, device=None):
        device = device or self.device
        cid, challenge = self.begin()
        return self.verify(cid, device.register(challenge))


def passkey_challenges_peek(b64url: str) -> bytes:
    from webauthn.helpers import base64url_to_bytes

    return base64url_to_bytes(b64url)


class TestSwitch(PasskeyRegisterBase):
    @override_settings(PASSKEYS_ENABLED=False)
    def test_off_answers_404_everywhere_even_signed_out(self):
        self.assertEqual(self.options().status_code, 404)
        self.assertEqual(self.client.post(VERIFY, {}, format="json").status_code, 404)
        self.unauthenticate()
        self.assertEqual(self.options().status_code, 404)
        self.assertEqual(self.client.post(VERIFY, {}, format="json").status_code, 404)

    def test_on_needs_a_session(self):
        self.unauthenticate()
        self.assertEqual(self.options().status_code, 401)

    def test_api_keys_cannot_register(self):
        from origin.views.common.passkey_views import PasskeyView

        self.assertEqual(
            [c.__name__ for c in PasskeyView.authentication_classes], ["SessionJWTAuthentication"]
        )


class TestOptions(PasskeyRegisterBase):
    def test_needs_the_recent_password_token(self):
        res = self.client.post(OPTIONS, {}, format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["code"], "recent_auth_required")
        res = self.client.post(OPTIONS, {"recent_auth_token": "junk"}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_a_token_of_another_person_is_refused(self):
        res = self.options(token=recent_auth.issue(self.user2, by=recent_auth.BY_PASSWORD))
        self.assertEqual(res.status_code, 403)

    def test_options_shape(self):
        body = self.options().json()
        pk = body["publicKey"]
        self.assertEqual(pk["rp"], {"id": "localhost", "name": "Genos"})
        self.assertEqual(pk["user"]["name"], "test@example.com")
        self.assertEqual(pk["user"]["displayName"], "testuser")
        self.assertEqual(pk["attestation"], "none")
        sel = pk["authenticatorSelection"]
        self.assertEqual(sel["residentKey"], "required")
        self.assertEqual(sel["userVerification"], "required")
        self.assertEqual({a["alg"] for a in pk["pubKeyCredParams"]}, {-7, -8, -257})
        self.assertEqual(pk["timeout"], 300000)

    def test_user_handle_is_random_stable_and_not_the_uuid_or_email(self):
        first = self.options().json()["publicKey"]["user"]["id"]
        second = self.options().json()["publicKey"]["user"]["id"]
        self.assertEqual(first, second)
        self.assertNotIn(str(self.user.pk).replace("-", ""), first)
        self.assertEqual(WebAuthnUserHandle.objects.filter(user=self.user).count(), 1)
        self.assertEqual(len(bytes(WebAuthnUserHandle.objects.get(user=self.user).handle)), 32)
        self.authenticate(self.user2)
        other = self.client.post(
            OPTIONS,
            {"recent_auth_token": recent_auth.issue(self.user2, by=recent_auth.BY_PASSWORD)},
            format="json",
        ).json()["publicKey"]["user"]["id"]
        self.assertNotEqual(first, other)

    def test_existing_passkeys_are_excluded(self):
        self.assertEqual(self.register_ok().status_code, 201)
        exclude = self.options().json()["publicKey"]["excludeCredentials"]
        self.assertEqual(len(exclude), 1)

    def test_each_challenge_is_fresh(self):
        a = self.options().json()
        b = self.options().json()
        self.assertNotEqual(a["publicKey"]["challenge"], b["publicKey"]["challenge"])
        self.assertNotEqual(a["challenge_id"], b["challenge_id"])

    def test_limit_refused_at_options(self):
        for i in range(20):
            UserPasskey.objects.create(
                user=self.user, credential_id=f"c{i}".encode(), public_key=b"k", label="x"
            )
        res = self.options()
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "passkey_limit_reached")

    def test_cache_down_refuses(self):
        with mock.patch.object(passkey_challenges, "throttle_cache", side_effect=CacheDown):
            res = self.options()
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json()["code"], "passkey_unavailable")


class TestVerify(PasskeyRegisterBase):
    def test_registers_a_passkey(self):
        res = self.register_ok()
        self.assertEqual(res.status_code, 201, res.content)
        body = res.json()
        self.assertEqual(
            set(body),
            {"id", "label", "created_at", "last_used_at", "synced", "suspended"}
            | {"suspended_reason"},
        )
        self.assertEqual(body["label"], "iPhone · Safari")
        self.assertFalse(body["synced"])
        row = UserPasskey.objects.get(user=self.user)
        self.assertEqual(bytes(row.credential_id), self.device.credential_id)
        self.assertEqual(row.transports, ["internal", "hybrid"])
        self.assertEqual(row.sign_count, 0)

    def test_synced_flags_are_stored(self):
        device = SoftAuthenticator(backup_eligible=True, backup_state=True)
        res = self.register_ok(device)
        self.assertEqual(res.status_code, 201)
        row = UserPasskey.objects.get(user=self.user)
        self.assertTrue(row.backup_eligible)
        self.assertTrue(row.backup_state)
        self.assertTrue(res.json()["synced"])

    def test_label_given_by_the_person(self):
        cid, ch = self.begin()
        res = self.verify(cid, self.device.register(ch), label="  Work laptop ")
        self.assertEqual(res.json()["label"], "Work laptop")

    def test_bad_label_refused_and_challenge_kept_out_of_harm(self):
        cid, ch = self.begin()
        res = self.verify(cid, self.device.register(ch), label="x" * 65)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["code"], "invalid_label")
        self.assertEqual(UserPasskey.objects.count(), 0)

    def test_challenge_is_single_use(self):
        cid, ch = self.begin()
        cred = self.device.register(ch)
        self.assertEqual(self.verify(cid, cred).status_code, 201)
        again = self.verify(cid, cred)
        self.assertEqual(again.status_code, 400)
        self.assertEqual(again.json()["code"], "passkey_challenge_invalid")
        self.assertEqual(UserPasskey.objects.count(), 1)

    def test_challenge_of_another_person_refused(self):
        cid, ch = self.begin()
        cred = self.device.register(ch)
        self.authenticate(self.user2)
        res = self.verify(cid, cred)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["code"], "passkey_challenge_invalid")
        self.assertEqual(UserPasskey.objects.count(), 0)

    def test_challenge_of_another_purpose_refused(self):
        other = passkey_challenges.issue("signin")
        res = self.verify(other.challenge_id, self.device.register(other.challenge))
        self.assertEqual(res.json()["code"], "passkey_challenge_invalid")
        other = passkey_challenges.issue("reauth", self.user.pk)
        res = self.verify(other.challenge_id, self.device.register(other.challenge))
        self.assertEqual(res.json()["code"], "passkey_challenge_invalid")

    def test_wrong_challenge_bytes_refused(self):
        cid, _ = self.begin()
        res = self.verify(cid, self.device.register(b"\x01" * 32))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["code"], "passkey_registration_failed")

    def test_wrong_origin_refused(self):
        cid, ch = self.begin()
        res = self.verify(cid, self.device.register(ch, origin="https://evil.example"))
        self.assertEqual(res.json()["code"], "passkey_registration_failed")
        self.assertEqual(UserPasskey.objects.count(), 0)

    def test_wrong_rp_id_hash_refused(self):
        cid, ch = self.begin()
        res = self.verify(cid, self.device.register(ch, rp_id="evil.example"))
        self.assertEqual(res.json()["code"], "passkey_registration_failed")

    def test_user_verification_missing_refused(self):
        cid, ch = self.begin()
        res = self.verify(cid, self.device.register(ch, user_verified=False))
        self.assertEqual(res.json()["code"], "passkey_registration_failed")
        self.assertEqual(UserPasskey.objects.count(), 0)

    def test_duplicate_credential_refused_on_any_account(self):
        self.assertEqual(self.register_ok().status_code, 201)
        self.authenticate(self.user2)
        self.token = recent_auth.issue(self.user2, by=recent_auth.BY_PASSWORD)
        res = self.register_ok(self.device)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["code"], "passkey_registration_failed")
        self.assertEqual(UserPasskey.objects.filter(user=self.user2).count(), 0)

    def test_the_limit_holds_at_verify_too(self):
        cid, ch = self.begin()
        for i in range(20):
            UserPasskey.objects.create(
                user=self.user, credential_id=f"c{i}".encode(), public_key=b"k", label="x"
            )
        res = self.verify(cid, self.device.register(ch))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "passkey_limit_reached")

    def test_garbage_credentials_are_a_clean_400(self):
        cid, _ = self.begin()
        for bad in (None, "x", 5, [], {}, {"id": "a"}):
            cid, _ = self.begin()
            res = self.verify(cid, bad)
            self.assertEqual(res.status_code, 400, bad)
            self.assertEqual(res.json()["code"], "passkey_registration_failed")

    def test_unknown_transports_are_dropped(self):
        cid, ch = self.begin()
        cred = self.device.register(ch, transports=["internal", "evil", 5, "usb"])
        self.assertEqual(self.verify(cid, cred).status_code, 201)
        self.assertEqual(UserPasskey.objects.get().transports, ["internal", "usb"])

    def test_no_attestation_data_is_kept(self):
        self.register_ok()
        fields = {f.name for f in UserPasskey._meta.get_fields()}
        self.assertNotIn("attestation_object", fields)

    def test_security_event_has_the_row_id_only(self):
        res = self.register_ok()
        event = SecurityEvent.objects.get(action=SecurityAction.PASSKEY_ADDED)
        self.assertEqual(event.metadata, {"passkey_id": res.json()["id"]})
        text = str(event.metadata) + event.target_label
        self.assertNotIn("iPhone", text)

    def test_owner_email_on_add(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.register_ok()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["test@example.com"])
        self.assertIn("A passkey was added to your Genos account", mail.outbox[0].subject)
        self.assertIn("iPhone · Safari", mail.outbox[0].body)

    def test_refused_registration_sends_no_email(self):
        cid, ch = self.begin()
        with self.captureOnCommitCallbacks(execute=True):
            self.verify(cid, self.device.register(ch, origin="https://evil.example"))
        self.assertEqual(mail.outbox, [])

    def test_registration_logs_nothing(self):
        # Nothing about a credential (id, key, label) may reach a log line.
        with self.assertNoLogs("origin.services.passkey_register", level="DEBUG"):
            self.register_ok()


class TestRecentAuthGate(PasskeyRegisterBase):
    def test_password_account_without_token_refused_on_verify_path_only_via_options(self):
        # The gate sits on options; verify is bound to a challenge only options could issue.
        res = self.client.post(OPTIONS, {}, format="json")
        self.assertEqual(res.json()["code"], "recent_auth_required")

    def _no_password_user(self):
        self.user.set_unusable_password()
        self.user.save()

    def _auth_with_time(self, auth_time):
        refresh = RefreshToken.for_user(self.user)
        if auth_time is not None:
            refresh[recent_auth.AUTH_TIME_CLAIM] = auth_time
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")

    def test_no_password_account_with_fresh_signin_may_register(self):
        self._no_password_user()
        self._auth_with_time(int(time.time()) - 60)
        self.assertEqual(self.client.post(OPTIONS, {}, format="json").status_code, 200)

    def test_no_password_account_with_old_or_missing_signin_refused(self):
        self._no_password_user()
        for auth_time in (int(time.time()) - 601 - 5, None, int(time.time()) + 3600, "now", True):
            self._auth_with_time(auth_time)
            res = self.client.post(OPTIONS, {}, format="json")
            self.assertEqual(res.status_code, 403, auth_time)
            self.assertEqual(res.json()["code"], "recent_signin_required")

    def test_the_claim_survives_refresh_rotation_unchanged(self):
        from rest_framework_simplejwt.tokens import RefreshToken as RT

        old = RT.for_user(self.user)
        old[recent_auth.AUTH_TIME_CLAIM] = 1234567890
        rotated = RT(str(old))
        rotated.set_jti()
        self.assertEqual(rotated[recent_auth.AUTH_TIME_CLAIM], 1234567890)
        self.assertEqual(rotated.access_token[recent_auth.AUTH_TIME_CLAIM], 1234567890)

    def test_oauth_tokens_carry_auth_time(self):
        from rest_framework_simplejwt.tokens import AccessToken

        from origin.views.common.oauth_views import OAuthCallbackView

        before = int(time.time())
        access, _refresh = OAuthCallbackView._issue_jwt(self.user)
        claim = AccessToken(access)[recent_auth.AUTH_TIME_CLAIM]
        self.assertTrue(before <= claim <= int(time.time()))
