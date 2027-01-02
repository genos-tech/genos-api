"""The owner gets one email when an API key or AI-app connection is paused automatically
(MIP-3021)."""

from __future__ import annotations

from unittest import mock

from django.core import mail
from django.db import transaction
from django.test import override_settings

from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.security_event_models import SecurityAction
from origin.services import credential_alert, credential_guard, credential_pause_alert
from origin.services.mcp_credential import McpOAuthCredential
from origin.services.security_events import record_security_event
from origin.tests.test_credential_guard import GuardBase
from origin.tests.test_mcp_endpoint import SCOPE_READ

LINK = "http://localhost:3000/workspace?settings=developer"


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FRONTEND_BASE_URL="http://localhost:3000",
    SECURITY_READ_CALLS_PER_MINUTE=3,
)
class PausedMailBase(GuardBase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(credential_alert, "_spawn", lambda job: job())
        patch.start()
        self.addCleanup(patch.stop)
        mail.outbox = []

    def key(self):
        self._key(scope=SCOPE_READ)
        mail.outbox = []
        return self.the_key()

    def connection(self, name="Claude"):
        from oauth2_provider.models import Application

        app = Application.objects.create(
            client_id=f"client-{name[:20]}",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://claude.ai/cb",
            name=name,
        )
        return McpConnection.objects.create(
            user=self.user,
            application=app,
            default_team=self.team,
            team_ids=[str(self.team.team_id)],
            scope="read",
        )

    def suspend(self, credential, reason=credential_guard.REASON_READ_VOLUME):
        with self.captureOnCommitCallbacks(execute=True):
            credential_guard.suspend(credential, reason)

    def parts(self):
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        return sent, (sent.body, sent.alternatives[0][0])


class TestFromTheDetector(PausedMailBase):
    def read_past_the_limit(self):
        self.key()
        with self.captureOnCommitCallbacks(execute=True):
            self.read(5)

    @override_settings(CREDENTIAL_AUTOSUSPEND_MODE="enforce")
    def test_one_mail_to_the_owner_naming_the_key(self):
        self.read_past_the_limit()
        sent, parts = self.parts()
        self.assertEqual(sent.to, [self.user.email])
        self.assertEqual(sent.subject, "Your Genos API key was paused")
        key = self.the_key()
        for part in parts:
            self.assertIn(key.name, part)
            self.assertIn("unusually large amount of data", part)
            self.assertIn("(UTC)", part)
            self.assertIn(LINK, part)
            # No part of the key.
            self.assertNotIn(key.prefix, part)
            self.assertNotIn(key.key_hash, part)

    def test_off_and_shadow_send_nothing(self):
        for mode in ("off", "shadow"):
            with self.subTest(mode=mode), override_settings(CREDENTIAL_AUTOSUSPEND_MODE=mode):
                self.read_past_the_limit()
                self.assertEqual(mail.outbox, [])
                self.assertIsNone(self.the_key().suspended_at)
                self.the_key().delete()


class TestOnePerPause(PausedMailBase):
    def test_pausing_a_paused_key_says_nothing_more(self):
        key = self.key()
        self.suspend(key)
        self.suspend(key)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_pause_after_a_re_enable_is_told_again(self):
        key = self.key()
        self.suspend(key)
        credential_guard.resume(key)
        self.suspend(key)
        self.assertEqual(len(mail.outbox), 2)

    def test_a_connected_app(self):
        self.suspend(McpOAuthCredential(self.connection()), credential_guard.REASON_FORBIDDEN_BURST)
        sent, parts = self.parts()
        self.assertEqual(sent.to, [self.user.email])
        self.assertEqual(sent.subject, "An AI app connected to your Genos account was paused")
        for part in parts:
            self.assertIn("Claude", part)
            self.assertIn("were refused", part)
            self.assertIn(LINK, part)

    def test_a_reason_without_words_reads_the_general_one(self):
        self.suspend(self.key(), "something_new")
        _, parts = self.parts()
        for part in parts:
            self.assertIn("a security check paused it", part)

    def test_a_rolled_back_pause_sends_nothing(self):
        key = self.key()
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError), transaction.atomic():
                credential_guard.suspend(key, credential_guard.REASON_READ_VOLUME)
                raise RuntimeError
        self.assertEqual(mail.outbox, [])

    def test_a_failed_send_does_not_break_the_pause(self):
        key = self.key()
        with mock.patch.object(
            credential_pause_alert, "send_templated_email", side_effect=OSError("down")
        ):
            with self.assertLogs(credential_pause_alert.logger, "ERROR"):
                self.suspend(key)
        self.assertIsNotNone(self.the_key().suspended_at)

    def test_another_target_type_is_ignored(self):
        with self.captureOnCommitCallbacks(execute=True):
            record_security_event(
                SecurityAction.CREDENTIAL_SUSPENDED,
                actor=self.user,
                target_type="other",
                target_id="1",
            )
        self.assertEqual(mail.outbox, [])


class TestWording(PausedMailBase):
    def set_language(self, language):
        self.user.language = language
        self.user.save(update_fields=["language"])

    def test_japanese(self):
        self.set_language("ja")
        self.suspend(self.key())
        sent, (text, html) = self.parts()
        self.assertEqual(sent.subject, "Genos の API キーが一時停止されました")
        self.assertIn('lang="ja"', html)
        for part in (text, html):
            self.assertIn("再有効化するまで", part)
            self.assertIn("理由:", part)
            self.assertIn(LINK, part)

    def test_a_language_without_wording_reads_english(self):
        self.set_language("fr")
        self.suspend(McpOAuthCredential(self.connection()))
        sent, (_, html) = self.parts()
        self.assertEqual(sent.subject, "An AI app connected to your Genos account was paused")
        self.assertIn('lang="en"', html)

    def test_both_languages_have_the_same_wording_slots(self):
        def slots(node):
            return {k: slots(v) for k, v in node.items()} if isinstance(node, dict) else None

        copy = credential_pause_alert._COPY
        self.assertEqual(slots(copy["en"]), slots(copy["ja"]))

    def test_an_app_name_is_one_bounded_line_and_escaped(self):
        self.suspend(McpOAuthCredential(self.connection("<b>x</b>\n" + "y" * 100)))
        _, (text, html) = self.parts()
        self.assertNotIn("<b>x</b>", html)
        self.assertIn("<b>x</b> " + "y" * 71 + '"', text)
        self.assertNotIn("y" * 72, text)

    def test_a_name_that_looks_like_an_address_is_not_left_clickable(self):
        self.suspend(McpOAuthCredential(self.connection("https://help.example.com/x")))
        _, (text, html) = self.parts()
        for part in (text, html):
            self.assertIn("https[:]//help[.]example[.]com/x", part)
            self.assertNotIn("help.example.com", part)
