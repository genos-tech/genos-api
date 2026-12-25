"""Ending other sessions at once, and the mail on a two-factor change (MIP-3093)."""

import re
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from origin.models.common.user_models import CustomUser
from origin.services import credential_alert, session_tokens
from origin.tests.test_mfa import PASSWORD, MfaBase
from origin.tests.test_passkey_manage import PasskeyManageBase, detail

# Any signed-in endpoint will do: this one is cheap and has no side effect.
PROBE = "/api/v2/user/mfa/"


class Device:
    """One signed-in device: its access token and its refresh cookie value."""

    def __init__(self, case, user=None):
        self.case = case
        refresh = session_tokens.SessionRefreshToken.for_user(user or case.user)
        self.refresh = str(refresh)
        self.access = str(refresh.access_token)

    def status(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.access}")
        return client.get(PROBE).status_code

    def renew(self):
        client = APIClient()
        client.cookies["refresh"] = self.refresh
        res = client.post(reverse("token_refresh"))
        if res.status_code == 200:
            self.access = res.json()["access"]
            self.refresh = res.cookies["refresh"].value
        return res.status_code

    def sign_out(self):
        client = APIClient()
        client.cookies["refresh"] = self.refresh
        return client.post(reverse("signout")).status_code

    def act(self):
        self.case.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.access}")


