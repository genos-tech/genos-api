"""The email a cut-off sends when the operator asks for it (MIP-4309): who gets it, what it says,
that it is off unless asked, and that it can be sent later."""

from __future__ import annotations

from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase
from django.utils import timezone

from origin.services import credential_alert, support_cutoff_mail
from origin.tests.test_mcp_connections import ConnectionsBase
from origin.tests.test_operator_cutoff import CutoffBase, _mint
from origin.tests.test_operator_cutoff_visibility import _webhook

SEND = "origin.services.support_cutoff_mail.send_templated_email"


class NotifyKeyTests(CutoffBase):
    def test_nothing_is_sent_unless_asked(self):
        key, _ = _mint(self.user2, name="laptop")
        self.run_cmd("api-key", str(key.id), "--reason", "leaked")
        self.assertEqual(mail.outbox, [])

    def test_the_holder_gets_one_mail_without_the_reason_or_the_operator(self):
        key, raw = _mint(self.user2, name="laptop")
        out = self.run_cmd("api-key", str(key.id), "--reason", "seen in a paste", "--notify")
        self.assertIn(f"emailed user {self.user2.pk}.", out)
        self.assertEqual([m.to for m in mail.outbox], [[self.user2.email]])
        sent = mail.outbox[0]
        self.assertEqual(sent.subject, "Genos support revoked your API key")
        self.assertIn(f'"laptop ({key.prefix})"', sent.body)
        self.assertIn("genos.support@genosai.dev", sent.body)
        for secret in (raw, "seen in a paste", "operator"):
            self.assertNotIn(secret, sent.body)
            self.assertNotIn(secret, sent.alternatives[0][0])
        self.assertNotIn(self.user2.email, out)

    def test_it_is_in_the_holders_language(self):
        self.user2.language = "ja"
        self.user2.save(update_fields=["language"])
        key, _ = _mint(self.user2, name="laptop")
        self.run_cmd("api-key", str(key.id), "--reason", "leaked", "--notify")
        self.assertEqual(
            mail.outbox[0].subject, "Genos サポートがお使いの API キーを無効にしました"
        )

    def test_a_dry_run_says_who_and_sends_nothing(self):
        key, _ = _mint(self.user2)
        out = self.run_cmd("api-key", str(key.id), "--reason", "x", "--dry-run", "--notify")
        self.assertIn(f"would email user {self.user2.pk}.", out)
        self.assertEqual(mail.outbox, [])

    def test_held_mail_can_be_sent_afterwards(self):
        key, _ = _mint(self.user2)
        self.run_cmd("api-key", str(key.id), "--reason", "leaked")
        out = self.run_cmd("api-key", str(key.id), "--reason", "looked into", "--notify")
        self.assertIn("already revoked", out)
        self.assertEqual([m.to for m in mail.outbox], [[self.user2.email]])

    def test_a_key_its_holder_revoked_gets_no_mail_from_support(self):
        key, _ = _mint(self.user2)
        key.revoke()
        out = self.run_cmd("api-key", str(key.id), "--reason", "x", "--notify")
        self.assertIn("no record that support revoked it", out)
        self.assertEqual(mail.outbox, [])

    def test_an_inactive_account_gets_no_mail(self):
        key, _ = _mint(self.user2)
        self.user2.is_active = False
        self.user2.save(update_fields=["is_active"])
        out = self.run_cmd("api-key", str(key.id), "--reason", "x", "--notify")
        self.assertIn("inactive account or no address", out)
        self.assertEqual(mail.outbox, [])

    def test_team_keys_mail_each_holder_once_also_afterwards(self):
        _mint(self.user2, team=self.team, name="bot")
        _mint(self.user2, team=self.team, name="ci")
        _mint(self.user, team=self.team, name="sync")
        self.run_cmd("team-keys", str(self.team.team_id), "--reason", "leak", "--notify")
        self.assertEqual(
            sorted(m.to[0] for m in mail.outbox), sorted([self.user.email, self.user2.email])
        )
        two = next(m for m in mail.outbox if m.to == [self.user2.email])
        self.assertEqual(two.subject, "Genos support revoked your API keys")
        self.assertIn("bot (", two.body)
        self.assertIn("ci (", two.body)
        self.assertNotIn("sync", two.body)

        mail.outbox.clear()
        self.run_cmd("team-keys", str(self.team.team_id), "--reason", "again", "--notify")
        self.assertEqual(len(mail.outbox), 2)

    def test_a_failed_mail_leaves_the_cut_and_says_so(self):
        key, _ = _mint(self.user2)
        err = StringIO()
        with mock.patch(SEND, side_effect=OSError(f"550 {self.user2.email}")):
            with self.assertRaisesMessage(CommandError, "The cut-off stands, but 1 email(s)"):
                call_command(
                    "operator_cutoff",
                    "api-key",
                    str(key.id),
                    "--reason",
                    "leaked",
                    "--notify",
                    stdout=StringIO(),
                    stderr=err,
                )
        key.refresh_from_db()
        self.assertIsNotNone(key.revoked_at)
        self.assertIn("OSError", err.getvalue())
        self.assertNotIn(self.user2.email, err.getvalue())

    def test_show_and_notify_together_are_refused(self):
        key, _ = _mint(self.user2)
        with self.assertRaisesMessage(CommandError, "--show changes nothing"):
            self.run_cmd("api-key", str(key.id), "--reason", "x", "--show", "--notify")


