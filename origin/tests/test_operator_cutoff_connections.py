"""`operator_cutoff` for connected AI apps (MIP-2638), and `--show`.

A real token from the real OAuth flow stops working on its next call; the operator's row is
written; a second run says already revoked; a dry run and a failed audit write change nothing; no
email reaches the output or the log.
"""

from __future__ import annotations

import uuid
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from oauth2_provider.models import AccessToken, Application, RefreshToken

from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.models.common.team_models import TeamMaster
from origin.tests.test_mcp_connections import ConnectionsBase
from origin.tests.test_mcp_oauth_flow import FlowBase

OPERATOR = "alice-oncall"
RECORD = "origin.management.commands.operator_cutoff.record_security_event"


class _Run:
    def setUp(self):
        super().setUp()
        patcher = mock.patch(
            "origin.management.commands.operator_cutoff.getpass.getuser", return_value=OPERATOR
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cmd(self, *args):
        out = StringIO()
        call_command("operator_cutoff", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def operator_events(self, action=None):
        qs = SecurityEvent.objects.filter(source=SecuritySource.OPERATOR)
        return qs.filter(action=action) if action else qs


class TestATokenStopsWorking(_Run, FlowBase):
    def test_the_next_call_is_401_and_the_refresh_token_is_dead(self):
        tokens = self.tokens()
        self.assertEqual(self.mcp(tokens["access_token"]).status_code, 200)
        out = self.run_cmd("mcp-connection", str(self.connection().id), "--reason", "stolen token")
        self.assertEqual(self.mcp(tokens["access_token"]).status_code, 401)
        self.assertEqual(self.refresh(tokens["refresh_token"]).status_code, 400)
        self.assertFalse(AccessToken.objects.filter(user=self.user).exists())
        self.assertFalse(RefreshToken.objects.filter(user=self.user).exists())
        row = self.operator_events(SecurityAction.OPERATOR_MCP_CONNECTION_REVOKED).get()
        self.assertEqual(row.actor_label, f"operator:{OPERATOR}")
        self.assertIsNone(row.actor_id)
        self.assertEqual(
            (row.target_type, row.target_id), ("mcp_connection", str(self.connection().id))
        )
        self.assertEqual(row.team_id, self.team.team_id)
        self.assertEqual(row.metadata["reason"], "stolen token")
        self.assertEqual(row.metadata["owner_id"], str(self.user.id))
        self.assertIn(str(row.event_id), out)
        self.assertNotIn(self.user.email, out)
        # The member's own log says it ended, and by whom.
        disconnected = SecurityEvent.objects.get(action=SecurityAction.MCP_DISCONNECTED)
        self.assertEqual(disconnected.metadata, {"by": "operator"})

    def test_show_gives_the_addresses_a_use_was_logged_from_and_no_email(self):
        tokens = self.tokens()
        self.client.defaults["REMOTE_ADDR"] = "203.0.113.7"
        self.mcp(tokens["access_token"])
        out = self.run_cmd(
            "mcp-connection", str(self.connection().id), "--reason", "triage", "--show"
        )
        self.assertIn("203.0.113.7", out)
        self.assertIn(str(self.user.id), out)
        self.assertIn(str(self.team.team_id), out)
        self.assertIn("scope: write", out)
        self.assertNotIn(self.user.email, out)
        self.assertNotIn(tokens["access_token"], out)
        self.assertTrue(self.connection().is_active)
        self.assertEqual(self.mcp(tokens["access_token"]).status_code, 200)


class TestOneConnection(_Run, ConnectionsBase):
    def test_dry_run_changes_and_writes_nothing(self):
        self.tokens(self.user, self.app, "x")
        before = SecurityEvent.objects.count()
        out = self.run_cmd("mcp-connection", str(self.conn.id), "--reason", "r", "--dry-run")
        self.assertTrue(out.startswith("[dry-run]"))
        self.conn.refresh_from_db()
        self.assertTrue(self.conn.is_active)
        self.assertEqual(self.counts(self.user, self.app), (1, 1, 1))
        self.assertEqual(SecurityEvent.objects.count(), before)

    def test_a_second_run_says_already_revoked_and_adds_nothing(self):
        self.run_cmd("mcp-connection", str(self.conn.id), "--reason", "first")
        before = SecurityEvent.objects.count()
        out = self.run_cmd("mcp-connection", str(self.conn.id), "--reason", "second")
        self.assertIn("already revoked", out)
        self.assertEqual(SecurityEvent.objects.count(), before)

    def test_no_audit_row_means_no_cutoff(self):
        self.tokens(self.user, self.app, "x")
        with mock.patch(RECORD, return_value=None):
            with self.assertRaises(CommandError):
                self.run_cmd("mcp-connection", str(self.conn.id), "--reason", "r")
        self.conn.refresh_from_db()
        self.assertTrue(self.conn.is_active)
        self.assertEqual(self.counts(self.user, self.app), (1, 1, 1))

    def test_only_that_connection_ends(self):
        other = self.connect(self.user, self.other_app)
        theirs = self.connect(self.user2, self.app)
        self.run_cmd("mcp-connection", str(self.conn.id), "--reason", "r")
        for conn in (other, theirs):
            conn.refresh_from_db()
            self.assertTrue(conn.is_active)

    def test_an_unknown_or_malformed_id_raises_and_writes_nothing(self):
        for value in (str(uuid.uuid4()), "not-a-uuid"):
            with self.assertRaises(CommandError):
                self.run_cmd("mcp-connection", value, "--reason", "r")
        self.assertEqual(self.operator_events().count(), 0)

    def test_show_and_dry_run_cannot_be_mixed(self):
        with self.assertRaises(CommandError):
            self.run_cmd(
                "mcp-connection", str(self.conn.id), "--reason", "r", "--show", "--dry-run"
            )

    def test_show_is_audited_in_a_row_no_member_sees(self):
        self.run_cmd("mcp-connection", str(self.conn.id), "--reason", "triage", "--show")
        row = self.operator_events(SecurityAction.OPERATOR_ACCESS_VIEWED).get()
        self.assertIsNone(row.team_id)
        self.assertIsNone(row.actor_id)
        self.assertEqual(row.target_id, str(self.conn.id))
        self.assertEqual(row.metadata["reason"], "triage")

    def test_show_prints_nothing_if_the_look_cannot_be_recorded(self):
        out = StringIO()
        with mock.patch(RECORD, return_value=None):
            with self.assertRaises(CommandError):
                call_command(
                    "operator_cutoff",
                    "mcp-connection",
                    str(self.conn.id),
                    "--reason",
                    "r",
                    "--show",
                    stdout=out,
                )
        self.assertEqual(out.getvalue(), "")

    def test_an_apps_own_name_cannot_print_an_address_or_control_characters(self):
        Application.objects.filter(pk=self.app.pk).update(name="x@evil.example\x1b[2J")
        out = self.run_cmd("mcp-connection", str(self.conn.id), "--reason", "r", "--show")
        self.assertNotIn("\x1b", out)
        self.assertNotIn("x@evil.example", out)


class TestTeamConnections(_Run, ConnectionsBase):
    def setUp(self):
        super().setUp()
        self.elsewhere = self.team_of(self.user)
        self.theirs = self.connect(self.user2, self.app)
        self.wide = self.connect(
            self.user,
            self.other_app,
            team_ids=[str(self.elsewhere.team_id), str(self.team.team_id)],
            default_team=self.elsewhere,
        )
        self.unrelated_app = self.make_app("zed", "Zed")
        self.unrelated = self.connect(
            self.user,
            self.unrelated_app,
            team_ids=[str(self.elsewhere.team_id)],
            default_team=self.elsewhere,
        )

    def _live(self, conn):
        return McpConnection.objects.get(pk=conn.pk).is_active

    def test_every_connection_granting_the_team_ends_whole(self):
        self.tokens(self.user, self.other_app, "w")
        out = self.run_cmd("team-connections", str(self.team.team_id), "--reason", "tenant breach")
        self.assertFalse(self._live(self.conn))
        self.assertFalse(self._live(self.theirs))
        self.assertFalse(self._live(self.wide))
        self.assertTrue(self._live(self.unrelated))
        self.assertEqual(self.counts(self.user, self.other_app), (0, 0, 0))
        self.assertIn("1 also grant other teams", out)
        row = self.operator_events(SecurityAction.OPERATOR_TEAM_CONNECTIONS_REVOKED).get()
        self.assertEqual(row.team_id, self.team.team_id)
        self.assertEqual(row.metadata["connections_revoked"], 3)
        self.assertEqual(row.metadata["also_granted_other_teams"], 1)
        self.assertEqual(
            set(row.metadata["connection_ids"]),
            {str(self.conn.id), str(self.theirs.id), str(self.wide.id)},
        )
        self.assertNotIn(self.user.email, out)
        self.assertNotIn(self.user2.email, out)

    def test_dry_run_and_second_run(self):
        before = SecurityEvent.objects.count()
        out = self.run_cmd("team-connections", str(self.team.team_id), "--reason", "r", "--dry-run")
        self.assertTrue(out.startswith("[dry-run]"))
        self.assertTrue(self._live(self.conn))
        self.assertEqual(SecurityEvent.objects.count(), before)
        self.run_cmd("team-connections", str(self.team.team_id), "--reason", "r")
        written = self.operator_events().count()
        out = self.run_cmd("team-connections", str(self.team.team_id), "--reason", "r")
        self.assertIn("already clear", out)
        self.assertEqual(self.operator_events().count(), written)

    def test_no_audit_row_means_no_connection_ends(self):
        with mock.patch(RECORD, return_value=None):
            with self.assertRaises(CommandError):
                self.run_cmd("team-connections", str(self.team.team_id), "--reason", "r")
        self.assertTrue(self._live(self.conn))
        self.assertTrue(self._live(self.theirs))

    def test_an_unknown_team_raises(self):
        self.assertFalse(TeamMaster.objects.filter(team_id=(gone := uuid.uuid4())).exists())
        with self.assertRaises(CommandError):
            self.run_cmd("team-connections", str(gone), "--reason", "r")
