"""`operator_access_report` (MIP-2640): counts of what one key or app did, ids only, audited."""

from __future__ import annotations

import uuid
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from origin.models.common.agent_call_models import AgentCall
from origin.models.common.api_key_models import SCOPE_READ, ApiKey
from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.tests.test_mcp_endpoint import McpBase

OPERATOR = "alice-oncall"
RECORD = "origin.management.commands.operator_access_report.record_security_event"


class ReportBase(McpBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        for target, value in (
            ("origin.management.commands.operator_cutoff.getpass.getuser", OPERATOR),
        ):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict("os.environ", {"AGENT_CALL_LOG": "1"})
        env.start()
        self.addCleanup(env.stop)
        self._key(scope=SCOPE_READ)
        self.key = ApiKey.objects.get(user=self.user)

    def report(self, *args):
        out = StringIO()
        call_command("operator_access_report", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def key_report(self, *args):
        return self.report("api-key", str(self.key.id), "--reason", "leaked", *args)

    def row(self, *, tool="get_task", targets=(("task", "1"),), ago=0, outcome="ok", **kw):
        return AgentCall.objects.create(
            ts=timezone.now() - timedelta(hours=ago),
            user=self.user,
            credential_kind="api_key",
            credential_id=str(kw.pop("credential", self.key.id)),
            tool=tool,
            op=kw.pop("op", "read"),
            outcome=outcome,
            targets=[{"type": t, "id": i} for t, i in targets],
            **kw,
        )


class RealCallsTests(ReportBase):
    def test_a_real_mcp_read_is_in_the_report_with_its_id_and_no_text(self):
        self.client.defaults["REMOTE_ADDR"] = "203.0.113.5"
        for _ in range(2):
            self._rpc("tools/call", {"name": "get_task", "arguments": {"task_id": "WRD-7"}})
        out = self.key_report()
        self.assertIn("get_task  ok  1  2", out)  # one row, read twice
        self.assertRegex(out, r"task: 1 ids, 1 rows")
        self.assertIn("api_key.used", out)
        self.assertIn("203.0.113.5", out)
        self.assertIn(str(self.user.id), out)
        for secret in ("Fix the login redirect", self.user.email, self.key.prefix):
            self.assertNotIn(secret, out)


class CountsTests(ReportBase):
    def test_counts_by_hour_tool_outcome_and_kind(self):
        self.row(targets=(("task", "1"),), count=3, result_chars=100)
        self.row(targets=(("task", "2"),), ago=2)
        self.row(tool="get_note", targets=(("note", "task:9"),))
        self.row(tool="update_task", op="write", outcome="refused_scope", targets=(("task", "1"),))
        self.row(tool="search_workspace", op="search", targets=(), count=8)
        out = self.key_report()
        self.assertIn("5 rows", out)
        self.assertIn("get_task  ok  2  4", out)
        self.assertIn("update_task  refused_scope  1  1", out)
        self.assertIn("search_workspace  ok  1  1", out)  # hits are not reads
        self.assertIn("task: 2 ids, 3 rows", out)
        self.assertIn("note: 1 ids, 1 rows", out)
        self.assertIn("1, 2", out)
        self.assertIn("task:9", out)
        hours = [ln for ln in out.splitlines() if ln.strip().startswith(("20",))]
        self.assertGreaterEqual(len(hours), 2)

    def test_only_this_credential_and_only_the_window(self):
        self.row(targets=(("task", "11"),))
        self.row(targets=(("task", "22"),), credential=uuid.uuid4())
        self.row(targets=(("task", "33"),), ago=24 * 10)
        out = self.key_report()
        self.assertIn("1 rows", out)
        self.assertNotIn("22", out.split("items named")[1].split("Security log")[0])
        self.assertNotIn("33", out.split("items named")[1].split("Security log")[0])
        older = self.key_report("--since", "2000-01-01")
        self.assertIn("2 rows", older)
        with self.assertRaises(CommandError):
            self.key_report("--since", "2030-01-01", "--until", "2029-01-01")
        with self.assertRaises(CommandError):
            self.key_report("--since", "yesterday")

    def test_it_says_what_it_cannot_tell(self):
        out = self.key_report()
        self.assertIn("Not covered:", out)
        self.assertIn("REST v1 reads", out)
        self.assertIn("assume everything the credential's owner could see", out)

    def test_by_prefix_and_for_a_key_whose_row_is_gone(self):
        self.row()
        self.assertIn(str(self.key.id), self.report("api-key", self.key.prefix, "--reason", "r"))
        gone = self.key.id
        self.key.delete()
        out = self.report("api-key", str(gone), "--reason", "r")
        self.assertIn("the row no longer exists", out)
        self.assertIn("1 rows", out)

    def test_an_unknown_id_with_nothing_recorded_raises(self):
        for kind in ("api-key", "mcp-connection"):
            with self.assertRaises(CommandError):
                self.report(kind, str(uuid.uuid4()), "--reason", "r")


class AuditTests(ReportBase):
    def test_the_look_is_recorded_on_no_team(self):
        self.key_report()
        row = SecurityEvent.objects.get(action=SecurityAction.OPERATOR_ACCESS_VIEWED)
        self.assertEqual(row.source, SecuritySource.OPERATOR)
        self.assertEqual(row.actor_label, f"operator:{OPERATOR}")
        self.assertIsNone(row.team_id)
        self.assertEqual(row.target_id, str(self.key.id))
        self.assertEqual(row.metadata["view"], "report")
        self.assertEqual(row.metadata["reason"], "leaked")

    def test_no_audit_row_means_no_report(self):
        out = StringIO()
        with mock.patch(RECORD, return_value=None):
            with self.assertRaises(CommandError):
                call_command(
                    "operator_access_report",
                    "api-key",
                    str(self.key.id),
                    "--reason",
                    "r",
                    stdout=out,
                )
        self.assertEqual(out.getvalue(), "")

    def test_a_reason_is_required_and_nothing_else_changes(self):
        with self.assertRaises(CommandError):
            self.report("api-key", str(self.key.id))
        with self.assertRaises(CommandError):
            self.report("api-key", str(self.key.id), "--reason", "  ")
        self.key_report()
        self.key.refresh_from_db()
        self.assertIsNone(self.key.revoked_at)
