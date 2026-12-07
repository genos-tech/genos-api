"""A password reset pauses the passkeys added in the previous 7 days, until their owner confirms
them with the new password (MIP-3018)."""

import hashlib
from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from webauthn.helpers import base64url_to_bytes

from origin.models.common.passkey_models import UserPasskey
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.services import passkey_register, passkeys, recent_auth
from origin.tests.passkey_soft_authenticator import SoftAuthenticator
from origin.tests.test_passkey_signin import (
    CONFIRM as CONFIRM_PASSKEY,
)
from origin.tests.test_passkey_signin import (
    PASSWORD,
    REAUTH_OPTIONS,
    PasskeySigninBase,
)

NEW_PASSWORD = "a-brand-new-password-42"
RAW_TOKEN = "reset-token-under-test"
LIST = "/api/v2/user/passkeys/"


def confirm_url(passkey) -> str:
    return f"/api/v2/user/passkeys/{passkey.pk}/confirm/"


class ResetReviewBase(PasskeySigninBase):
    recent_auth_gate = True  # BaseAPITestCase switches the password gate off otherwise

    def setUp(self):
        super().setUp()
        # `self.device` (from the base) is the recent one; `self.old_device` predates the window.
        self.recent = UserPasskey.objects.get(credential_id=self.device.credential_id)
        self.old_device = self.add_passkey(self.user)
        self.old = self.created(self.old_device, days_ago=8)
        self.theirs = UserPasskey.objects.get(credential_id=self.device2.credential_id)

    def created(self, device, *, days_ago) -> UserPasskey:
        rows = UserPasskey.objects.filter(credential_id=device.credential_id)
        rows.update(ts_created_at=timezone.now() - timedelta(days=days_ago))
        return rows.get()

    def reset(self, password=NEW_PASSWORD, token=RAW_TOKEN):
        self.user.password_reset_token_hash = hashlib.sha256(RAW_TOKEN.encode()).hexdigest()
        self.user.password_reset_token_expires_at = timezone.now() + timedelta(minutes=30)
        self.user.save(
            update_fields=["password_reset_token_hash", "password_reset_token_expires_at"]
        )
        self.client.credentials()
        res = self.client.post(
            reverse("password_reset_confirm"),
            {"token": token, "new_password": password},
            format="json",
        )
        self.user.refresh_from_db()
        return res

    def sign_in_again(self, password=NEW_PASSWORD):
        res = self.client.post(
            reverse("token_obtain_pair"),
            {"email": self.user.email, "password": password},
            format="json",
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.json()['access']}")

    def password_token(self, password=NEW_PASSWORD) -> str:
        res = self.client.post(
            "/api/v2/user/confirm-password/", {"password": password}, format="json"
        )
        return res.json().get("recent_auth_token", "")

    def confirm(self, passkey, **body):
        return self.client.post(confirm_url(passkey), body, format="json")

    def state(self, passkey):
        passkey.refresh_from_db()
        return passkey.suspended_reason if passkey.is_suspended else None

    def events(self, action):
        return SecurityEvent.objects.filter(action=action)


