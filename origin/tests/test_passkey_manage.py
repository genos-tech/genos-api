"""Listing, renaming and removing passkeys, account deletion and the operator reset (MIP-2980)."""

from io import StringIO
from unittest import mock

from django.core import mail
from django.core.cache import caches
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import override_settings
from django.utils import timezone

from origin.models.common.api_key_models import SCOPE_WRITE, ApiKey, generate_key, hash_key
from origin.models.common.mfa_models import MFARecoveryCode, UserMFA
from origin.models.common.passkey_models import UserPasskey, WebAuthnUserHandle
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.services import passkeys, recent_auth
from origin.services.account_deletion import delete_account
from origin.tests.test_base import BaseAPITestCase

LIST = "/api/v2/user/passkeys/"


def detail(pk):
    return f"/api/v2/user/passkeys/{pk}/"


@override_settings(PASSKEYS_ENABLED=True)
class PasskeyManageBase(BaseAPITestCase):
    recent_auth_gate = True

    def setUp(self):
        super().setUp()
        caches["default"].clear()
        self.addCleanup(caches["default"].clear)
        self.authenticate()
        self.token = recent_auth.issue(self.user, by=recent_auth.BY_PASSWORD)

    def make(self, user=None, cred=b"c1", label="Mac · Chrome", **kw):
        return UserPasskey.objects.create(
            user=user or self.user, credential_id=cred, public_key=b"k", label=label, **kw
        )


class TestSwitch(PasskeyManageBase):
    @override_settings(PASSKEYS_ENABLED=False)
    def test_off_answers_404_on_every_route(self):
        row = self.make()
        self.assertEqual(self.client.get(LIST).status_code, 404)
        self.assertEqual(
            self.client.patch(detail(row.pk), {"label": "x"}, format="json").status_code, 404
        )
        self.assertEqual(self.client.delete(detail(row.pk), {}, format="json").status_code, 404)
        self.unauthenticate()
        self.assertEqual(self.client.get(LIST).status_code, 404)
        self.assertTrue(UserPasskey.objects.filter(pk=row.pk).exists())

    def test_on_needs_a_session(self):
        self.unauthenticate()
        self.assertEqual(self.client.get(LIST).status_code, 401)


class TestList(PasskeyManageBase):
    def test_lists_only_my_passkeys_newest_first_without_secrets(self):
        a = self.make(cred=b"a", label="Old")
        b = self.make(cred=b"b", label="New", backup_state=True)
        self.make(user=self.user2, cred=b"z", label="Not mine")
        body = self.client.get(LIST).json()
        self.assertEqual([r["label"] for r in body], ["New", "Old"])
        self.assertEqual(
            set(body[0]),
            {"id", "label", "created_at", "last_used_at", "synced", "suspended"}
            | {"suspended_reason"},
        )
        self.assertTrue(body[0]["synced"])
        self.assertEqual(body[0]["id"], str(b.id))
        self.assertNotIn("credential_id", str(body))
        self.assertNotIn("public_key", str(body))
        self.assertIsNotNone(a)

    def test_suspended_is_reported(self):
        self.make(suspended_at=timezone.now(), suspended_reason="counter")
        self.assertTrue(self.client.get(LIST).json()[0]["suspended"])

    def test_empty(self):
        self.assertEqual(self.client.get(LIST).json(), [])


class TestRename(PasskeyManageBase):
    def test_renames_and_records_the_row_id_only(self):
        row = self.make()
        res = self.client.patch(detail(row.pk), {"label": "  Work phone "}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["label"], "Work phone")
        row.refresh_from_db()
        self.assertEqual(row.label, "Work phone")
        event = SecurityEvent.objects.get(action=SecurityAction.PASSKEY_RENAMED)
        self.assertEqual(event.metadata, {"passkey_id": str(row.id)})

    def test_needs_no_recent_auth(self):
        row = self.make()
        self.assertEqual(
            self.client.patch(detail(row.pk), {"label": "x"}, format="json").status_code, 200
        )

    def test_bad_labels_refused(self):
        row = self.make()
        for bad in ("", "   ", "x" * 65, "a\x00b", "a\nb", None, 5, ["x"]):
            res = self.client.patch(detail(row.pk), {"label": bad}, format="json")
            self.assertEqual(res.status_code, 400, bad)
            self.assertEqual(res.json()["code"], "invalid_label")
        row.refresh_from_db()
        self.assertEqual(row.label, "Mac · Chrome")

    def test_another_persons_passkey_is_a_404(self):
        theirs = self.make(user=self.user2, cred=b"z", label="Theirs")
        res = self.client.patch(detail(theirs.pk), {"label": "mine now"}, format="json")
        self.assertEqual(res.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.label, "Theirs")

    def test_unknown_id_is_a_404(self):
        self.assertEqual(
            self.client.patch(
                detail("00000000-0000-0000-0000-000000000000"), {"label": "x"}, format="json"
            ).status_code,
            404,
        )


