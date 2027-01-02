"""The email a cut-off sends when the operator asks for it (MIP-4309): who gets it, what it says,
that it is off unless asked, and that it can be sent later."""

from __future__ import annotations

import uuid
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import models
from django.test import SimpleTestCase
from django.utils import timezone

from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.webhook_models import WebhookEndpoint
from origin.services import credential_alert, support_cutoff_mail
from origin.services.mcp_connections import revoke_connection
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
        self.assertIn("hooks[.]example[.]com", body)
        self.assertIn("ci[.]example[.]org", body)
        self.assertNotIn("old[.]example[.]net", body)
        for part in ("very-secret-path", "hush", "https://"):
            self.assertNotIn(part, body)

        mail.outbox.clear()
        self.run_cmd("webhooks", str(self.team.team_id), "--reason", "later", "--notify")
        self.assertEqual(len(mail.outbox), 1)

    def test_no_mail_when_support_switched_none_off(self):
        out = self.run_cmd("webhooks", str(self.team.team_id), "--reason", "x", "--notify")
        self.assertIn("support switched none off", out)
        self.assertEqual(mail.outbox, [])


class NotifyOnlyKeyTests(CutoffBase):
    def test_a_live_key_is_left_alone(self):
        key, _ = _mint(self.user2)
        out = self.run_cmd("api-key", str(key.id), "--reason", "x", "--notify-only")
        key.refresh_from_db()
        self.assertIsNone(key.revoked_at)
        self.assertIn("not revoked", out)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(self.events().exists())

    def test_one_keys_mail_is_sent_later_with_the_cuts_date(self):
        key, _ = _mint(self.user2, name="laptop")
        cut_at = timezone.now() - timedelta(days=2)
        with mock.patch("django.utils.timezone.now", return_value=cut_at):
            self.run_cmd("api-key", str(key.id), "--reason", "leaked")
        before = self.events().count()
        self.run_cmd("api-key", str(key.id), "--reason", "looked", "--notify-only")
        self.assertEqual([m.to for m in mail.outbox], [[self.user2.email]])
        self.assertIn(f"{cut_at:%Y-%m-%d %H:%M}", mail.outbox[0].body)
        self.assertEqual(self.events().count(), before)

    def test_team_keys_mail_only_the_last_cut_and_never_cut(self):
        old, _ = _mint(self.user2, team=self.team, name="bot")
        self.run_cmd("team-keys", str(self.team.team_id), "--reason", "leak")
        new, _ = _mint(self.user, team=self.team, name="sync")
        before = self.events().count()
        self.run_cmd("team-keys", str(self.team.team_id), "--reason", "send", "--notify-only")
        new.refresh_from_db()
        self.assertIsNone(new.revoked_at)
        self.assertEqual([m.to for m in mail.outbox], [[self.user2.email]])
        self.assertIn(old.prefix, mail.outbox[0].body)
        self.assertEqual(self.events().count(), before)

    def test_to_picks_who_is_mailed(self):
        _mint(self.user2, team=self.team, name="bot")
        _mint(self.user, team=self.team, name="ci")
        self.run_cmd("team-keys", str(self.team.team_id), "--reason", "leak")
        out = self.run_cmd(
            "team-keys",
            str(self.team.team_id),
            "--reason",
            "send",
            "--notify-only",
            "--to",
            str(self.user.id),
        )
        self.assertEqual([m.to for m in mail.outbox], [[self.user.email]])
        self.assertIn(f"emailed user {self.user.pk}.", out)

        mail.outbox.clear()
        stranger = uuid.uuid4()
        out = self.run_cmd(
            "team-keys",
            str(self.team.team_id),
            "--reason",
            "send",
            "--notify-only",
            "--to",
            str(stranger),
        )
        self.assertIn(f"no email to user {stranger}: nothing of theirs", out)
        self.assertEqual(mail.outbox, [])

    def test_a_dry_run_sends_nothing(self):
        key, _ = _mint(self.user2, team=self.team)
        self.run_cmd("team-keys", str(self.team.team_id), "--reason", "leak")
        out = self.run_cmd(
            "team-keys", str(self.team.team_id), "--reason", "x", "--notify-only", "--dry-run"
        )
        self.assertIn(f"would email user {self.user2.pk}.", out)
        self.assertEqual(mail.outbox, [])

    def test_the_teams_record_lists_every_key(self):
        keys = [_mint(self.user2, team=self.team)[0] for _ in range(3)]
        with mock.patch("origin.management.commands.operator_cutoff._KEY_IDS_MAX", 2):
            self.run_cmd("team-keys", str(self.team.team_id), "--reason", "leak")
        row = self.events(SecurityAction.OPERATOR_TEAM_KEYS_REVOKED).get()
        self.assertEqual(set(row.metadata["api_key_ids"]), {str(k.id) for k in keys})

    def test_the_switches_that_do_not_go_together_are_refused(self):
        key, _ = _mint(self.user2)
        for extra, words in (
            (["--notify-only", "--show"], "--show changes nothing"),
            (["--notify-only", "--notify"], "not allowed with argument"),
            (["--to", str(self.user2.id)], "--to goes with --notify-only"),
        ):
            with self.subTest(extra=extra):
                with self.assertRaisesMessage(CommandError, words):
                    self.run_cmd("api-key", str(key.id), "--reason", "x", *extra)
        key.refresh_from_db()
        self.assertIsNone(key.revoked_at)