class TestPause(ResetReviewBase):
    def test_pauses_the_recent_passkeys_and_only_those(self):
        self.assertEqual(self.reset().status_code, 200)
        self.assertEqual(self.state(self.recent), "reset_review")
        self.assertIsNone(self.state(self.old))
        self.assertIsNone(self.state(self.theirs))

    def test_the_window_is_seven_days(self):
        self.created(self.device, days_ago=6.99)
        self.created(self.old_device, days_ago=7.01)
        self.reset()
        self.assertEqual(self.state(self.recent), "reset_review")
        self.assertIsNone(self.state(self.old))

    def test_one_event_per_paused_passkey(self):
        second = UserPasskey.objects.get(credential_id=self.add_passkey(self.user).credential_id)
        self.reset()
        events = self.events(SecurityAction.PASSKEY_SUSPENDED)
        self.assertEqual(
            sorted(e.target_id for e in events), sorted([str(self.recent.pk), str(second.pk)])
        )
        for event in events:
            self.assertEqual(event.actor_id, self.user.pk)
            self.assertEqual(
                event.metadata,
                {"passkey_id": event.target_id, "reason": "reset_review", "paused": True},
            )

    def test_a_repeated_reset_changes_and_records_nothing_more(self):
        self.reset()
        self.recent.refresh_from_db()
        first_paused_at = self.recent.suspended_at
        self.assertEqual(self.reset(password="another-new-password-43").status_code, 200)
        self.recent.refresh_from_db()
        self.assertEqual(self.recent.suspended_at, first_paused_at)
        self.assertEqual(self.events(SecurityAction.PASSKEY_SUSPENDED).count(), 1)

    def test_a_passkey_paused_for_another_reason_keeps_it(self):
        UserPasskey.objects.filter(pk=self.recent.pk).update(
            suspended_at=timezone.now(), suspended_reason="counter"
        )
        self.reset()
        self.assertEqual(self.state(self.recent), "counter")

    def test_a_refused_reset_pauses_nothing(self):
        self.assertEqual(self.reset(token="not-the-token").status_code, 400)
        self.assertEqual(self.reset(password="short").status_code, 400)
        self.assertIsNone(self.state(self.recent))

    def test_all_or_nothing_with_the_new_password(self):
        with mock.patch(
            "origin.views.common.auth_views.signin_backoff.clear", side_effect=RuntimeError
        ):
            with self.assertRaises(RuntimeError):
                self.reset()
        self.assertIsNone(self.state(self.recent))

    @override_settings(PASSKEYS_ENABLED=False)
    def test_nothing_changes_while_the_switch_is_off(self):
        self.assertEqual(self.reset().status_code, 200)
        self.assertIsNone(self.state(self.recent))
        self.assertEqual(self.events(SecurityAction.PASSKEY_SUSPENDED).count(), 0)


class TestPausedCannotBeUsed(ResetReviewBase):
    def test_cannot_sign_in_and_the_old_one_still_can(self):
        self.reset()
        res = self.signin()
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.json()["code"], "passkey_not_accepted")
        self.assertEqual(self.signin(make=self.old_device).status_code, 200)

    def test_cannot_be_the_second_step(self):
        self.turn_on_mfa(self.user)
        UserPasskey.objects.filter(pk=self.old.pk).delete()
        self.reset()
        self.client.credentials()
        res = self.client.post(
            reverse("token_obtain_pair"),
            {"email": self.user.email, "password": NEW_PASSWORD},
            format="json",
        )
        self.assertEqual(res.json()["methods"], ["totp"])

    def test_cannot_confirm_its_owner(self):
        self.reset()
        self.sign_in_again()
        cid, challenge, data = self.begin(REAUTH_OPTIONS)
        self.assertEqual(len(data["publicKey"]["allowCredentials"]), 1)  # the old one
        res = self.client.post(
            CONFIRM_PASSKEY,
            {"challenge_id": cid, "credential": self.device.assert_(challenge)},
            format="json",
        )
        self.assertEqual(res.status_code, 401)

    def test_the_list_says_why(self):
        self.reset()
        self.sign_in_again()
        rows = {row["id"]: row for row in self.client.get(LIST).json()}
        self.assertEqual(rows[str(self.recent.pk)]["suspended_reason"], "reset_review")
        self.assertTrue(rows[str(self.recent.pk)]["suspended"])
        self.assertIsNone(rows[str(self.old.pk)]["suspended_reason"])


