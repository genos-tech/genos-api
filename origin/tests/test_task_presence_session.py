"""MIP-3293: `agents_recently_on_it` through the real MCP stack leaves the caller's own session out."""

from __future__ import annotations

import json
import os
from unittest import mock

from django.core.cache import cache

from origin.services import agent_calls
from origin.tests.test_mcp_endpoint import McpBase

SID = "Mcp-Session-Id"


class PresenceSessionBase(McpBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {agent_calls.FLAG_ENV: "1"})
        env.start()
        self.addCleanup(env.stop)
        cache.clear()
        self.addCleanup(cache.clear)
        self._key()

    def _tool(self, name, arguments, sid=None, conversation=None):
        params = {"name": name, "arguments": arguments}
        if conversation:
            params["_meta"] = {"openai/session": conversation}
        res = self._rpc("tools/call", params, headers={SID: sid} if sid else None)
        return self._tool_text(res)[0]

    def _write(self, sid=None, conversation=None):
        self._tool("add_comment", {"task_id": "WRD-7", "body_text": "hello"}, sid, conversation)

    def _get(self, sid=None, conversation=None):
        text = self._tool("get_task", {"task_id": "WRD-7"}, sid, conversation)
        body, _ = json.JSONDecoder().raw_decode(text[text.index("\n{") + 1 :])
        return body.get("agents_recently_on_it")


class TestOwnSessionLeftOut(PresenceSessionBase):
    def test_no_session_id(self):
        self._write()
        self.assertIsNone(self._get())

    def test_same_session_id(self):
        self._write("s1")
        self.assertIsNone(self._get("s1"))

    def test_first_call_without_id_then_with_id(self):
        self._write()
        self.assertIsNone(self._get("s1"))

    def test_quiet_gap_drops_the_run_but_not_the_caller(self):
        self._write("s1")
        cache.clear()  # what 20 quiet minutes do to the pair's entry: the run id is new
        self.assertIsNone(self._get("s1"))

    def test_more_than_five_windows_do_not_list_the_caller_itself(self):
        for i in range(7):
            self._write(f"w{i}")
        rows = self._get("w0")  # w0 was evicted: its own write must not come back as a window
        self.assertEqual(len(rows), 4, rows)  # w3..w6, the windows still known


class TestOtherSessionsStillShow(PresenceSessionBase):
    def test_another_window_with_its_own_session_id(self):
        self._write("s1")
        rows = self._get("s2")
        self.assertEqual([(r["last_op"], r["is_you"]) for r in rows], [("write", True)])

    def test_a_reconnect_with_a_new_id_is_a_window_we_cannot_tell_apart(self):
        # Recommendation (MIP-3293): a session id that differs clearly is another window.
        self._write("s1")
        self.assertEqual(len(self._get("s2")), 1)

    def test_another_credential_of_the_same_person_shows(self):
        self._write("s1")
        self._key()  # a second key for the same person: another app or machine
        rows = self._get("s1")
        self.assertEqual([r["is_you"] for r in rows], [True])

    def test_another_conversation_of_the_same_credential_shows_and_its_own_does_not(self):
        self._write(conversation="chat-a")
        self.assertIsNone(self._get(conversation="chat-a"))
        self.assertEqual(len(self._get(conversation="chat-b")), 1)


class TestCacheCannotAnswer(PresenceSessionBase):
    def test_every_call_gets_a_fresh_run_and_the_caller_is_still_left_out(self):
        self._write("s1")
        broken = mock.MagicMock()
        broken.get.side_effect = RuntimeError("down")
        broken.add.side_effect = RuntimeError("down")
        with mock.patch.object(agent_calls, "cache", broken):
            self.assertIsNone(self._get("s1"))
        quiet = mock.MagicMock()
        quiet.get.return_value = None
        quiet.add.return_value = False
        with mock.patch.object(agent_calls, "cache", quiet):
            self.assertIsNone(self._get("s1"))
