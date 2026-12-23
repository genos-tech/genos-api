"""Claude Code gets the Claude mark, by sign-in and with an API key (Ken, 2026-12-08).

It runs on the member's machine, so there is no official callback to prove it by. What counts, and
what it costs, is in `services/mcp_client_family.py`.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from origin.models.chat.unified_models import Activity, ActivityType
from origin.models.common.agent_call_models import APP_OTHER
from origin.models.task.task_activity_models import TaskActivity
from origin.services import agent_calls, inbox_via, message_via
from origin.services.mcp_client_family import app_family, user_agent_family
from origin.tests.test_mcp_endpoint import McpBase
from origin.tests.test_mcp_oauth_flow import FlowBase
from origin.tests.test_via_app_family import client
from origin.views.public.mcp.via_privacy import via_for_viewer

NAME = "Claude Code (plugin:genos:genos)"
LOOPBACK = "http://localhost:8123/callback"
USER_AGENT = "claude-code/2.1.337 (claude-vscode, agent-sdk/0.3.337)"


class TheClient(unittest.TestCase):
    def test_claude_code_on_a_loopback_redirect(self):
        for name in (NAME, "Claude Code", "Claude Code (genos)"):
            for uri in (
                LOOPBACK,
                "http://127.0.0.1:50000/callback",
                "http://[::1]:50000/callback",
                "http://localhost/callback",
            ):
                self.assertEqual(app_family(client(uri, name=name)), "claude", (name, uri))

    def test_the_name_earns_nothing_with_any_redirect_that_leaves_the_machine(self):
        for uris in (
            ("https://evil.example/cb",),
            (LOOPBACK, "https://evil.example/cb"),
            ("http://localhost.evil.example/cb",),
            ("http://localhost@evil.example/cb",),
            ("http://127.0.0.1.evil.example/cb",),
            ("https://localhost/cb",),
        ):
            self.assertIsNone(app_family(client(*uris, name=NAME)), uris)

    def test_other_names_on_a_loopback_redirect_earn_nothing(self):
        for name in ("Claude", "claude code", "Claude Code Evil", "My Claude Code", "", None):
            self.assertIsNone(app_family(client(LOOPBACK, name=name)), name)

    def test_its_metadata_document(self):
        doc = "https://claude.ai/oauth/claude-code-client-metadata"
        self.assertEqual(app_family(client(LOOPBACK, name="x", client_id=doc)), "claude")

    def test_the_user_agent(self):
        self.assertEqual(user_agent_family(USER_AGENT), "claude")
        for ua in (None, "", "curl/8.0", "Claude-User", "my-claude-code/1", "claude-code", 5):
            self.assertIsNone(user_agent_family(ua), ua)


class SignedIn(FlowBase):
    def test_a_write_is_stamped_claude(self):
        self.client_id = self.register(client_name=NAME, redirect_uris=[LOOPBACK])
        code = self.consent(params=self.authorize_params(redirect_uri=LOOPBACK))
        res = self.token(code=code, redirect_uri=LOOPBACK)
        self.assertEqual(res.status_code, 200, res.content)
        token = res.json()["access_token"]
        self._tool_text(self.call(token, "add_comment", {"task_id": "WRD-7", "body_text": "hi"}))
        via = TaskActivity.objects.filter(action_type="comment_added").latest("pk").metadata["via"]
        self.assertEqual((via["kind"], via["app"]), ("oauth", "claude"))


class WithAnApiKey(McpBase):
    def comment(self, user_agent):
        self._key()
        headers = {"user-agent": user_agent} if user_agent else None
        self._result(
            self._call("add_comment", {"task_id": "WRD-7", "body_text": "hi"}, headers=headers)
        )
        row = TaskActivity.objects.filter(action_type="comment_added").latest("pk")
        notice = Activity.objects.filter(activity_type=ActivityType.AI_APP).latest("ts_created_at")
        return row.metadata["via"], notice.meta

    def test_claude_code_is_stamped_on_the_history_row_and_the_notice(self):
        via, meta = self.comment(USER_AGENT)
        self.assertEqual((via["kind"], via["app"]), ("api_key", "claude"))
        self.assertEqual(meta["appFamily"], "claude")

    def test_history_read_by_an_agent_does_not_carry_the_family(self):
        self.comment(USER_AGENT)
        res = self._call("get_task_history", {"task_id": "WRD-7"})
        history = self._result(res)["structuredContent"]["history"]
        vias = [h["via"] for h in history if h["via"].get("kind") == "api_key"]
        self.assertTrue(vias)
        self.assertFalse([v for v in vias if "app" in v], vias)

    def test_the_call_log_does_not_split_a_key_by_app(self):
        key = SimpleNamespace(kind="api_key", id="k", via=lambda: {"app": "claude"})
        self.assertEqual(agent_calls._credential_facts(key)[2], APP_OTHER)

    def test_any_other_caller_is_not(self):
        via, meta = self.comment("python-httpx/0.28")
        self.assertNotIn("app", via)
        self.assertNotIn("appFamily", meta)


class WhatOthersRead(unittest.TestCase):
    KEY = {"kind": "api_key", "key_id": "k", "key_name": "laptop", "key_prefix": "p"}

    def test_a_colleague_reads_the_family_and_nothing_of_the_key(self):
        self.assertEqual(
            via_for_viewer({**self.KEY, "app": "claude"}, "owner", "colleague"),
            {"kind": "api_key", "app": "claude"},
        )

    def test_messages_keep_the_family_or_else_the_kind_alone(self):
        kept = message_via.for_wire({"via": {"kind": "api_key", "app": "claude"}})
        self.assertEqual(kept, {"via": {"kind": "api_key", "app": "claude"}})
        self.assertEqual(message_via.for_wire({"via": self.KEY}), {"via": {"kind": "api_key"}})

    def test_the_inbox_is_stamped_only_with_a_family(self):
        from origin.middleware.current_user import via_override  # noqa: PLC0415

        with via_override({**self.KEY, "app": "claude"}):
            self.assertEqual(inbox_via.connected_app_via(), {"kind": "api_key", "app": "claude"})
        with via_override(self.KEY):
            self.assertIsNone(inbox_via.connected_app_via())