class TestDelete(PasskeyManageBase):
    def delete(self, pk, token="default"):
        body = {"recent_auth_token": self.token if token == "default" else token}
        return self.client.delete(detail(pk), body, format="json")

    def test_needs_the_recent_password_token(self):
        row = self.make()
        for token in (None, "junk", recent_auth.issue(self.user2, by=recent_auth.BY_PASSWORD)):
            res = self.delete(row.pk, token)
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.json()["code"], "recent_auth_required")
        self.assertTrue(UserPasskey.objects.filter(pk=row.pk).exists())

    def test_removes_records_and_emails_the_owner(self):
        row = self.make(label="Lost phone")
        with self.captureOnCommitCallbacks(execute=True):
            res = self.delete(row.pk)
        self.assertEqual(res.status_code, 204)  # no handle on the account: nothing to answer
        self.assertFalse(UserPasskey.objects.filter(pk=row.pk).exists())
        event = SecurityEvent.objects.get(action=SecurityAction.PASSKEY_REMOVED)
        self.assertEqual(event.metadata, {"passkey_id": str(row.id)})
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("A passkey was removed from your Genos account", mail.outbox[0].subject)
        self.assertIn("Lost phone", mail.outbox[0].body)

    def test_a_suspended_passkey_can_be_removed(self):
        row = self.make(suspended_at=timezone.now(), suspended_reason="counter")
        self.assertEqual(self.delete(row.pk).status_code, 204)

    def handle(self, user, value):
        return WebAuthnUserHandle.objects.create(user=user, handle=value)

    def test_answers_with_the_owners_remaining_ids_and_handle(self):
        # Bytes whose base64 form differs from base64url and needs padding.
        self.handle(self.user, b"\xfb\xff" * 16)
        self.handle(self.user2, b"\x01" * 32)
        gone = self.make(cred=b"gone")
        self.make(cred=b"\xfb\xff\xfe\xfd")
        self.make(cred=b"paused", suspended_at=timezone.now(), suspended_reason="reset_review")
        self.make(user=self.user2, cred=b"theirs")
        with override_settings(FRONTEND_BASE_URL="https://genos.example:8443/app"):
            res = self.delete(gone.pk)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["Cache-Control"], "no-store")
        self.assertEqual(set(res.json()), {"accepted"})
        accepted = res.json()["accepted"]
        self.assertEqual(set(accepted), {"rpId", "userId", "allAcceptedCredentialIds"})
        self.assertEqual(accepted["rpId"], "genos.example")
        self.assertEqual(accepted["userId"], "-__7__v_-__7__v_-__7__v_-__7__v_-__7__v_-_8")
        self.assertCountEqual(accepted["allAcceptedCredentialIds"], ["-__-_Q", "cGF1c2Vk"])

    def test_the_last_removal_answers_with_an_empty_list(self):
        self.handle(self.user, b"h" * 32)
        row = self.make()
        res = self.delete(row.pk)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["accepted"]["allAcceptedCredentialIds"], [])

    def test_the_removal_stands_when_the_rest_cannot_be_read(self):
        row = self.make()
        with mock.patch.object(passkeys, "accepted_credentials", side_effect=DatabaseError):
            with self.assertLogs("origin.views.common.passkey_views", "ERROR"):
                res = self.delete(row.pk)
        self.assertEqual(res.status_code, 204)
        self.assertFalse(UserPasskey.objects.filter(pk=row.pk).exists())

    def test_a_refusal_carries_no_ids(self):
        self.handle(self.user, b"h" * 32)
        self.handle(self.user2, b"i" * 32)
        mine = self.make()
        theirs = self.make(user=self.user2, cred=b"z")
        for res in (self.delete(mine.pk, None), self.delete(theirs.pk)):
            self.assertNotIn("accepted", res.json())

    def test_an_api_key_cannot_remove_or_read_the_ids(self):
        self.handle(self.user, b"h" * 32)
        row = self.make()
        raw = generate_key()
        ApiKey.objects.create(
            user=self.user, name="bot", key_hash=hash_key(raw), prefix=raw[:11], scope=SCOPE_WRITE
        )
        self.unauthenticate()
        for scheme in ("ApiKey", "Bearer"):
            self.client.credentials(HTTP_AUTHORIZATION=f"{scheme} {raw}")
            res = self.delete(row.pk)
            self.assertEqual(res.status_code, 401)
            self.assertNotIn("accepted", res.json())
        self.assertTrue(UserPasskey.objects.filter(pk=row.pk).exists())

    def test_another_persons_passkey_is_a_404_even_with_a_valid_token(self):
        theirs = self.make(user=self.user2, cred=b"z")
        res = self.delete(theirs.pk)
        self.assertEqual(res.status_code, 404)
        self.assertTrue(UserPasskey.objects.filter(pk=theirs.pk).exists())
        self.assertEqual(
            SecurityEvent.objects.filter(action=SecurityAction.PASSKEY_REMOVED).count(), 0
        )

    def test_refused_removal_sends_nothing(self):
        row = self.make()
        with self.captureOnCommitCallbacks(execute=True):
            self.delete(row.pk, None)
        self.assertEqual(mail.outbox, [])

    def test_a_password_change_makes_the_token_worthless(self):
        row = self.make()
        self.user.set_password("a-brand-new-password-1")
        self.user.save()
        self.authenticate()  # a new session: the old one died with the password
        self.assertEqual(self.delete(row.pk).status_code, 403)

    def test_emails_are_in_every_locale(self):
        from datetime import datetime, timezone

        from origin.services import passkey_alert

        for lang in passkey_alert.LOCALES:
            self.user.language = lang
            for event in (passkey_alert.ADDED, passkey_alert.REMOVED):
                msg = passkey_alert.build_message(
                    self.user, event=event, label='My "phone"', when=datetime.now(timezone.utc)
                )
                self.assertTrue(msg["subject"])
                self.assertIn("My", msg["context"]["body"])
                self.assertEqual(msg["context"]["dir"], "rtl" if lang == "ar" else "ltr")
        self.user.language = "xx"
        self.assertEqual(
            passkey_alert.build_message(
                self.user, event=passkey_alert.ADDED, label="x", when=datetime.now(timezone.utc)
            )["context"]["lang"],
            "en",
        )