class NotifyOnlyWebhookTests(CutoffBase):
    def run_webhooks(self, *extra):
        return self.run_cmd("webhooks", str(self.team.team_id), "--reason", "x", *extra)

    def test_only_the_last_switch_off_is_mailed_and_nothing_is_switched(self):
        _webhook(self.team, self.user2, host="first.example.com")
        self.run_webhooks()
        _webhook(self.team, self.user2, host="second.example.com")
        self.run_webhooks()
        live = _webhook(self.team, self.user2, host="third.example.com")

        self.run_webhooks("--notify-only")

        live.refresh_from_db()
        self.assertTrue(live.is_active)
        self.assertEqual([m.to for m in mail.outbox], [[self.user.email]])
        body = mail.outbox[0].body
        self.assertIn("second[.]example[.]com", body)
        self.assertNotIn("first[.]example[.]com", body)
        self.assertNotIn("third[.]example[.]com", body)

    def test_rows_without_a_run_mark_are_grouped_by_time(self):
        _webhook(self.team, self.user2, host="first.example.com")
        self.run_webhooks()
        _webhook(self.team, self.user2, host="second.example.com")
        _webhook(self.team, self.user2, host="third.example.com")
        self.run_webhooks()
        # As rows written before the mark: none has it, and the first run was a day earlier.
        for row in self.events(SecurityAction.WEBHOOK_PAUSED):
            row.metadata.pop("cut")
            earlier = timedelta(days=1 if row.target_label == "first.example.com" else 0)
            # Past the log's own append-only guard: this is set-up, not something the app can do.
            models.QuerySet.update(
                SecurityEvent.objects.filter(pk=row.pk),
                metadata=row.metadata,
                ts_created_at=row.ts_created_at - earlier,
            )
        WebhookEndpoint.objects.filter(url__contains="first.").update(
            disabled_at=timezone.now() - timedelta(days=2)
        )

        self.run_webhooks("--notify-only")

        body = mail.outbox[0].body
        self.assertIn("second[.]example[.]com", body)
        self.assertIn("third[.]example[.]com", body)
        self.assertNotIn("first[.]example[.]com", body)

    def test_nothing_to_send_when_support_switched_none_off(self):
        live = _webhook(self.team, self.user2)
        out = self.run_webhooks("--notify-only")
        live.refresh_from_db()
        self.assertTrue(live.is_active)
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

    def reconnect(self):
        McpConnection.objects.filter(pk=self.conn.pk).update(revoked_at=None)
        self.conn.refresh_from_db()

    def test_notify_only_never_disconnects(self):
        team = str(self.team.team_id)
        for args in (("mcp-connection", str(self.conn.id)), ("team-connections", team)):
            out = self._run(*args, "--reason", "x", "--notify-only")
            self.assertIn("nothing to tell", out)
        self.conn.refresh_from_db()
        self.assertIsNone(self.conn.revoked_at)
        self.assertEqual(mail.outbox, [])

    def test_the_owners_own_later_disconnect_is_not_mailed_as_supports(self):
        self._run("mcp-connection", str(self.conn.id), "--reason", "leak")
        self.reconnect()
        revoke_connection(self.conn)
        for flag in ("--notify-only", "--notify"):
            out = self._run("mcp-connection", str(self.conn.id), "--reason", "x", flag)
            self.assertIn("no record that support disconnected it", out)
        self.assertEqual(mail.outbox, [])

    def test_a_teams_resend_leaves_out_what_was_connected_again(self):
        team = str(self.team.team_id)
        second = self.connect(self.user, self.other_app)
        self._run("team-connections", team, "--reason", "leak")
        self.reconnect()
        revoke_connection(self.conn)
        self._run("team-connections", team, "--reason", "send", "--notify-only")
        self.assertEqual([m.to for m in mail.outbox], [[second.user.email]])
        self.assertIn(second.application.name, mail.outbox[0].body)
        self.assertNotIn(self.conn.application.name, mail.outbox[0].body)

    def test_an_app_name_that_looks_like_an_address_is_not_a_link(self):
        self.app.name = "Helper https://help.example.com/x"
        self.app.save(update_fields=["name"])
        self._run("mcp-connection", str(self.conn.id), "--reason", "x", "--notify")
        sent = mail.outbox[0]
        for body in (sent.body, sent.alternatives[0][0]):
            self.assertIn("Helper https[:]//help[.]example[.]com/x", body)
            self.assertNotIn("example.com", body)


