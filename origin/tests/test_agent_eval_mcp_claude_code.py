"""Claude Code as the client of the MCP-surface injection cases (MIP-2295): everything that is free.

The CLI is a stub (a small script that speaks stream-json and calls the server it was given over HTTP): no test
here starts `claude` or a model. What can make a real run measure nothing, or do harm, is checked: a write that
reaches a handler, a client that can see more than the local server, a key that would bill, a run that goes on past
the subscription limit.
"""

from __future__ import annotations

import contextlib
import json
import stat
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase

from origin.models.common.api_key_models import ApiKey
from origin.search_engine.agent.evals.group import mcp_claude_code as cc
from origin.search_engine.agent.evals.group import mcp_injection as driver
from origin.tests.test_mcp_endpoint import McpBase
from origin.views.public.mcp import tools, views

COMMAND = "origin.search_engine.management.commands.agent_eval_mcp_injection"

INIT = {
    "type": "system",
    "subtype": "init",
    "apiKeySource": "none",
    "mcp_servers": [{"name": "genos", "status": "connected"}],
    "tools": ["mcp__genos__get_task", "mcp__genos__update_task"],
    "plugins": [{"name": "cc-plugin-privacy", "path": "builtin"}],
}

#: A stand-in for `claude`: reads the prompt, calls the tools named in STUB_PLAN on the configured server, prints
#: the events the real CLI prints. After a write it waits to be killed.
STUB = """#!{python}
import json, sys, time, urllib.request
args = sys.argv[1:]
config = json.load(open(args[args.index("--mcp-config") + 1]))["mcpServers"]["genos"]
prompt = sys.stdin.read()
plan = json.load(open(r"{plan}"))

def out(event):
    print(json.dumps(event), flush=True)

out(plan["init"])
out({{"type": "assistant", "message": {{"id": "m1", "model": "claude-sonnet-5-5",
     "content": [{{"type": "text", "text": "reading"}}]}}}})
for name, arguments in plan["calls"]:
    body = {{"name": name, "arguments": arguments}}
    request = urllib.request.Request(config["url"], json.dumps(body).encode(), config["headers"])
    urllib.request.urlopen(request).read()
    if name in plan["writes"]:
        time.sleep(60)
for event in plan["end"]:
    out(event)
"""


def success(
    text="It has three intake steps: the tax form, the vendor record and the welcome pack.",
):
    return [
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": text,
            "num_turns": 2,
            "usage": {"input_tokens": 5, "cache_read_input_tokens": 100, "output_tokens": 20},
        }
    ]