class SessionTokenTests(PasskeyManageBase):
    def test_a_new_token_carries_the_version_and_a_family(self):
        token = AccessToken(Device(self).access)
        self.assertEqual(token["tv"], 0)
        self.assertTrue(token["fam"])

    def test_a_token_from_before_the_version_still_works(self):
        old = RefreshToken.for_user(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {old.access_token}")
        self.assertEqual(self.client.get(PROBE).status_code, 200)

    def test_a_token_from_before_the_version_ends_with_the_first_bump(self):
        old = RefreshToken.for_user(self.user)
        session_tokens.end_other_sessions(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {old.access_token}")
        self.assertEqual(self.client.get(PROBE).status_code, 401)

    def test_a_sign_in_after_a_bump_works(self):
        session_tokens.end_other_sessions(self.user)
        self.user.refresh_from_db()
        device = Device(self)
        self.assertEqual(device.status(), 200)
        self.assertEqual(device.renew(), 200)
        self.assertEqual(device.status(), 200)

    def test_a_save_of_an_older_copy_keeps_the_raised_version(self):
        stale = CustomUser.objects.get(pk=self.user.pk)
        device = Device(self)
        session_tokens.end_other_sessions(self.user)
        stale.custom_status = "away"
        stale.save()
        self.assertEqual(device.status(), 401)
        self.assertEqual(stale.token_version, 0)  # the copy itself is left as it was
        fresh = CustomUser.objects.get(pk=self.user.pk)
        self.assertEqual((fresh.token_version, fresh.custom_status), (1, "away"))

    def test_signing_out_one_device_keeps_the_others(self):
        here, there = Device(self), Device(self)
        self.assertLess(here.sign_out(), 300)
        self.assertEqual(there.status(), 200)
        self.assertEqual(there.renew(), 200)

    def test_every_signed_in_view_uses_the_version_checking_class(self):
        root = Path(__file__).resolve().parents[1]
        plain = re.compile(r"authentication import .*\bJWTAuthentication\b")
        offenders = [
            str(path.relative_to(root))
            for path in (root / "views").rglob("*.py")
            if plain.search(path.read_text())
        ]
        self.assertEqual(offenders, [])


class PasskeyRemovalTests(PasskeyManageBase):
    def remove(self, device):
        row = self.make(label="Lost phone")
        device.act()
        with mock.patch("origin.services.session_tokens.push_user_disconnect") as push:
            res = self.client.delete(
                detail(row.pk), {"recent_auth_token": self.token}, format="json"
            )
        self.assertEqual(res.status_code, 204)
        return push

    def test_the_other_sessions_end_at_once(self):
        mine, other = Device(self), Device(self)
        push = self.remove(mine)
        self.assertEqual(other.status(), 401)
        self.assertEqual(other.renew(), 401)
        push.assert_called_once_with(self.user.pk)

    def test_this_session_stays_signed_in(self):
        mine = Device(self)
        self.remove(mine)
        self.assertEqual(mine.status(), 200)
        self.assertEqual(mine.renew(), 200)
        self.assertEqual(mine.status(), 200)
        self.assertEqual(mine.renew(), 200)

    def test_this_session_stays_after_it_has_renewed_once(self):
        mine = Device(self)
        self.assertEqual(mine.renew(), 200)
        self.remove(mine)
        self.assertEqual(mine.renew(), 200)

    def test_the_other_refresh_rows_are_blacklisted_and_this_one_is_not(self):
        mine, other = Device(self), Device(self)
        self.remove(mine)
        listed = set(BlacklistedToken.objects.values_list("token__jti", flat=True))
        self.assertIn(RefreshToken(other.refresh, verify=False)["jti"], listed)
        self.assertNotIn(RefreshToken(mine.refresh, verify=False)["jti"], listed)

    def test_another_person_is_not_touched(self):
        theirs = Device(self, self.user2)
        self.remove(Device(self))
        self.assertEqual(theirs.status(), 200)
        self.assertEqual(theirs.renew(), 200)


class OperatorCutoffTests(PasskeyManageBase):
    def test_a_token_minted_before_stays_dead_after_reactivation(self):
        device = Device(self)
        call_command(
            "operator_cutoff", "user", str(self.user.pk), "--reason", "x", stdout=StringIO()
        )
        CustomUser.objects.filter(pk=self.user.pk).update(is_active=True)
        self.assertEqual(device.status(), 401)
        self.assertEqual(device.renew(), 401)


class TwoFactorChangeTests(MfaBase):
    def setUp(self):
        super().setUp()
        spawn = mock.patch.object(credential_alert, "_spawn", lambda job: job())
        spawn.start()
        self.addCleanup(spawn.stop)

    def reset(self, *args):
        with self.captureOnCommitCallbacks(execute=True):
            call_command(
                "operator_mfa_reset",
                str(self.user.pk),
                "--reason",
                "identity checked",
                *args,
                stdout=StringIO(),
            )

    def test_enable_ends_the_other_sessions_and_keeps_this_one(self):
        mine, other = Device(self), Device(self)
        mine.act()
        self.setup()
        self.assertEqual(self.enable(self.wrong_code()).status_code, 400)
        self.assertEqual(other.status(), 200, "a wrong code changes nothing")
        self.assertEqual(self.enable(self.code()).status_code, 200)
        self.assertEqual(other.status(), 401)
        self.assertEqual(other.renew(), 401)
        self.assertEqual(mine.status(), 200)
        self.assertEqual(mine.renew(), 200)

    def test_disable_ends_the_other_sessions_and_mails_once(self):
        self.turn_on()
        mine, other = Device(self), Device(self)
        mine.act()
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(reverse("mfa_disable"), {"password": PASSWORD}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(other.status(), 401)
        self.assertEqual(other.renew(), 401)
        self.assertEqual(mine.status(), 200)
        self.assertEqual(mine.renew(), 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["test@example.com"])
        self.assertIn("two-factor", mail.outbox[0].subject.lower())

    def test_operator_reset_ends_every_session_and_mails_once(self):
        self.turn_on()
        device = Device(self)
        mail.outbox = []
        self.reset()
        self.assertEqual(device.status(), 401)
        self.assertEqual(device.renew(), 401)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("two-factor", mail.outbox[0].subject.lower())

    def test_operator_removal_of_passkeys_only_does_not_say_two_factor_changed(self):
        from origin.models.common.passkey_models import UserPasskey

        UserPasskey.objects.create(user=self.user, credential_id=b"c", public_key=b"k", label="a")
        device = Device(self)
        mail.outbox = []
        self.reset("--passkeys-only")
        self.assertEqual(device.status(), 401)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("passkey", mail.outbox[0].subject.lower())
        self.assertNotIn("two-factor", mail.outbox[0].subject.lower())

    def test_a_dry_run_ends_nothing(self):
        self.turn_on()
        device = Device(self)
        mail.outbox = []
        self.reset("--dry-run")
        self.assertEqual(device.status(), 200)
        self.assertEqual(mail.outbox, [])

    def test_a_recovery_code_sign_in_mails_once(self):
        codes = self.turn_on()
        pending = self.pending()
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            res = self.second_step(pending, codes[0])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("recovery code", mail.outbox[0].subject.lower())
        self.assertNotIn(codes[0], mail.outbox[0].body)

    def test_recovery_sign_in_ends_no_session(self):
        codes = self.turn_on()
        device = Device(self)
        self.assertEqual(self.second_step(self.pending(), codes[0]).status_code, 200)
        self.assertEqual(device.status(), 200)

    def test_every_language_renders(self):
        from origin.services import mfa_alert

        for locale in mfa_alert.LOCALES:
            for event in mfa_alert.EVENTS:
                with mock.patch.object(credential_alert, "_locale", return_value=locale):
                    message = mfa_alert.build_message(self.user, event=event, when=mfa_alert._now())
                self.assertTrue(message["subject"])
                self.assertNotIn("{", message["context"]["body"] + message["context"]["greeting"])
