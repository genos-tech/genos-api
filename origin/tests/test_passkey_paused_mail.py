"""The owner gets one email when a passkey is paused (MIP-3019)."""

import secrets
from unittest import mock

from django.core import mail
from django.core.cache import caches
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from origin.models.common.passkey_models import UserPasskey
from origin.models.common.security_event_models import SecurityAction
from origin.services import passkey_alert, throttles
from origin.services.security_events import record_security_event
from origin.tests.test_passkey_signin import PasskeySigninBase

LINK = "http://localhost:3000/workspace?settings=security"


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class PausedMailBase(PasskeySigninBase):
    def setUp(self):
        super().setUp()
        throttles.throttle_cache().clear()
        self.addCleanup(caches["default"].clear)
        mail.outbox = []

    def row(self, label, user=None, reason="reset_review"):
        return UserPasskey.objects.create(
            user=user or self.user,
            credential_id=secrets.token_bytes(32),
            public_key=b"key",
            label=label,
            suspended_at=timezone.now(),
            suspended_reason=reason,
        )

    def event(self, row, paused=True):
        record_security_event(
            SecurityAction.PASSKEY_SUSPENDED,
            actor=row.user,
            target_type="passkey",
            target_id=row.id,
            metadata={
                "passkey_id": str(row.id),
                "reason": row.suspended_reason,
                "paused": paused,
            },
        )

    def pause(self, *rows):
        with self.captureOnCommitCallbacks(execute=True):
            for row in rows:
                self.event(row)

    def parts(self):
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        return sent, (sent.body, sent.alternatives[0][0])


class TestFromTheDetector(PausedMailBase):
    def regress(self):
        self.assertEqual(self.signin(sign_count=9).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.signin(sign_count=9).status_code, 401)

    @override_settings(CREDENTIAL_AUTOSUSPEND_MODE="enforce")
    def test_one_mail_to_the_owner_naming_the_passkey(self):
        mail.outbox = []
        self.regress()
        sent, parts = self.parts()
        self.assertEqual(sent.to, [self.user.email])
        self.assertEqual(sent.subject, "A passkey on your Genos account was paused")
        credential_id = UserPasskey.objects.get(user=self.user).credential_id
        for part in parts:
            self.assertIn("Test device", part.replace("&quot;", '"'))
            self.assertIn("may have been copied", part)
            self.assertIn(LINK, part)
            self.assertIn("(UTC)", part)
            self.assertNotIn(bytes(credential_id).hex(), part)
            self.assertNotIn(str(UserPasskey.objects.get(user=self.user).id), part)

    @override_settings(CREDENTIAL_AUTOSUSPEND_MODE="shadow")
    def test_shadow_mode_pauses_nothing_and_sends_nothing(self):
        self.regress()
        self.assertEqual(mail.outbox, [])


class TestOnePerPause(PausedMailBase):
    def test_the_reset_review_wording(self):
        self.pause(self.row("Work laptop"))
        _, parts = self.parts()
        for part in parts:
            self.assertIn("your password was reset", part)
            self.assertIn("enter your new password", part)
            self.assertIn("Work laptop", part)

    def test_a_burst_is_one_mail_that_names_them_all(self):
        self.pause(self.row("Phone"), self.row("Tablet"), self.row("Laptop"))
        sent, parts = self.parts()
        self.assertEqual(sent.subject, "Passkeys on your Genos account were paused")
        for part in parts:
            for label in ("Phone", "Tablet", "Laptop"):
                self.assertIn(label, part)

    def test_the_same_pause_is_told_once(self):
        row = self.row("Phone")
        self.pause(row)
        self.pause(row)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_later_pause_gets_its_own_mail_naming_only_it(self):
        self.pause(self.row("Phone"))
        self.pause(self.row("Tablet"))
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Tablet", mail.outbox[1].body)
        self.assertNotIn("Phone", mail.outbox[1].body)

    def test_a_passkey_paused_again_is_told_again(self):
        row = self.row("Phone")
        self.pause(row)
        row.suspended_at = timezone.now()
        row.save(update_fields=["suspended_at"])
        self.pause(row)
        self.assertEqual(len(mail.outbox), 2)

    def test_another_reason_is_told_apart(self):
        self.pause(self.row("Phone"))
        self.pause(self.row("Tablet", reason="counter"))
        self.assertEqual(len(mail.outbox), 2)
        self.assertNotIn("Phone", mail.outbox[1].body)

    def test_each_owner_gets_their_own(self):
        self.pause(self.row("Mine"), self.row("Theirs", user=self.user2))
        self.assertEqual([m.to for m in mail.outbox], [[self.user.email], [self.user2.email]])
        self.assertNotIn("Theirs", mail.outbox[0].body)
        self.assertNotIn("Mine", mail.outbox[1].body)

    @override_settings(PASSKEYS_ENABLED=False)
    def test_nothing_while_the_switch_is_off(self):
        self.pause(self.row("Phone"))
        self.assertEqual(mail.outbox, [])

    def test_a_rolled_back_pause_sends_nothing(self):
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError), transaction.atomic():
                self.event(self.row("Phone"))
                raise RuntimeError
        self.assertEqual(mail.outbox, [])
        self.pause(self.row("Tablet"))
        self.assertEqual(len(mail.outbox), 1)

    def test_a_failed_send_does_not_break_the_pause(self):
        with mock.patch.object(passkey_alert, "send_templated_email", side_effect=OSError("down")):
            with self.assertLogs(passkey_alert.logger, "ERROR"):
                self.pause(self.row("Phone"))


class TestLanguages(PausedMailBase):
    def set_language(self, language):
        self.user.language = language
        self.user.save(update_fields=["language"])

    def test_japanese(self):
        self.set_language("ja")
        self.pause(self.row("iPhone · Safari"))
        sent, (text, html) = self.parts()
        self.assertEqual(sent.subject, "Genos アカウントのパスキーが一時停止されました")
        self.assertIn('lang="ja"', html)
        for part in (text, html):
            self.assertIn("パスキー「iPhone · Safari」が一時停止されました", part)
            self.assertIn("新しいパスワードを入力すると", part)
            self.assertIn(LINK, part)

    def test_a_language_without_wording_reads_english(self):
        self.set_language("fr")
        self.pause(self.row("Phone"))
        sent, (_, html) = self.parts()
        self.assertEqual(sent.subject, "A passkey on your Genos account was paused")
        self.assertIn('lang="en"', html)

    def test_both_languages_have_the_same_wording_slots(self):
        def slots(node):
            return {k: slots(v) for k, v in node.items()} if isinstance(node, dict) else None

        self.assertEqual(slots(passkey_alert._PAUSED["en"]), slots(passkey_alert._PAUSED["ja"]))

    def test_a_label_is_one_bounded_line_and_escaped(self):
        self.pause(self.row("<b>x</b>\n" + "y" * 55))
        _, (text, html) = self.parts()
        self.assertNotIn("<b>x</b>", html)
        self.assertIn("<b>x</b> " + "y" * 55, text)
