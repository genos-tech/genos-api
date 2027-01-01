"""MIP-3293: `agents_recently_on_it` through the real MCP stack leaves the caller's own session out."""

from __future__ import annotations

import json
import os
from unittest import mock

from django.core.cache import cache

from origin.models.common.agent_call_models import AgentCall
from origin.services import agent_calls
from origin.tests.test_mcp_endpoint import McpBase

SID = "Mcp-Session-Id"
WINDOW = "X-Genos-Session"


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


class TestNamedWindows(PresenceSessionBase):
    """MIP-4240: two windows of one client on one key name themselves (`X-Genos-Session`)."""

    def _as(self, window, name, arguments, sid=None):
        headers = {WINDOW: window} if window is not None else {}
        if sid:
            headers[SID] = sid
        res = self._rpc("tools/call", {"name": name, "arguments": arguments}, headers=headers)
        return self._tool_text(res)[0]

    def _comment(self, window, sid=None):
        self._as(window, "add_comment", {"task_id": "WRD-7", "body_text": "hello"}, sid)

    def _seen_by(self, window, sid=None):
        text = self._as(window, "get_task", {"task_id": "WRD-7"}, sid)
        body, _ = json.JSONDecoder().raw_decode(text[text.index("\n{") + 1 :])
        return [(r["last_op"], r["is_you"]) for r in body.get("agents_recently_on_it") or []]

    def test_two_windows_see_each_other_and_not_themselves(self):
        self._comment("win-a")
        self.assertEqual(self._seen_by("win-a"), [])
        # A window's row is its newest call on the task: A's is the read just above.
        self.assertEqual(self._seen_by("win-b"), [("read", True)])
        # B has only read: A is told about that read.
        self.assertEqual(self._seen_by("win-a"), [("read", True)])
        self.assertEqual(self._seen_by("win-b"), [("read", True)])

    def test_a_window_stays_itself_over_a_quiet_gap_and_without_a_cache(self):
        self._comment("win-a")
        cache.clear()  # what 20 quiet minutes do to a synthetic session
        self.assertEqual(self._seen_by("win-a"), [])
        broken = mock.MagicMock()
        broken.get.side_effect = RuntimeError("down")
        broken.add.side_effect = RuntimeError("down")
        with mock.patch.object(agent_calls, "cache", broken):
            self.assertEqual(self._seen_by("win-a"), [])
            self.assertEqual(self._seen_by("win-b"), [("read", True)])

    def test_a_window_that_was_quiet_in_between_is_one_row(self):
        self._comment("win-a")
        cache.clear()  # its next call starts a new run of the same window
        self._comment("win-a")
        first, second = (c.run_id for c in AgentCall.objects.order_by("ts"))
        self.assertNotEqual(first, second)
        self.assertEqual(agent_calls.named_window(first), agent_calls.named_window(second))
        self.assertEqual(self._seen_by("win-b"), [("write", True)])

    def test_a_named_window_is_not_told_about_unnamed_calls_of_its_key(self):
        # The same window before it had a name (a plugin reload), or a session id it sent then.
        self._comment(None)
        self._comment(None, sid="s1")
        self.assertEqual(self._seen_by("win-a"), [])

    def test_an_unnamed_caller_is_told_as_before(self):
        self._comment("win-a")
        self.assertEqual(self._seen_by(None), [])
        self.assertEqual(self._seen_by(""), [])
        self.assertEqual(self._seen_by(None, sid="s1"), [])

    def test_the_same_name_on_another_key_is_another_session(self):
        self._comment("win-a")
        self._key()
        self.assertEqual(self._seen_by("win-a"), [("write", True)])

    def test_task_lists_mark_the_other_window_only(self):
        self._comment("win-a")
        project = {"project_id": self.project.project_id}

        def listed(window):
            return self._as(window, "list_tasks", project)

        self.assertNotIn("you (other session)", listed("win-a"))
        self.assertIn("you (other session)", listed("win-b"))

    def test_the_name_is_not_stored(self):
        self._comment("private-window-name")
        run = AgentCall.objects.get().run_id
        self.assertTrue(agent_calls.named_window(run))
        self.assertEqual(len(run), 32)
        self.assertNotIn("private", run)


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