class TestAccountDeletion(PasskeyManageBase):
    def test_deleting_the_account_deletes_passkey_rows(self):
        # user2 is a plain member, so nothing blocks the deletion (the owner must transfer first).
        self.make(user=self.user2, cred=b"z")
        WebAuthnUserHandle.objects.create(user=self.user2, handle=b"h" * 32)
        kept = self.make()
        delete_account(self.user2)
        self.assertFalse(UserPasskey.objects.filter(user=self.user2).exists())
        self.assertFalse(WebAuthnUserHandle.objects.filter(user=self.user2).exists())
        self.assertTrue(UserPasskey.objects.filter(pk=kept.pk).exists())


class TestOperatorReset(PasskeyManageBase):
    def run_cmd(self, *args):
        out = StringIO()
        call_command("operator_mfa_reset", *args, stdout=out)
        return out.getvalue()

    def test_default_leaves_passkeys_alone(self):
        self.make()
        UserMFA.objects.create(user=self.user, secret_encrypted="x")
        self.run_cmd(str(self.user.pk), "--reason", "lost phone, identity checked")
        self.assertTrue(UserPasskey.objects.filter(user=self.user).exists())
        self.assertFalse(UserMFA.objects.exists())

    def test_passkeys_option_removes_them_and_audits_the_count(self):
        self.make()
        self.make(cred=b"c2")
        self.make(user=self.user2, cred=b"z")
        WebAuthnUserHandle.objects.create(user=self.user, handle=b"h" * 32)
        out = self.run_cmd(
            str(self.user.pk), "--reason", "lost device, identity checked", "--passkeys"
        )
        self.assertIn("remove 2 passkey(s)", out)
        self.assertFalse(UserPasskey.objects.filter(user=self.user).exists())
        self.assertFalse(WebAuthnUserHandle.objects.filter(user=self.user).exists())
        self.assertEqual(UserPasskey.objects.filter(user=self.user2).count(), 1)
        event = SecurityEvent.objects.get(action=SecurityAction.OPERATOR_MFA_RESET)
        self.assertEqual(event.metadata["passkeys_deleted"], 2)
        self.assertNotIn("c2", str(event.metadata))

    def test_dry_run_changes_and_records_nothing(self):
        self.make()
        out = self.run_cmd(str(self.user.pk), "--reason", "check", "--passkeys", "--dry-run")
        self.assertIn("[dry-run]", out)
        self.assertEqual(UserPasskey.objects.count(), 1)
        self.assertFalse(
            SecurityEvent.objects.filter(action=SecurityAction.OPERATOR_MFA_RESET).exists()
        )

    def test_nothing_to_do_writes_nothing(self):
        out = self.run_cmd(str(self.user.pk), "--reason", "x", "--passkeys")
        self.assertIn("nothing to do", out)
        self.assertFalse(
            SecurityEvent.objects.filter(action=SecurityAction.OPERATOR_MFA_RESET).exists()
        )

    def test_reason_rules_still_hold(self):
        with self.assertRaises(CommandError):
            self.run_cmd(str(self.user.pk), "--reason", "ask a@b.co", "--passkeys")

    def two_step_and_two_passkeys(self):
        self.make()
        self.make(cred=b"c2")
        self.make(user=self.user2, cred=b"z")
        WebAuthnUserHandle.objects.create(user=self.user, handle=b"h" * 32)
        UserMFA.objects.create(user=self.user, secret_encrypted="x")
        MFARecoveryCode.objects.create(user=self.user, code_hash="h1")

    def assert_nothing_changed(self):
        self.assertEqual(UserPasskey.objects.filter(user=self.user).count(), 2)
        self.assertTrue(WebAuthnUserHandle.objects.filter(user=self.user).exists())
        self.assertTrue(UserMFA.objects.filter(user=self.user).exists())
        self.assertEqual(MFARecoveryCode.objects.filter(user=self.user).count(), 1)

    def test_passkeys_only_keeps_two_step_and_audits_the_count(self):
        self.two_step_and_two_passkeys()
        out = self.run_cmd(
            str(self.user.pk), "--reason", "lost device, identity checked", "--passkeys-only"
        )
        self.assertIn("remove 2 passkey(s); two-factor is left as it is.", out)
        self.assertNotIn("recovery code", out)
        self.assertFalse(UserPasskey.objects.filter(user=self.user).exists())
        self.assertFalse(WebAuthnUserHandle.objects.filter(user=self.user).exists())
        self.assertEqual(UserPasskey.objects.filter(user=self.user2).count(), 1)
        self.assertTrue(UserMFA.objects.filter(user=self.user).exists())
        self.assertEqual(MFARecoveryCode.objects.filter(user=self.user).count(), 1)
        event = SecurityEvent.objects.get(action=SecurityAction.OPERATOR_MFA_RESET)
        self.assertEqual(event.metadata["passkeys_deleted"], 2)
        self.assertTrue(event.metadata["passkeys_only"])
        self.assertNotIn("was_enabled", event.metadata)
        self.assertNotIn("recovery_codes_deleted", event.metadata)

    def test_passkeys_only_dry_run_changes_and_records_nothing(self):
        self.two_step_and_two_passkeys()
        out = self.run_cmd(
            str(self.user.pk), "--reason", "checking", "--passkeys-only", "--dry-run"
        )
        self.assertIn("[dry-run]", out)
        self.assertIn("remove 2 passkey(s)", out)
        self.assert_nothing_changed()
        self.assertFalse(SecurityEvent.objects.exists())

    def test_passkeys_only_without_an_audit_row_changes_nothing(self):
        self.two_step_and_two_passkeys()
        with mock.patch(
            "origin.management.commands.operator_mfa_reset.record_security_event",
            return_value=None,
        ):
            with self.assertRaises(CommandError):
                self.run_cmd(str(self.user.pk), "--reason", "lost device", "--passkeys-only")
        self.assert_nothing_changed()

    def test_passkeys_only_with_no_passkeys_does_nothing(self):
        UserMFA.objects.create(user=self.user, secret_encrypted="x")
        out = self.run_cmd(str(self.user.pk), "--reason", "lost device", "--passkeys-only")
        self.assertIn("there are no passkeys; nothing to do", out)
        self.assertTrue(UserMFA.objects.filter(user=self.user).exists())
        self.assertFalse(SecurityEvent.objects.exists())

    def test_the_two_passkey_options_cannot_be_combined(self):
        self.two_step_and_two_passkeys()
        with self.assertRaises(CommandError):
            self.run_cmd(str(self.user.pk), "--reason", "x", "--passkeys", "--passkeys-only")
        self.assert_nothing_changed()