class NotifyWebhookTests(CutoffBase):
    def test_the_team_owner_hears_by_host_only(self):
        _webhook(self.team, self.user2, host="hooks.example.com")
        _webhook(self.team, self.user, host="ci.example.org")
        # Switched off earlier by somebody else: not support's, so not in the mail.
        _webhook(
            self.team,
            self.user,
            host="old.example.net",
            is_active=False,
            disabled_at=timezone.now(),
        )
        self.run_cmd("webhooks", str(self.team.team_id), "--reason", "leak", "--notify")
        self.assertEqual([m.to for m in mail.outbox], [[self.user.email]])
        body = mail.outbox[0].body
        self.assertIn(self.team.team_name, mail.outbox[0].subject)
        self.assertIn("hooks.example.com", body)
        self.assertIn("ci.example.org", body)
        self.assertNotIn("old.example.net", body)
        for part in ("very-secret-path", "hush", "https://"):
            self.assertNotIn(part, body)

        mail.outbox.clear()
        self.run_cmd("webhooks", str(self.team.team_id), "--reason", "later", "--notify")
        self.assertEqual(len(mail.outbox), 1)

    def test_no_mail_when_support_switched_none_off(self):
        out = self.run_cmd("webhooks", str(self.team.team_id), "--reason", "x", "--notify")
        self.assertIn("support switched none off", out)
        self.assertEqual(mail.outbox, [])


class NotifyConnectionTests(ConnectionsBase):
    def _run(self, *args) -> str:
        out = StringIO()
        call_command("operator_cutoff", *args, stdout=out)
        return out.getvalue()

    def test_one_app_and_a_teams_apps(self):
        connection = self.conn
        self._run("mcp-connection", str(connection.id), "--reason", "leak")
        self.assertEqual(mail.outbox, [])
        self._run("mcp-connection", str(connection.id), "--reason", "looked", "--notify")
        self.assertEqual([m.to for m in mail.outbox], [[connection.user.email]])
        self.assertEqual(
            mail.outbox[0].subject, "Genos support disconnected an AI app from your account"
        )
        self.assertIn(connection.application.name, mail.outbox[0].body)
        self.assertNotIn("\n\n\n", mail.outbox[0].body)

        mail.outbox.clear()
        second = self.connect(self.user, self.other_app)
        self._run("team-connections", str(second.default_team_id), "--reason", "leak", "--notify")
        self.assertEqual([m.to for m in mail.outbox], [[second.user.email]])


class CopyTests(SimpleTestCase):
    def test_every_language_renders_every_kind(self):
        self.assertEqual(set(support_cutoff_mail.LOCALES), set(credential_alert.LOCALES))
        for lang in support_cutoff_mail.LOCALES:
            user = mock.Mock(language=lang, username="Ben")
            for kind in (
                support_cutoff_mail.KIND_API_KEY,
                support_cutoff_mail.KIND_CONNECTION,
                support_cutoff_mail.KIND_WEBHOOK,
            ):
                for labels in (["one"], ["one", "two"]):
                    message = support_cutoff_mail.build_message(
                        user, kind=kind, labels=labels, when=timezone.now(), team_name="Acme"
                    )
                    context = message["context"]
                    for value in (message["subject"], context["body"], context["undo"]):
                        self.assertTrue(value, (lang, kind))
                        self.assertNotIn("{", value)
                    self.assertIn("genos.support@genosai.dev", context["undo"])
                    said = context["body"] + context["ok"]
                    for label in labels:
                        self.assertIn(label, said, (lang, kind))
