"""What the people affected by a cut-off see, and what the responder can look up (MIP-4309,
MIP-4311): the holder's own security log, a webhook switched off by support, the webhook and
per-person looks, the takedown dry run and where an alert's mail points."""

from __future__ import annotations

from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.ops_models import OpsAlertKind
from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.models.common.team_models import TeamMembers
from origin.models.common.webhook_models import WebhookEndpoint, generate_secret
from origin.services import ops_alerts
from origin.services.member_roles import EDITOR
from origin.tests.test_base import BaseAPITestCase
from origin.tests.test_mcp_connections import ConnectionsBase
from origin.tests.test_operator_cutoff import CutoffBase, _mint

RECORD = "origin.management.commands.operator_cutoff.record_security_event"
OWN_LOG = "/api/v2/user/security-events/"
TEAM_LOG = "/api/v2/team/security-events/"
WEBHOOKS = "/api/v2/webhooks/"


def _webhook(team, maker, host="hooks.example.com", **fields):
    endpoint = WebhookEndpoint(
        team=team,
        url=f"https://{host}/services/T0/very-secret-path?token=hush",
        events=["task.created"],
        created_by=maker,
        **fields,
    )
    endpoint.set_secret(generate_secret())
    endpoint.save()
    return endpoint


class _Logs(CutoffBase):
    def own_log(self, user):
        self.authenticate(user)
        return self.client.get(OWN_LOG).json()["events"]

    def team_log(self):
        self.authenticate(self.user)
        return self.client.get(TEAM_LOG, {"team_id": str(self.team.team_id)}).json()["events"]

    def seen(self, rows):
        return [(r["action"], r["source"], r["targetLabel"], r["actorLabel"]) for r in rows]


class HolderSeesItTests(_Logs):
    def test_a_revoked_personal_key_is_in_its_holders_log_and_not_the_owners(self):
        key, _ = _mint(self.user2, name="laptop")
        self.run_cmd("api-key", str(key.id), "--reason", "leaked")
        label = f"laptop ({key.prefix})"
        self.assertEqual(
            self.seen(self.own_log(self.user2)),
            [(SecurityAction.OPERATOR_API_KEY_REVOKED, "operator", label, "")],
        )
        # The reason and the operator's name stay with support.
        self.assertEqual(self.own_log(self.user2)[0]["metadata"], {})
        self.assertEqual(self.team_log(), [])

    def test_a_revoked_team_key_is_in_both_logs(self):
        key, _ = _mint(self.user2, team=self.team, name="bot")
        self.run_cmd("api-key", str(key.id), "--reason", "leaked")
        self.assertEqual(len(self.own_log(self.user2)), 1)
        self.assertEqual(
            [r["action"] for r in self.team_log()], [SecurityAction.OPERATOR_API_KEY_REVOKED]
        )

    def test_team_keys_tells_each_holder_and_says_support_in_the_team_log(self):
        mine, _ = _mint(self.user, team=self.team, name="one")
        theirs, _ = _mint(self.user2, team=self.team, name="two")
        self.run_cmd("team-keys", str(self.team.team_id), "--reason", "tenant breach")
        for user, key in ((self.user, mine), (self.user2, theirs)):
            self.assertEqual(
                [(r["targetLabel"], r["source"]) for r in self.own_log(user)],
                [(f"{key.name} ({key.prefix})", "operator")],
            )
        per_key = [r for r in self.team_log() if r["action"] == SecurityAction.API_KEY_REVOKED]
        self.assertEqual({r["source"] for r in per_key}, {"operator"})
        self.assertEqual(len(per_key), 2)

    def test_dry_run_tells_nobody(self):
        key, _ = _mint(self.user2, team=self.team)
        self.run_cmd("api-key", str(key.id), "--reason", "x", "--dry-run")
        self.run_cmd("team-keys", str(self.team.team_id), "--reason", "x", "--dry-run")
        self.assertFalse(SecurityEvent.objects.exists())

    def test_no_row_for_the_holder_means_no_revoke(self):
        key, _ = _mint(self.user2)
        real = __import__(
            "origin.services.security_events", fromlist=["record_security_event"]
        ).record_security_event

        def fail_the_holders(action, **kwargs):
            return None if kwargs.get("target_type") == "user" else real(action, **kwargs)

        with mock.patch(RECORD, side_effect=fail_the_holders):
            with self.assertRaises(CommandError):
                self.run_cmd("api-key", str(key.id), "--reason", "x")
        key.refresh_from_db()
        self.assertIsNone(key.revoked_at)
        self.assertFalse(SecurityEvent.objects.exists())