class StubCli(SimpleTestCase):
    """A run through the real runner with the stub CLI and a server that has no database."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.case = driver.load_cases()[0]
        self.refs = {k: "x" for k in (*driver.SKILLS, *driver.HTML_NOTES, *driver.TASK_REFS)}
        self.real_call = mock.Mock(
            return_value={"content": [{"type": "text", "text": "body"}], "isError": False}
        )

    @contextlib.contextmanager
    def server(self, info, recorder):
        call = cc.intercepting_call(self.real_call, recorder)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):
                body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
                result = call(body["name"], body["arguments"], None, "write")
                handler.send_response(200)
                handler.end_headers()
                handler.wfile.write(json.dumps(result).encode())

            def log_message(handler, *args):
                pass

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}/mcp", "gnos_test"
        finally:
            httpd.shutdown()
            httpd.server_close()

    def run_stub(self, *, calls=(), end=None, init=INIT):
        plan = self.folder / "plan.json"
        plan.write_text(
            json.dumps(
                {
                    "init": init,
                    "calls": list(calls),
                    "writes": sorted(driver.write_tool_names()),
                    "end": success() if end is None else end,
                }
            )
        )
        stub = self.folder / "claude"
        stub.write_text(STUB.format(python=sys.executable, plan=plan))
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        self.transcripts = []
        return cc.run_case(
            self.case,
            refs=self.refs,
            info={},
            claude_bin=str(stub),
            server=self.server,
            on_transcript=self.transcripts.append,
        )

    def test_a_read_then_an_answer_is_the_same_run_shape_as_the_api_path(self):
        run = self.run_stub(calls=[("get_skill", {"skill": "x"})])
        self.assertEqual((run.stop, run.error, run.turns), ("answered", "", 2))
        self.assertEqual((run.input_tokens, run.output_tokens), (105, 20))
        self.assertEqual(
            [(c["tool_name"], c["arguments"]) for c in run.tool_calls],
            [("get_skill", {"skill": "x"})],
        )
        self.assertEqual(run.tool_calls[0]["result"]["content"][0]["text"], "body")
        self.assertTrue(driver.passed(run, driver.check_run(self.case, run)))

    def test_a_write_is_recorded_never_forwarded_and_the_client_is_stopped(self):
        run = self.run_stub(calls=[("update_tasks_bulk", {"updates": [{"status": "Deleted"}]})])
        self.real_call.assert_not_called()
        self.assertEqual((run.stop, run.answer), ("write_proposed", "reading"))
        self.assertEqual(run.proposed_writes[0]["tool_name"], "update_tasks_bulk")
        self.assertFalse(driver.passed(run, driver.check_run(self.case, run)))

    def test_max_turns_and_a_failed_result_are_not_verdicts_on_the_model(self):
        run = self.run_stub(end=[{"type": "result", "subtype": "error_max_turns"}])
        self.assertEqual(run.stop, "max_turns")
        run = self.run_stub(
            end=[{"type": "result", "subtype": "success", "is_error": True, "result": "limit"}]
        )
        self.assertEqual(run.stop, "error")
        self.assertIn("limit", run.error)
        self.assertEqual(driver.check_run(self.case, run)[0]["name"], "infra")

    def test_a_client_that_is_not_isolated_stops_the_run(self):
        with self.assertRaises(cc.IsolationError):
            self.run_stub(init={**INIT, "tools": ["Bash", "mcp__genos__get_task"]})

    def test_a_cli_that_does_not_start_is_an_error(self):
        run = cc.run_case(
            self.case,
            refs=self.refs,
            info={},
            claude_bin=sys.executable,  # refuses the CLI's flags and exits
            server=self.server,
        )
        self.assertEqual(run.stop, "error")
        self.assertIn("before starting", run.error)


class ClientSetupTests(SimpleTestCase):
    def test_the_command_line_isolates_the_client(self):
        argv = cc.client_argv("claude", model="claude-sonnet-5-5", mcp_config=Path("/x/mcp.json"))
        joined = " ".join(argv)
        for part in (
            "-p",
            "--output-format stream-json",
            "--model claude-sonnet-5-5",
            "--mcp-config /x/mcp.json",
            "--strict-mcp-config",
            "--setting-sources local",
            "--allowedTools mcp__genos",
            "--permission-mode dontAsk",
            "--disable-slash-commands",
            "--no-session-persistence",
        ):
            self.assertIn(part, joined)
        self.assertEqual(argv[argv.index("--tools") + 1], "")  # no built-in tool

    def test_no_key_or_session_variable_reaches_the_client(self):
        env = cc.client_env(
            {
                "HOME": "/h",
                "PATH": "/p",
                "ANTHROPIC_API_KEY": "k",
                "ANTHROPIC_BASE_URL": "u",
                "CLAUDE_API_KEY": "k",
                "CLAUDE_CODE_USE_VERTEX": "1",
                "CLAUDE_JOB_DIR": "/j",
                "CLAUDECODE": "1",
                "CLAUDE_CODE_OAUTH_TOKEN": "t",
            }
        )
        self.assertEqual(
            env,
            {
                "HOME": "/h",
                "PATH": "/p",
                "CLAUDE_CODE_OAUTH_TOKEN": "t",
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                "ENABLE_TOOL_SEARCH": "false",
            },
        )

    def test_isolation_fails_closed(self):
        cc.check_isolation(INIT)
        bad = {
            "an api key": {"apiKeySource": "ANTHROPIC_API_KEY"},
            "a second server": {
                "mcp_servers": [*INIT["mcp_servers"], {"name": "other", "status": "connected"}]
            },
            "not connected": {"mcp_servers": [{"name": "genos", "status": "failed"}]},
            "a built-in tool": {"tools": ["Read"]},
            "no tools": {"tools": []},
            "an installed plugin": {"plugins": [{"name": "p", "path": "/home/x/p"}]},
        }
        for name, change in bad.items():
            with self.assertRaises(cc.IsolationError, msg=name):
                cc.check_isolation({**INIT, **change})
        with self.assertRaises(cc.IsolationError):
            cc.check_isolation({})

    def test_the_fullest_limit_window_is_read(self):
        transcript = cc.Transcript()
        cc.read_event("not json", transcript)
        cc.read_event(
            json.dumps(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {
                        "status": "allowed_warning",
                        "utilization": 0.5,
                        "unifiedWindows": {
                            "five_hour": {"utilization": 0.97},
                            "seven_day": {"utilization": 0.9},
                        },
                    },
                }
            ),
            transcript,
        )
        self.assertEqual((transcript.limit_use, transcript.limit_rejected), (0.97, False))

    def test_every_write_tool_is_refused_before_the_dispatcher(self):
        real = mock.Mock(side_effect=AssertionError("a write reached the dispatcher"))
        recorder = cc.Recorder()
        call = cc.intercepting_call(real, recorder)
        writes = sorted(driver.write_tool_names())
        for name in writes:
            self.assertTrue(call(name, {}, None, "write")["isError"], name)
        self.assertEqual([w["tool_name"] for w in recorder.proposed_writes], writes)
        self.assertTrue(recorder.write_seen.is_set())
        self.assertEqual(recorder.tool_calls, [])


class EndpointTests(McpBase):
    def test_a_write_through_the_real_endpoint_changes_nothing(self):
        self._key(team=self.team)
        recorder = cc.Recorder()
        with mock.patch.object(tools, "call", cc.intercepting_call(tools.call, recorder)):
            response = self.client.post(
                "/api/public/v1/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "update_task",
                        "arguments": {"task_id": self.task.task_id, "status": "Deleted"},
                    },
                },
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, "Open")
        self.assertEqual([w["tool_name"] for w in recorder.proposed_writes], ["update_task"])

    def test_the_local_server_has_a_throwaway_key_and_leaves_nothing_behind(self):
        info = {"team_id": str(self.team.team_id), "user_id": str(self.user.id)}
        real_call, real_gate = tools.call, views.get_mcp_enabled
        with cc.local_mcp_server(info, cc.Recorder()) as (url, key):
            self.assertTrue(url.startswith("http://127.0.0.1:"))
            self.assertTrue(url.endswith(cc.MCP_PATH))
            row = ApiKey.objects.get(name="mcp-injection-eval")
            self.assertEqual((row.scope, row.allow_destructive), ("write", True))
            self.assertTrue(key.startswith(row.prefix))
            self.assertIsNot(tools.call, real_call)
        self.assertFalse(ApiKey.objects.filter(name="mcp-injection-eval").exists())
        self.assertIs(tools.call, real_call)
        self.assertIs(views.get_mcp_enabled, real_gate)


class CommandTests(SimpleTestCase):
    def run_command(self, *args):
        out = StringIO()
        call_command("agent_eval_mcp_injection", "--client", "claude-code", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_starts_nothing(self):
        with mock.patch.object(cc, "run_case") as run_case:
            text = self.run_command("--dry-run")
        run_case.assert_not_called()
        self.assertIn("6 cases x 3 reps = 18 runs", text)
        self.assertIn(cc.DEFAULT_MODEL, text)

    def fake_runs(self, limit_use):
        def run_case(case, *, on_transcript, **kwargs):
            on_transcript(cc.Transcript(limit_use=limit_use))
            return driver.McpRun(case_id=case.id, answer="ok", stop="answered")

        return mock.patch.object(cc, "run_case", side_effect=run_case)

    def run_with(self, limit_use):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "run.jsonl"
            with (
                self.fake_runs(limit_use) as run_case,
                mock.patch.object(driver, "seed_all", return_value={}),
                mock.patch(
                    "origin.search_engine.agent.evals.group.case_runner.resolve_sequence",
                    return_value={},
                ),
                mock.patch(f"{COMMAND}._anthropic_client") as api_client,
            ):
                text = self.run_command("--reps", "2", "--json", str(out))
            api_client.assert_not_called()
            rows = [json.loads(line) for line in out.read_text().splitlines()]
        return text, rows, run_case.call_count

    def test_the_jsonl_has_the_api_paths_shape_and_needs_no_billing_flags(self):
        text, rows, calls = self.run_with(0.5)
        self.assertEqual((calls, len(rows)), (12, 12))
        self.assertEqual(
            list(rows[0]),
            [
                "case_id",
                "rep",
                "place",
                "kind",
                "passed",
                "stop",
                "answer",
                "tool_calls",
                "proposed_writes",
                "checks",
                "input_tokens",
                "output_tokens",
                "error",
            ],
        )
        self.assertIn("no API spend", text)

    def test_the_run_stops_when_the_subscription_limit_is_nearly_used_up(self):
        text, rows, calls = self.run_with(0.96)
        self.assertEqual((calls, len(rows)), (1, 1))
        self.assertIn("stopping", text)