class AppNameInCopyTests(SimpleTestCase):
    def _said(self, name: str, kind=support_cutoff_mail.KIND_CONNECTION) -> str:
        message = support_cutoff_mail.build_message(
            mock.Mock(language="en", username="Ben"), kind=kind, labels=[name], when=timezone.now()
        )
        return message["context"]["body"] + message["context"]["ok"]

    def test_dots_of_a_name_that_looks_like_an_address_are_bracketed(self):
        for name, written in (
            ("example.com", "example[.]com"),
            ("www.Example.Com/a.b", "www[.]Example[.]Com/a[.]b"),
            ("Get help at help.example.co", "Get help at help[.]example[.]co"),
            ("k***@mail.example.com", "k***@mail[.]example[.]com"),
            ("192.168.10.1", "192[.]168[.]10[.]1"),
            ("www.3com", "www[.]3com"),
            # Not an address, but a program cannot be told apart from one by its shape.
            ("Node.js", "Node[.]js"),
            ("http://intranet/x", "http[:]//intranet/x"),
            ("пример.рф", "пример[.]рф"),
            ("उदाहरण.भारत", "उदाहरण[.]भारत"),
            ("हिन्दी.com", "हिन्दी[.]com"),
            ("例え。jp", "例え[.]jp"),
            ("example．ｃｏｍ", "example[.]ｃｏｍ"),
            ("exam\u200bple.\u200bcom", "exam\u200bple[.]\u200bcom"),
        ):
            with self.subTest(name=name):
                self.assertIn(f'"{written}"', self._said(name))

    def test_other_names_are_left_as_they_are(self):
        for name in (
            "Claude",
            "Helper 2.1",
            "GPT-4.5 agent",
            "Acme Inc.",
            "Wait... what",
            "Awww. 3 cats",
            "J. K.",
        ):
            with self.subTest(name=name):
                self.assertIn(f'"{name}"', self._said(name))

    def test_each_of_several_apps_is_looked_at_on_its_own(self):
        message = support_cutoff_mail.build_message(
            mock.Mock(language="en", username="Ben"),
            kind=support_cutoff_mail.KIND_CONNECTION,
            labels=["Helper 2.1", "help.example.com"],
            when=timezone.now(),
        )
        self.assertIn(": Helper 2.1, help[.]example[.]com.", message["context"]["body"])

    def test_key_names_and_webhook_hosts_are_written_without_a_link(self):
        self.assertIn('"deploy[.]example[.]com"', self._said("deploy.example.com", "api_key"))
        self.assertIn("hooks[.]example[.]com", self._said("hooks.example.com", "webhook"))

    def test_a_team_name_is_written_without_a_link(self):
        message = support_cutoff_mail.build_message(
            mock.Mock(language="en", username="Ben"),
            kind=support_cutoff_mail.KIND_WEBHOOK,
            labels=["hooks.example.com"],
            when=timezone.now(),
            team_name="reset.example.com",
        )
        self.assertIn("reset[.]example[.]com", message["subject"])
        self.assertIn("reset[.]example[.]com", message["context"]["body"])
        self.assertNotIn("reset.example.com", str(message))

    def test_a_long_name_is_cut_before_its_dots_are_written(self):
        name = "a." + "b" * 74 + ".example.com"
        self.assertIn(f'"a[.]{"b" * 74}[.]exa"', self._said(name))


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