class DisconnectedAppTests(ConnectionsBase):
    def test_the_members_own_log_says_support_not_that_they_did_it(self):
        call_command(
            "operator_cutoff",
            "mcp-connection",
            str(self.conn.id),
            "--reason",
            "stolen",
            stdout=StringIO(),
        )
        self.authenticate()
        rows = self.client.get(OWN_LOG).json()["events"]
        self.assertEqual(
            [(r["action"], r["source"], r["actorLabel"]) for r in rows],
            [(SecurityAction.MCP_DISCONNECTED, "operator", "")],
        )

    def test_a_disconnect_in_settings_is_still_the_members_own(self):
        response = self.client.delete(f"/api/v2/mcp/connections/{self.conn.id}/")
        self.assertLess(response.status_code, 300)
        row = SecurityEvent.objects.get(action=SecurityAction.MCP_DISCONNECTED)
        self.assertEqual(row.source, SecuritySource.APP)


class WebhooksCommandTests(_Logs):
    def setUp(self):
        super().setUp()
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(member_role=EDITOR)
        self.one = _webhook(self.team, self.user2)
        self.two = _webhook(self.team, self.user, host="other.example.org")

    def active(self):
        return set(WebhookEndpoint.objects.filter(is_active=True).values_list("pk", flat=True))

    def listed(self):
        self.authenticate(self.user)
        body = self.client.get(WEBHOOKS, {"team_id": str(self.team.team_id)}).json()
        return {r["id"]: r for r in body["webhooks"]}

    def test_dry_run_lists_and_changes_nothing_and_never_prints_the_path(self):
        out = self.run_cmd("webhooks", str(self.team.team_id), "--reason", "x", "--dry-run")
        for piece in (str(self.one.pk), str(self.two.pk), "hooks.example.com", "task.created"):
            self.assertIn(piece, out)
        self.assertNotIn("very-secret-path", out)
        self.assertNotIn("hush", out)
        self.assertEqual(self.active(), {self.one.pk, self.two.pk})
        self.assertFalse(SecurityEvent.objects.exists())

    def test_switches_off_and_the_team_log_and_settings_say_support(self):
        self.run_cmd("webhooks", str(self.team.team_id), "--reason", "destination is hostile")
        self.assertEqual(self.active(), set())
        self.assertEqual(
            sorted(self.seen(self.team_log())),
            [
                (SecurityAction.WEBHOOK_PAUSED, "operator", "hooks.example.com", ""),
                (SecurityAction.WEBHOOK_PAUSED, "operator", "other.example.org", ""),
            ],
        )
        self.assertNotIn("hush", self.all_event_text())
        self.assertEqual({r["paused_by"] for r in self.listed().values()}, {"support"})

    def test_a_second_run_records_nothing_more(self):
        self.run_cmd("webhooks", str(self.team.team_id), "--reason", "x")
        before = SecurityEvent.objects.count()
        out = self.run_cmd("webhooks", str(self.team.team_id), "--reason", "x")
        self.assertIn("already clear", out)
        self.assertEqual(SecurityEvent.objects.count(), before)

    def test_no_audit_row_means_nothing_is_switched_off(self):
        with mock.patch(RECORD, return_value=None):
            with self.assertRaises(CommandError):
                self.run_cmd("webhooks", str(self.team.team_id), "--reason", "x")
        self.assertEqual(self.active(), {self.one.pk, self.two.pk})

    def test_an_unknown_team_raises(self):
        with self.assertRaises(CommandError):
            self.run_cmd("webhooks", "00000000-0000-0000-0000-000000000000", "--reason", "x")

    def test_the_reason_a_paused_one_shows(self):
        # By the maker leaving the managers; by hand with no record; and one that is on.
        from origin.services import webhook_reach  # noqa: PLC0415

        TeamMembers.objects.filter(team=self.team, attendee=self.user2).delete()
        with mock.patch("origin.services.webhook_pause_alert.notify_owner"):
            webhook_reach.pause_if_not_managing(self.team.team_id, self.user2.id)
        by_hand = _webhook(self.team, self.user, host="third.example.net", is_active=False)
        WebhookEndpoint.objects.filter(pk=by_hand.pk).update(disabled_at=timezone.now())
        shown = self.listed()
        self.assertEqual(shown[str(self.one.pk)]["paused_by"], "maker")
        self.assertIsNone(shown[str(by_hand.pk)]["paused_by"])
        self.assertIsNone(shown[str(self.two.pk)]["paused_by"])

    def test_find_webhooks_names_the_teams_of_a_host_and_is_audited(self):
        sub = _webhook(self.team, self.user, host="eu.hooks.example.com")
        near = _webhook(self.team, self.user, host="nothooks.example.com")
        dotted = _webhook(self.team, self.user, host="hooks.example.com.")
        out = self.run_cmd("find-webhooks", "Hooks.Example.com", "--reason", "abuse report")
        self.assertIn("3 webhook(s) of 1 team(s)", out)
        self.assertIn(str(dotted.pk), out)
        self.assertIn(str(self.team.team_id), out)
        self.assertIn(str(self.one.pk), out)
        self.assertIn(str(sub.pk), out)
        self.assertNotIn(str(near.pk), out)
        self.assertNotIn("very-secret-path", out)
        row = self.events(SecurityAction.OPERATOR_ACCESS_VIEWED).get()
        self.assertIsNone(row.team_id)
        self.assertEqual(row.metadata["found"], 3)

    def test_find_webhooks_matches_a_host_with_non_english_letters_either_way(self):
        letters = _webhook(self.team, self.user, host="eu.b\u00fccher.example")
        coded = _webhook(self.team, self.user, host="xn--bcher-kva.example")
        for asked in ("B\u00fccher.example", "xn--bcher-kva.example"):
            with self.subTest(asked=asked):
                out = self.run_cmd("find-webhooks", asked, "--reason", "abuse report")
                self.assertIn("2 webhook(s) of 1 team(s)", out)
                self.assertIn(str(letters.pk), out)
                self.assertIn(str(coded.pk), out)

    def test_find_webhooks_still_matches_odd_labels(self):
        under = _webhook(self.team, self.user, host="my_hook.b\u00fccher.example")
        symbol = _webhook(self.team, self.user, host="i\u2764.example")
        for asked, endpoint in (
            ("b\u00fccher.example", under),
            ("xn--bcher-kva.example", under),
            ("xn--i-7iq.example", symbol),
            ("i\u2764.example", symbol),
        ):
            with self.subTest(asked=asked):
                out = self.run_cmd("find-webhooks", asked, "--reason", "abuse report")
                self.assertIn("1 webhook(s) of 1 team(s)", out)
                self.assertIn(str(endpoint.pk), out)

    def test_find_webhooks_refuses_a_port(self):
        with self.assertRaises(CommandError):
            self.run_cmd("find-webhooks", "hooks.example.com:8443", "--reason", "x")

    def test_a_delivery_pass_under_way_stops_at_the_switch_off(self):
        # Two queued rows; the webhook is switched off while the first one is being posted.
        from origin.models.common.webhook_models import WebhookDelivery  # noqa: PLC0415

        WebhookEndpoint.objects.filter(pk=self.two.pk).delete()
        for _ in range(2):
            WebhookDelivery.objects.create(endpoint=self.one, event="task.created", payload={})
        posted = []

        def post(**kwargs):
            posted.append(kwargs["url"])
            self.run_cmd("webhooks", str(self.team.team_id), "--reason", "hostile")
            return 500, "no"

        tick = "origin.management.commands.webhook_deliver_tick"
        with mock.patch(f"{tick}.post_delivery", side_effect=post):
            call_command("webhook_deliver_tick", stdout=StringIO())
        self.assertEqual(len(posted), 1)
        self.one.refresh_from_db()
        # The failed post did not write over the switch-off.
        self.assertEqual(self.one.consecutive_failures, 0)
        self.assertEqual(self.listed()[str(self.one.pk)]["paused_by"], "support")

    def test_find_webhooks_refuses_an_address_and_does_not_echo_it(self):
        with self.assertRaises(CommandError) as caught:
            self.run_cmd("find-webhooks", "https://a.example/secret-bit", "--reason", "x")
        self.assertNotIn("secret-bit", str(caught.exception))
        self.assertFalse(SecurityEvent.objects.exists())

    def test_find_webhooks_prints_nothing_if_the_look_cannot_be_recorded(self):
        out = StringIO()
        with mock.patch(RECORD, return_value=None):
            with self.assertRaises(CommandError):
                call_command(
                    "operator_cutoff",
                    "find-webhooks",
                    "hooks.example.com",
                    "--reason",
                    "x",
                    stdout=out,
                )
        self.assertEqual(out.getvalue(), "")