class TestConfirm(ResetReviewBase):
    def setUp(self):
        super().setUp()
        self.reset()
        self.sign_in_again()

    def test_the_new_password_re_enables_it(self):
        res = self.confirm(self.recent, recent_auth_token=self.password_token())
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(res.json()["suspended"])
        self.assertIsNone(res.json()["suspended_reason"])
        self.assertIsNone(self.state(self.recent))
        event = self.events(SecurityAction.PASSKEY_RESUMED).get()
        self.assertEqual(event.target_id, str(self.recent.pk))
        self.assertEqual(event.actor_id, self.user.pk)
        self.client.credentials()
        self.assertEqual(self.signin().status_code, 200)

    def test_a_repeated_confirm_records_nothing_more(self):
        token = self.password_token()
        self.confirm(self.recent, recent_auth_token=token)
        self.assertEqual(self.confirm(self.recent, recent_auth_token=token).status_code, 200)
        self.assertEqual(self.events(SecurityAction.PASSKEY_RESUMED).count(), 1)

    def assertStillPaused(self, res, status_code=403):
        self.assertEqual(res.status_code, status_code, res.content)
        self.assertEqual(self.state(self.recent), "reset_review")
        self.assertEqual(self.events(SecurityAction.PASSKEY_RESUMED).count(), 0)

    def test_without_the_password_it_stays_paused(self):
        self.assertEqual(self.password_token(PASSWORD), "")  # the old password
        for body in ({}, {"recent_auth_token": "junk"}, {"password": NEW_PASSWORD}):
            res = self.confirm(self.recent, **body)
            self.assertStillPaused(res)
            self.assertEqual(res.json()["code"], "recent_auth_required")

    def test_a_token_earned_with_a_passkey_is_not_enough(self):
        cid, challenge, _ = self.begin(REAUTH_OPTIONS)
        token = self.client.post(
            CONFIRM_PASSKEY,
            {"challenge_id": cid, "credential": self.old_device.assert_(challenge)},
            format="json",
        ).json()["recent_auth_token"]
        self.assertTrue(recent_auth.is_valid(self.user, token))
        self.assertStillPaused(self.confirm(self.recent, recent_auth_token=token))

    def test_a_token_from_before_the_reset_is_not_enough(self):
        token = recent_auth.issue(self.user, by=recent_auth.BY_PASSWORD)
        self.reset(password="another-new-password-43")
        self.sign_in_again("another-new-password-43")
        self.assertStillPaused(self.confirm(self.recent, recent_auth_token=token))

    def test_another_persons_passkey_is_a_404(self):
        UserPasskey.objects.filter(pk=self.theirs.pk).update(
            suspended_at=timezone.now(), suspended_reason=passkeys.RESET_REVIEW
        )
        res = self.confirm(self.theirs, recent_auth_token=self.password_token())
        self.assertEqual(res.status_code, 404)
        self.assertEqual(self.state(self.theirs), "reset_review")

    def test_only_a_reset_pause_can_be_confirmed(self):
        UserPasskey.objects.filter(pk=self.recent.pk).update(suspended_reason="counter")
        res = self.confirm(self.recent, recent_auth_token=self.password_token())
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "passkey_not_confirmable")
        self.assertEqual(self.state(self.recent), "counter")

    def test_stays_paused_when_the_event_cannot_be_written(self):
        token = self.password_token()
        with mock.patch(
            "origin.views.common.passkey_views.record_security_event", return_value=None
        ):
            res = self.confirm(self.recent, recent_auth_token=token)
        self.assertStillPaused(res, 503)

    @override_settings(PASSKEYS_ENABLED=False)
    def test_switch_off_answers_404(self):
        self.assertEqual(self.confirm(self.recent).status_code, 404)


class TestRegistrationAcrossAReset(ResetReviewBase):
    def test_a_request_authenticated_before_the_reset_saves_nothing(self):
        stale = type(self.user).objects.get(pk=self.user.pk)  # as `request.user` was loaded
        challenge_id, options = passkey_register.begin(stale)
        self.reset()
        count = UserPasskey.objects.filter(user=self.user).count()
        with self.assertRaises(passkey_register.PasskeyError):
            passkey_register.finish(
                stale,
                challenge_id=challenge_id,
                credential=SoftAuthenticator().register(base64url_to_bytes(options["challenge"])),
                label=None,
                user_agent="",
            )
        self.assertEqual(UserPasskey.objects.filter(user=self.user).count(), count)