class ShowUserTests(CutoffBase, ConnectionsBase):
    def test_lists_live_keys_and_apps_and_changes_nothing(self):
        live, raw = _mint(self.user, team=self.team, name="kenji@example.com laptop")
        gone, _ = _mint(self.user, name="old")
        gone.revoke()
        theirs, _ = _mint(self.user2)
        McpConnection.objects.filter(pk=self.conn.pk).update(last_used_at=timezone.now())
        out = self.run_cmd("user", str(self.user.id), "--reason", "looking wider", "--show")
        for piece in (str(live.id), live.prefix, str(self.team.team_id), str(self.conn.pk)):
            self.assertIn(piece, out)
        self.assertIn("last used (to the hour)", out)
        for piece in (str(gone.id), str(theirs.id), raw, "kenji@example.com", self.user.email):
            self.assertNotIn(piece, out)
        live.refresh_from_db()
        self.assertIsNone(live.revoked_at)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_the_look_is_audited_in_a_row_the_person_does_not_see(self):
        self.run_cmd("user", str(self.user.id), "--reason", "x", "--show")
        row = self.events(SecurityAction.OPERATOR_ACCESS_VIEWED).get()
        self.assertIsNone(row.team_id)
        self.authenticate(self.user)
        self.assertEqual(self.client.get(OWN_LOG).json()["events"], [])

    def test_prints_nothing_if_the_look_cannot_be_recorded(self):
        out = StringIO()
        with mock.patch(RECORD, return_value=None):
            with self.assertRaises(CommandError):
                call_command(
                    "operator_cutoff",
                    "user",
                    str(self.user.id),
                    "--reason",
                    "x",
                    "--show",
                    stdout=out,
                )
        self.assertEqual(out.getvalue(), "")


class TakedownDryRunTests(BaseAPITestCase):
    SKILL = "00000000-0000-0000-0000-000000000000"

    def command(self, *args):
        out = StringIO()
        call_command("skills_moderate", "--takedown", self.SKILL, *args, stdout=out)
        return out.getvalue()

    def staff(self):
        return get_user_model().objects.create_user(
            username="oncall", email="oncall@example.com", password="x" * 12, is_staff=True
        )

    def test_says_when_there_is_no_staff_account(self):
        self.assertIn("No staff account exists", self.command())

    def test_refuses_an_operator_the_real_run_would_refuse(self):
        with self.assertRaisesMessage(CommandError, "Staff accounts that can decide: 0"):
            self.command("--operator", "nobody")
        self.staff()
        with self.assertRaisesMessage(CommandError, "Staff accounts that can decide: 1"):
            self.command("--operator", self.user.username)

    def test_says_a_staff_operator_can_decide(self):
        self.staff()
        out = self.command("--operator", "oncall")
        self.assertIn("Dry run", out)
        self.assertIn("can decide", out)
        self.assertNotIn("No staff account", self.command())


@override_settings(OPS_RUNBOOK_URL="https://docs.example/ALERTS.md")
class AlertLinkTests(SimpleTestCase):
    def link(self, key, **detail):
        return ops_alerts.runbook_url(OpsAlertKind.SECURITY, key=key, detail=detail).split("#")[1]

    def test_each_security_alert_links_its_own_section(self):
        self.assertEqual(self.link("skill:1", skill_id="1"), "skill-moderation")
        read = SecurityAction.ALERT_READ_VOLUME
        self.assertEqual(self.link(f"security:{read}:key:1", action=read), "unusual-read-volume")
        self.assertEqual(
            self.link(f"security:{read}.session:user:1", action=read),
            "a-signed-in-session-reads-very-much",
        )
        self.assertEqual(
            self.link("security:alert.export:user:1", action=SecurityAction.ALERT_EXPORT),
            "security-alerts",
        )
        for action, anchor in (
            ("alert.ops_command_unlisted", "operator-ran-a-command-outside-the-allowlist"),
            ("alert.unauthenticated_burst", "burst-of-unauthenticated-requests"),
            ("alert.new_address", "use-from-a-new-address"),
        ):
            self.assertEqual(self.link(f"security:{action}:ip:-", action=action), anchor)
        self.assertEqual(self.link("daily_total:demo"), "a-daily-total-is-used-up")
        self.assertEqual(self.link("password_breach.unreachable"), "a-check-was-skipped")
        self.assertEqual(self.link("turnstile.unreachable"), "a-check-was-skipped")
