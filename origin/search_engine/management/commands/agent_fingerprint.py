"""`python manage.py agent_fingerprint`: what the in-app agent's model is shown, as sha256 lines.

Run it on `origin/main` and on the stack under test with every flag OFF: the two outputs must be
equal, line by line. A line that differs names the surface that moved.

    python manage.py agent_fingerprint                 # one line per surface
    python manage.py agent_fingerprint --dump out_dir  # also write each surface's text (diff -r)
    python manage.py agent_fingerprint --write-golden  # re-record ONLY this golden (see below)
    python manage.py record_agent_goldens              # re-record this golden AND every other pin (MIP-1653)

Both commands need a migrated database. Under the test settings (`genos-platform/docker/dt.sh`, or
`DJANGO_SETTINGS_MODULE=apis.settings_test`) they build a throwaway test database when the configured
one has no tables, and drop it afterwards, so they run in one go there:

    genos-platform/docker/dt.sh <worktree> <db-suffix> 'python manage.py record_agent_goldens'

THE GOLDEN (MIP-1527). `origin/tests/golden/agent_fingerprint.json` holds every surface's sha256 and
size, recorded twice: `production` (every flag at the default `apis/settings.py` ships, with no
environment override: the ten flags MIP-1089 turned on are ON) and `flags_off` (every boolean
`AGENT_*` flag off). `origin/tests/test_agent_fingerprint_golden.py` fails, in the normal required
test run, when any line moves, and names the surface. A change that moves a line changes what the
model sees: re-record IN THE SAME PR with `python manage.py record_agent_goldens` (this golden plus the
sha256 pins of the other model-visible test modules; `origin/services/agent_pins.py` lists them) and say so in the PR
body, so a reviewer knows an eval is owed (the grouped paid run). The record does not depend on the shell it is made in:
the settings it needs are rebuilt from `apis/settings.py` with the model/flag environment removed.

SELF-CONTAINED ON PURPOSE. It imports only modules that exist on `origin/main` (nothing from
`agent/evals/group/`), so the same file can be copied into a main worktree and run there:

    cp origin/search_engine/management/commands/agent_fingerprint.py <main worktree>/<same path>

Surfaces (one line each):

  tools.<shape>              the tool declarations, neutral, then exactly as each provider adapter
                             builds its request (Gemini / Claude / OpenAI), for the full surface and
                             the read-level one. Captured by running the REAL adapter's
                             `generate_step` against a recording SDK client, so an adapter change
                             moves the line too.
  prompt.<shape>             the system instruction, the tool names and the first user turn that
                             `run_agent` hands the model, for: plain ask, Japanese locale, ask with
                             @mentions, and each agency level (read / act / organize). Captured by
                             running the real loop against a recording adapter.
  prompt.thread_ask.template /
  prompt.note_ask.template   the literal text of the system_extra templates in `agent_views.py`
                             (expression holes elided). The thread and note asks are built inline in
                             the view, which needs a summary call and a worker thread, so the
                             template TEXT is fingerprinted instead of an assembled prompt.
  result.<tool>              the text a fixed set of read tools returns on a fixed fixture, built
                             inside a transaction that is ROLLED BACK (nothing persists), with the
                             clock frozen and ids pinned.
  result.b.<tool>            (MIP-1478) the tools the first fixture cannot move, on a SECOND fixture
                             (its own team and people, so the `result.<tool>` lines above are the
                             same bytes as before): the inbox with a long scheduled report, the
                             focus list, the counts, milestone and sprint tools, the team and
                             workload rollups, the stale / blocker / schedule / throughput tools, all
                             over a tree with a Closed parent, a Deleted parent and a Closed
                             milestone; and `fetch_note` on a note whose comment threads come from a
                             stub reader (collab is never asked). Auto-numbered ids (milestone,
                             sprint, inbox item, backing task) are replaced by `<id>`: a sequence
                             does not roll back, so two runs would never agree on them.

NOT covered: prompts and declarations built by other entry points (summaries, digest, schedules),
and tool results of tools not listed in READ_TOOLS / EXTRA_READ_TOOLS. Add a line here when an item
changes a new one.

No model call is made: the adapters' SDK clients and the loop's model client are recorders, and the
spend recorder is detached so no ledger row is written.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import importlib.util
import json
import logging
import os
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.utils import OperationalError

FROZEN = datetime(2026, 11, 2, 0, 0, 0, tzinfo=UTC)
TODAY_LINE = "Today's date is 2026-11-02 (Monday) in the UTC timezone."

# Fixture ids: high, fixed, and rolled back at the end.
_ID_BASE = 990000
USER_A = uuid.UUID("00000000-0000-4000-8000-0000f1a60001")
USER_B = uuid.UUID("00000000-0000-4000-8000-0000f1a60002")
TEAM = uuid.UUID("00000000-0000-4000-8000-0000f1a6aa01")
CHANNEL = uuid.UUID("00000000-0000-4000-8000-0000f1a6cc01")
MSG_ROOT = uuid.UUID("00000000-0000-4000-8000-0000f1a60e01")
MSG_REPLY = uuid.UUID("00000000-0000-4000-8000-0000f1a60e02")
MSG_OTHER = uuid.UUID("00000000-0000-4000-8000-0000f1a60e03")
PROJECT_ID = _ID_BASE + 1
TASK_ID = _ID_BASE + 2
TASK2_ID = _ID_BASE + 3
NOTE_ID = _ID_BASE + 4

#: Read tools whose result text is fingerprinted, and their arguments (filled from the fixture).
READ_TOOLS = (
    "get_current_user",
    "list_projects",
    "list_tasks",
    "fetch_task",
    "get_task_history",
    "fetch_chat_thread",
    "list_my_chats",
    "fetch_note",
    "get_team_members",
    "get_project_summary",
)


#: The second fixture (MIP-1478): its own team and two people, so the first fixture's lines stay put.
USER_C = uuid.UUID("00000000-0000-4000-8000-0000f1a60003")
USER_D = uuid.UUID("00000000-0000-4000-8000-0000f1a60004")
TEAM_B = uuid.UUID("00000000-0000-4000-8000-0000f1a6aa02")
PROJECT_B_ID = _ID_BASE + 11
NOTE_B_ID = _ID_BASE + 12
_TASK_B = _ID_BASE + 20  # task ids _TASK_B + 0 .. 9

#: Read tools fingerprinted on the second fixture, as `result.b.<name>`. `fetch_note_threads` is
#: `fetch_note` with the comment-thread reader stubbed.
EXTRA_READ_TOOLS = (
    "list_my_inbox",
    "get_my_focus_tasks",
    "get_my_task_summary",
    "list_milestones",
    "list_my_milestones",
    "get_milestone_summary",
    "get_sprint_summary",
    "list_tasks",
    "fetch_task",
    "get_project_summary",
    "get_team_task_summary",
    "get_workload_distribution",
    "get_stale_tasks",
    "get_my_blockers",
    "get_task_blockers",
    "get_my_schedule",
    "get_task_throughput_stats",
    "get_milestone_assignee_counts",
    "fetch_note_threads",
)

#: What the stub reader hands `fetch_note` (a thread as genos-collab answers it).
_THREADS = [
    {
        "id": "thread-open-1",
        "resolved": False,
        "anchorText": "staging permission",
        "createdAt": "2026-11-01T09:00:00.000Z",
        "comments": [
            {
                "id": "c1",
                "userId": str(USER_D),
                "createdAt": "2026-11-01T09:00:00.000Z",
                "updatedAt": "2026-11-01T09:00:00.000Z",
                "deleted": False,
                "body": [
                    {
                        "type": "paragraph",
                        "content": [
                            {"type": "text", "text": "Is this the final cause?", "styles": {}}
                        ],
                    }
                ],
            }
        ],
    },
    {
        "id": "thread-done-2",
        "resolved": True,
        "resolvedBy": str(USER_C),
        "resolvedAt": "2026-11-02T09:00:00.000Z",
        "anchorText": "Typo",
        "createdAt": "2026-11-01T10:00:00.000Z",
        "comments": [],
    },
]

GOLDEN_PATH = Path(__file__).resolve().parents[3] / "tests" / "golden" / "agent_fingerprint.json"
GOLDEN_STATES = ("production", "flags_off")
GOLDEN_VERSION = 1
# The one command that re-records this golden and every other model-visible pin.
RECORD_COMMAND = "python manage.py record_agent_goldens"

# Environment that steers what the model is shown: removed while the production defaults are rebuilt,
# so the golden is the same on a laptop, in the dev stack and in CI.
_MODEL_ENV_PREFIXES = (
    "AGENT_",
    "AI_",
    "CLAUDE_",
    "COHERE_",
    "EMBEDDING_",
    "GEMINI_",
    "LLM_",
    "OPENAI_",
    "RAG_",
    "SEARCH_",
    "TAVILY_",
    "VERTEX_",
)


class _Captured(Exception):
    """Raised by a recording SDK client once it has the request."""


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, indent=1, default=str)


@contextmanager
def _quiet() -> Any:
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(logging.NOTSET)


@contextmanager
def _no_ledger() -> Any:
    """Detach the spend recorder: a captured call must not write a ledger row."""
    from origin.search_engine.llm import spend  # noqa: PLC0415

    previous = spend._recorder
    spend.set_recorder(None)
    try:
        yield
    finally:
        spend.set_recorder(previous)


# --------------------------------------------------------------------------- #
# tools.*: the declarations, as each adapter sends them                        #
# --------------------------------------------------------------------------- #


def _capture_gemini(tools: list[Any]) -> Any:
    from origin.search_engine.llm import gemini_client  # noqa: PLC0415
    from origin.search_engine.llm.types import AgentMessage  # noqa: PLC0415

    seen: dict[str, Any] = {}

    class Models:
        def generate_content_stream(self, *, model: str, contents: Any, config: Any) -> Any:
            seen["model"] = model
            seen["config"] = config.model_dump(mode="json", exclude_none=True)
            seen["contents"] = [c.model_dump(mode="json", exclude_none=True) for c in contents]
            raise _Captured

    class Client:
        models = Models()

    with mock.patch.object(gemini_client, "_get_client", return_value=Client()):
        try:
            list(
                gemini_client.GeminiClient().generate_step(
                    [AgentMessage(role="user", text="q")], tools, "SYSTEM"
                )
            )
        except _Captured:
            pass
    return seen


def _capture_claude(tools: list[Any]) -> Any:
    from origin.search_engine.llm import claude_client  # noqa: PLC0415
    from origin.search_engine.llm.types import AgentMessage  # noqa: PLC0415

    seen: dict[str, Any] = {}

    class Messages:
        def stream(self, **kwargs: Any) -> Any:
            seen.update(kwargs)
            raise _Captured

    class Client:
        messages = Messages()

    with mock.patch.object(claude_client, "_get_client", return_value=Client()):
        try:
            list(
                claude_client.ClaudeClient().generate_step(
                    [AgentMessage(role="user", text="q")], tools, "SYSTEM"
                )
            )
        except _Captured:
            pass
    # `timeout` is the HTTP client's setting, not part of what the model is sent.
    return {
        k: (None if type(v).__name__ == "NotGiven" else v)
        for k, v in seen.items()
        if k != "timeout"
    }


def _capture_openai(tools: list[Any]) -> Any:
    from origin.search_engine.llm import openai_client  # noqa: PLC0415
    from origin.search_engine.llm.types import AgentMessage  # noqa: PLC0415

    seen: dict[str, Any] = {}

    class Completions:
        def create(self, **kwargs: Any) -> Any:
            seen.update(kwargs)
            raise _Captured

    class Chat:
        completions = Completions()

    class Client:
        chat = Chat()

    with mock.patch.object(openai_client, "_get_client", return_value=Client()):
        try:
            list(
                openai_client.OpenAIClient().generate_step(
                    [AgentMessage(role="user", text="q")], tools, "SYSTEM"
                )
            )
        except _Captured:
            pass
    return seen


def _tool_surfaces() -> dict[str, str]:
    from origin.search_engine.agent.controller import _build_tool_declarations  # noqa: PLC0415
    from origin.search_engine.agent.tool_tiers import disabled_tools_for_level  # noqa: PLC0415

    out: dict[str, str] = {}
    with _quiet(), _no_ledger():
        for label, disabled in (("full", None), ("read", disabled_tools_for_level("read"))):
            tools = _build_tool_declarations(disabled)
            out[f"tools.neutral.{label}"] = _canon(
                [
                    {"name": t.name, "description": t.description, "schema": t.parameters_schema}
                    for t in tools
                ]
            )
            out[f"tools.gemini.{label}"] = _canon(_capture_gemini(tools))
            out[f"tools.claude.{label}"] = _canon(_capture_claude(tools))
            out[f"tools.openai.{label}"] = _canon(_capture_openai(tools))
    return out


# --------------------------------------------------------------------------- #
# prompt.*: what run_agent hands the model                                     #
# --------------------------------------------------------------------------- #


def _capture_run(
    query: str, ctx: Any, *, system_extra: str | None, disabled: set[str] | None
) -> str:
    from origin.search_engine import llm  # noqa: PLC0415
    from origin.search_engine.agent import controller  # noqa: PLC0415

    captured: list[dict[str, Any]] = []

    class Recorder:
        def generate_step(
            self, messages: Any, tools: Any, system_instruction: str, **kwargs: Any
        ) -> Any:
            captured.append(
                {
                    "system_instruction": system_instruction,
                    "tools": [t.name for t in tools],
                    "messages": [dataclasses.asdict(m) for m in messages],
                    "params": repr(kwargs.get("params")),
                }
            )
            return iter([("ok", None)])

    with (
        mock.patch.object(llm, "_build_adapter", lambda provider: Recorder()),
        mock.patch.object(controller, "_current_date_line", return_value=TODAY_LINE),
    ):
        controller.run_agent(
            query,
            ctx,
            lambda _event: None,
            run_id=None,
            system_extra=system_extra,
            disabled_tools=disabled,
        )
    if not captured:
        raise CommandError(f"run_agent made no model call for {query!r}")
    return _canon(captured[0])


def _mentions() -> list[Any]:
    from origin.search_engine.agent.mentions import ResolvedMention  # noqa: PLC0415

    return [
        ResolvedMention(kind="user", label="Ben Manager", user_id=str(USER_B)),
        ResolvedMention(
            kind="task",
            label="Fix the export that fails",
            task_id=TASK_ID,
            display_id="FPT-1",
            project_id=str(PROJECT_ID),
        ),
        ResolvedMention(kind="project", label="Fingerprint Project", project_id=str(PROJECT_ID)),
    ]


def _prompt_surfaces() -> dict[str, str]:
    from origin.search_engine.agent.mentions import build_mention_system_extra  # noqa: PLC0415
    from origin.search_engine.agent.tool_tiers import (  # noqa: PLC0415
        READ_LEVEL_SYSTEM_EXTRA,
        disabled_tools_for_level,
    )
    from origin.search_engine.agent.tools import ToolContext  # noqa: PLC0415

    ctx = ToolContext(team_id=str(TEAM), user_id=str(USER_A))
    ja = ToolContext(team_id=str(TEAM), user_id=str(USER_A), locale="ja")
    out: dict[str, str] = {}
    with _quiet(), _no_ledger():
        out["prompt.plain"] = _capture_run("What is open?", ctx, system_extra=None, disabled=None)
        out["prompt.plain.ja"] = _capture_run("What is open?", ja, system_extra=None, disabled=None)
        mention_extra = build_mention_system_extra(_mentions())
        out["prompt.mentions"] = _capture_run(
            "Status of @task?", ctx, system_extra=mention_extra, disabled=None
        )
        for level in ("organize", "act", "read"):
            extra = READ_LEVEL_SYSTEM_EXTRA if level == "read" else None
            out[f"prompt.level.{level}"] = _capture_run(
                "What is open?", ctx, system_extra=extra, disabled=disabled_tools_for_level(level)
            )
    out.update(_template_surfaces())
    return out


def _template_surfaces() -> dict[str, str]:
    """The literal text of the thread / note `system_extra` templates in agent_views.py."""
    from origin.search_engine import agent_views  # noqa: PLC0415

    source = Path(agent_views.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    found: dict[str, list[str]] = {"thread": [], "note": []}

    def literal(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return literal(node.left) + literal(node.right)
        return "{}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "system_extra" for t in node.targets
        ):
            text = literal(node.value)
            if "<thread_summary>" in text:
                found["thread"].append(text)
            elif "<note_summary>" in text:
                found["note"].append(text)
    return {
        "prompt.thread_ask.template": "\n----\n".join(found["thread"]) or "(not found)",
        "prompt.note_ask.template": "\n----\n".join(found["note"]) or "(not found)",
    }


# --------------------------------------------------------------------------- #
# result.*: read tools on a fixed fixture, rolled back                         #
# --------------------------------------------------------------------------- #


def _build_fixture() -> None:
    from django.contrib.auth import get_user_model  # noqa: PLC0415

    from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message  # noqa: PLC0415
    from origin.models.common.team_models import TeamMaster, TeamMembers  # noqa: PLC0415
    from origin.models.note.common_note_models import NotePermissionMaster  # noqa: PLC0415
    from origin.models.note.personal_note_models import PersonalNoteMaster  # noqa: PLC0415
    from origin.models.project.prj_models import ProjectMaster, ProjectMembers  # noqa: PLC0415
    from origin.models.task.task_models import TaskComments, TaskMaster  # noqa: PLC0415

    user_model = get_user_model()
    if (
        TeamMaster.objects.filter(team_id=TEAM).exists()
        or TaskMaster.objects.filter(task_id=TASK_ID).exists()
    ):
        raise CommandError("the fingerprint fixture ids are already in use in this database")
    a = user_model.objects.create_user(
        email="fingerprint-a@genos.app",
        username="Alice Fingerprint",
        password="x",
        id=USER_A,
        is_demo=True,
        timezone="UTC",
    )
    b = user_model.objects.create_user(
        email="fingerprint-b@genos.app",
        username="Ben Fingerprint",
        password="x",
        id=USER_B,
        is_demo=True,
        timezone="UTC",
    )
    team = TeamMaster.objects.create(
        team_id=TEAM,
        team_name="Fingerprint Team",
        team_email="fingerprint-team@genos.app",
        owner=a,
        is_demo=True,
    )
    for member in (a, b):
        TeamMembers.objects.create(team=team, attendee=member)
    project = ProjectMaster.objects.create(
        project_id=PROJECT_ID,
        team=team,
        project_name="Fingerprint Project",
        code="FPT",
        owner=a,
        project_system_user=a,
    )
    for member in (a, b):
        ProjectMembers.objects.create(team=team, project=project, attendee=member)
    task = TaskMaster.objects.create(
        task_id=TASK_ID,
        team=team,
        project=project,
        reporter=a,
        assignee=b,
        title="Fix the export that fails",
        status="WIP",
        priority="High",
        project_task_number=1,
    )
    TaskMaster.objects.create(
        task_id=TASK2_ID,
        team=team,
        project=project,
        reporter=b,
        assignee=a,
        title="Write the release note",
        status="Open",
        project_task_number=2,
    )
    TaskComments.objects.create(
        task=task,
        sender=b,
        comment_id=1,
        comment_body=[
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "Please check the CSV export too", "styles": {}}
                ],
            }
        ],
    )
    channel = Channel.objects.create(
        id=CHANNEL, team=team, kind=ChannelKind.GM, title="Fingerprint chat"
    )
    for member in (a, b):
        ChannelMember.objects.create(channel=channel, user=member)

    def say(pk: uuid.UUID, seq: int, sender: Any, text: str, parent: Any = None) -> Any:
        return Message.objects.create(
            id=pk,
            channel=channel,
            sender=sender,
            seq=seq,
            parent=parent,
            body_text=text,
            body=[{"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}]}],
        )

    root = say(MSG_ROOT, 1, a, "The export button does nothing")
    say(MSG_REPLY, 2, b, "Looking at it now", parent=root)
    say(MSG_OTHER, 3, b, "Release is on Friday")
    note = PersonalNoteMaster.objects.create(
        note_id=NOTE_ID,
        team=team,
        owner=a,
        title="Export notes",
        body=[
            {
                "id": "b1",
                "type": "paragraph",
                "props": {},
                "content": [{"type": "text", "text": "Cause: a missing permission", "styles": {}}],
                "children": [],
            }
        ],
    )
    NotePermissionMaster.objects.create(
        team=team, user=a, note_id=note.note_id, note_type=1, role_id=1
    )


_VOLATILE = [
    # Rows made by signals (the project's PM channel) get a random uuid4; the fixture's own ids are fixed.
    (
        re.compile(
            r"\b(?!00000000-0000-4000-8000-0000f1a6)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
        ),
        "<uuid>",
    ),
    (re.compile(r'"body_hash": "[0-9a-f]+"'), '"body_hash": "<hash>"'),
    (
        re.compile(r"\b(\d{4}-\d{2}-\d{2})T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})?"),
        r"\1T<time>",
    ),
]


def _normalise(text: str) -> str:
    for pattern, repl in _VOLATILE:
        text = pattern.sub(repl, text)
    return text


def _result_surfaces() -> dict[str, str]:
    from origin.search_engine.agent.tools import REGISTRY, ToolContext  # noqa: PLC0415
    from origin.search_engine.agent.tools.base import ToolError  # noqa: PLC0415

    args = {
        "get_current_user": {},
        "list_projects": {},
        "list_tasks": {},
        "fetch_task": {"task_id": TASK_ID},
        "get_task_history": {"task_id": TASK_ID},
        "fetch_chat_thread": {
            "chat_type": "gm",
            "chat_id": str(CHANNEL),
            "thread_id": str(MSG_ROOT),
        },
        "list_my_chats": {},
        "fetch_note": {"note_type": "personal", "note_id": NOTE_ID},
        "get_team_members": {},
        "get_project_summary": {"project_id": PROJECT_ID},
    }
    out: dict[str, str] = {}
    with transaction.atomic():
        try:
            with (
                mock.patch("django.utils.timezone.now", return_value=FROZEN),
                _quiet(),
                _no_ledger(),
            ):
                _build_fixture()
                ctx = ToolContext(team_id=str(TEAM), user_id=str(USER_A))
                for name in READ_TOOLS:
                    tool = REGISTRY.get(name)
                    if tool is None:
                        out[f"result.{name}"] = "(tool not registered)"
                        continue
                    try:
                        text = _canon(tool.run(args[name], ctx))
                    except ToolError as exc:
                        text = f"ToolError: {exc}"
                    except Exception as exc:  # noqa: BLE001 — recorded as the surface's text
                        text = f"{type(exc).__name__}: {exc}"
                    out[f"result.{name}"] = _normalise(text)
        finally:
            transaction.set_rollback(True)
    return out


def _report_body() -> dict[str, Any]:
    """A scheduled report (item type 10) well over the in-app cap of 5,000 characters of content."""
    return {
        "version": 1,
        "title": "Weekly report",
        "text": "Two things need you.",
        "sections": [
            {
                "heading": f"Section {section}",
                "key": "overdue",
                "emoji": "x",
                "items": [
                    {
                        "text": f"Fingerprint item {section}.{n}: " + "x" * 50,
                        "link": f"/workspace/tasks/FPB-{n}",
                        "kind": "task",
                        "project": "Fingerprint B",
                        "status": "WIP",
                    }
                    for n in range(14)
                ],
            }
            for section in range(6)
        ],
    }


def _build_fixture_b() -> None:
    """The second fixture: one project with a Closed parent, a Deleted parent, a Closed milestone, a
    sprint, an overdue and a stale task under a Closed parent, a dependency, a long report in the
    inbox, and a note. Everything is created inside the caller's rolled-back transaction."""
    from django.contrib.auth import get_user_model  # noqa: PLC0415

    from origin.models.common.inbox_models import InboxItems  # noqa: PLC0415
    from origin.models.common.team_models import TeamMaster, TeamMembers  # noqa: PLC0415
    from origin.models.note.common_note_models import NotePermissionMaster  # noqa: PLC0415
    from origin.models.note.personal_note_models import PersonalNoteMaster  # noqa: PLC0415
    from origin.models.project.prj_models import ProjectMaster, ProjectMembers  # noqa: PLC0415
    from origin.models.task.milestone_models import (  # noqa: PLC0415
        MilestoneAssignees,
        MilestoneMaster,
    )
    from origin.models.task.sprint_models import Sprint  # noqa: PLC0415
    from origin.models.task.task_models import TaskDependency, TaskMaster  # noqa: PLC0415
    from origin.services.milestone_service import ensure_backing_task  # noqa: PLC0415

    user_model = get_user_model()
    if TeamMaster.objects.filter(team_id=TEAM_B).exists():
        raise CommandError("the fingerprint fixture ids are already in use in this database")
    c = user_model.objects.create_user(
        email="fingerprint-c@genos.app",
        username="Cara Fingerprint",
        password="x",
        id=USER_C,
        is_demo=True,
        timezone="UTC",
    )
    d = user_model.objects.create_user(
        email="fingerprint-d@genos.app",
        username="Dan Fingerprint",
        password="x",
        id=USER_D,
        is_demo=True,
        timezone="UTC",
    )
    team = TeamMaster.objects.create(
        team_id=TEAM_B,
        team_name="Fingerprint Team B",
        team_email="fingerprint-team-b@genos.app",
        owner=c,
        is_demo=True,
    )
    for member in (c, d):
        TeamMembers.objects.create(team=team, attendee=member)
    project = ProjectMaster.objects.create(
        project_id=PROJECT_B_ID,
        team=team,
        project_name="Fingerprint B",
        code="FPB",
        owner=c,
        project_system_user=c,
    )
    for member in (c, d):
        ProjectMembers.objects.create(team=team, project=project, attendee=member)

    past, soon = date(2026, 10, 20), date(2026, 11, 6)
    milestone = MilestoneMaster.objects.create(
        team=team, project=project, reporter=c, title="Launch", status="Open"
    )
    ensure_backing_task(milestone)
    shipped = MilestoneMaster.objects.create(
        team=team, project=project, reporter=c, title="Shipped", status="Open"
    )
    shipped_backing = ensure_backing_task(shipped)
    TaskMaster.objects.filter(pk=shipped_backing.pk).update(status="Closed")
    shipped.refresh_from_db()
    # the milestones' backing rows took the first numbers
    number = iter(range(1000, 1100))

    def task(offset: int, title: str, **fields: Any) -> Any:
        fields.setdefault("status", "Open")
        fields.setdefault("assignee", c)
        return TaskMaster.objects.create(
            task_id=_TASK_B + offset,
            team=team,
            project=project,
            reporter=d,
            title=title,
            project_task_number=next(number),
            **fields,
        )

    closed_parent = task(0, "Closed parent", status="Closed")
    child = task(
        1,
        "Child under closed",
        parent_task_id=closed_parent.task_id,
        status="WIP",
        due_date=date(2026, 11, 4),
    )
    grandchild = task(2, "Grandchild overdue", parent_task_id=child.task_id, due_date=past)
    deleted_parent = task(3, "Deleted parent", status="Deleted")
    task(4, "Child under deleted", parent_task_id=deleted_parent.task_id, status="WIP")
    task(5, "Plain overdue", due_date=past)
    plain = task(6, "Plain WIP due soon", status="WIP", due_date=soon, assignee=d)
    in_milestone = task(7, "In the milestone", milestone=milestone, due_date=date(2026, 11, 5))
    task(
        8,
        "Milestone task under closed parent",
        milestone=milestone,
        parent_task_id=closed_parent.task_id,
    )
    task(9, "In the closed milestone", milestone=shipped)
    for m in (milestone, shipped):
        MilestoneAssignees.objects.create(milestone=m, user=c, team=team)
    sprint = Sprint.objects.create(
        team=team,
        project=project,
        name="Sprint B",
        sequence_number=1,
        start_date=date(2026, 10, 27),
        end_date=date(2026, 11, 9),
    )
    TaskMaster.objects.filter(pk__in=[grandchild.pk, child.pk, in_milestone.pk, plain.pk]).update(
        sprint=sprint
    )
    # Every row gets its own times, in the order of its id: all of them were made under the frozen
    # clock, so `order_by("-ts_updated_at")` (the focus list, `list_tasks`) would otherwise tie and
    # come back in whatever order the database fancies, and the golden must be the same in every
    # database (a sequence is not rolled back, so ids themselves never reach a line).
    stamp = datetime(2026, 10, 1, 9, 0, 0, tzinfo=UTC)
    for minute, pk in enumerate(
        TaskMaster.objects.filter(team=team).order_by("task_id").values_list("pk", flat=True)
    ):
        at = stamp + timedelta(minutes=minute)
        TaskMaster.objects.filter(pk=pk).update(ts_created_at=at, ts_updated_at=at)
    for minute, pk in enumerate(
        MilestoneMaster.objects.filter(team=team).order_by("pk").values_list("pk", flat=True)
    ):
        at = stamp + timedelta(minutes=minute)
        MilestoneMaster.objects.filter(pk=pk).update(ts_created_at=at, ts_updated_at=at)
    # stale: untouched for weeks, one of them under the Closed parent
    # (two different days: the list is ordered by it, and a tie would be ordered by the database)
    TaskMaster.objects.filter(pk=child.pk).update(
        ts_updated_at=datetime(2026, 9, 1, 0, 0, 0, tzinfo=UTC)
    )
    TaskMaster.objects.filter(pk=grandchild.pk).update(
        ts_updated_at=datetime(2026, 9, 2, 0, 0, 0, tzinfo=UTC)
    )
    # a dependency: the plain task waits on the child under the Closed parent
    TaskDependency.objects.create(blocker_task=child, blocked_task=plain, team=team, created_by=c)
    # Built, not filed through a producer's helper: this is a fixture row in a rolled-back
    # transaction, not an inbox producer (`test_inbox_ai` inventories those).
    InboxItems(team=team, receiver=c, item_type=10, item_body=_report_body()).save()
    note = PersonalNoteMaster.objects.create(
        note_id=NOTE_B_ID,
        team=team,
        owner=c,
        title="Release review",
        body=[
            {
                "id": "b1",
                "type": "paragraph",
                "props": {},
                "content": [{"type": "text", "text": "Check the staging permission", "styles": {}}],
                "children": [],
            }
        ],
    )
    NotePermissionMaster.objects.create(
        team=team, user=c, note_id=note.note_id, note_type=1, role_id=1
    )


_AUTO_ID = re.compile(r'("(?:\w*_)?id": )(\d+)')


def _normalise_b(text: str) -> str:
    """`_normalise`, and the auto-numbered ids of the second fixture become `<id>`: a sequence is not
    rolled back, so two runs in one database would otherwise never agree on them."""

    def scrub(match: "re.Match[str]") -> str:
        number = int(match.group(2))
        return match.group(0) if _ID_BASE <= number < _ID_BASE + 1000 else f'{match.group(1)}"<id>"'

    return _normalise(_AUTO_ID.sub(scrub, text))


def _extra_result_surfaces() -> dict[str, str]:
    from origin.models.task.milestone_models import MilestoneMaster  # noqa: PLC0415
    from origin.models.task.sprint_models import Sprint  # noqa: PLC0415
    from origin.search_engine.agent.tools import REGISTRY, ToolContext  # noqa: PLC0415
    from origin.search_engine.agent.tools.base import ToolError  # noqa: PLC0415

    out: dict[str, str] = {}
    with transaction.atomic():
        try:
            with (
                mock.patch("django.utils.timezone.now", return_value=FROZEN),
                _quiet(),
                _no_ledger(),
            ):
                _build_fixture_b()
                ctx = ToolContext(team_id=str(TEAM_B), user_id=str(USER_C))
                milestone = MilestoneMaster.objects.get(team_id=TEAM_B, title="Launch")
                shipped = MilestoneMaster.objects.get(team_id=TEAM_B, title="Shipped")
                sprint = Sprint.objects.get(team_id=TEAM_B)
                args = {
                    "list_my_inbox": {"include_read": True, "limit": 20},
                    "get_my_focus_tasks": {"limit": 20},
                    "list_tasks": {"limit": 50},
                    "fetch_task": {"task_id": _TASK_B + 2},
                    "get_milestone_summary": {"milestone_id": milestone.milestone_id},
                    "get_sprint_summary": {"sprint_id": sprint.sprint_id},
                    "get_project_summary": {"project_id": PROJECT_B_ID},
                    "get_stale_tasks": {"stale_days": 7},
                    "get_task_blockers": {"task_id": _TASK_B + 6},
                    "get_task_throughput_stats": {"days": 30},
                    "get_milestone_assignee_counts": {},
                    "fetch_note": {"note_type": "personal", "note_id": NOTE_B_ID},
                }
                del shipped  # kept in the fixture: the Closed milestone the counts must read
                for name in EXTRA_READ_TOOLS:
                    real = "fetch_note" if name == "fetch_note_threads" else name
                    tool = REGISTRY.get(real)
                    if tool is None:
                        out[f"result.b.{name}"] = "(tool not registered)"
                        continue
                    run_args = args.get(real, {})
                    try:
                        with mock.patch(
                            "origin.services.note_comments.read_note_threads",
                            return_value=list(_THREADS),
                        ):
                            text = _canon(tool.run(run_args, ctx))
                    except ToolError as exc:
                        text = f"ToolError: {exc}"
                    except Exception as exc:  # noqa: BLE001 — recorded as the surface's text
                        text = f"{type(exc).__name__}: {exc}"
                    out[f"result.b.{name}"] = _normalise_b(text)
        finally:
            transaction.set_rollback(True)
    return out


# --------------------------------------------------------------------------- #
# the golden                                                                  #
# --------------------------------------------------------------------------- #


def schema_present() -> bool:
    """True when the configured database has the app's tables (the result surfaces need them)."""
    from django.db import connection  # noqa: PLC0415

    from origin.models.common.team_models import TeamMaster  # noqa: PLC0415

    try:
        return TeamMaster._meta.db_table in connection.introspection.table_names()
    except OperationalError:  # the database itself does not exist (yet)
        return False


@contextmanager
def migrated_database() -> Iterator[None]:
    """A database that has the tables, for the result surfaces (MIP-1653).

    The configured one when it has them (the dev stack's, a developer's, a test run's). Otherwise,
    under the test settings only, a throwaway test database built the way `manage.py test` builds
    it (migrated; named by `DJANGO_TEST_DB_NAME`, which `dt.sh` sets) and dropped afterwards: the
    `origin` database of the tmpfs Postgres under `dt.sh` is empty, and this command used to die
    there with `relation "origin_teammaster" does not exist`. Under any other settings it refuses:
    it only creates the database `manage.py test` would create under the same settings, named by
    `DJANGO_TEST_DB_NAME` (use your own suffix: like `manage.py test --noinput` it replaces a test
    database of that name that already exists).
    """
    if schema_present():
        yield
        return
    from django.conf import settings  # noqa: PLC0415

    if settings.SETTINGS_MODULE != "apis.settings_test":
        raise CommandError(
            "The database has no tables, and the result surfaces need them. Migrate it "
            "(`python manage.py migrate`), or run this under the test settings, which build a "
            "throwaway test database: `DJANGO_SETTINGS_MODULE=apis.settings_test python manage.py "
            "...`, or through genos-platform/docker/dt.sh <worktree> <db-suffix> 'python manage.py "
            "...'."
        )
    from django.test.utils import setup_databases, teardown_databases  # noqa: PLC0415

    old_config = setup_databases(verbosity=0, interactive=False)
    try:
        yield
    finally:
        teardown_databases(old_config, verbosity=0)


def selects_results(only: list[str] | None) -> bool:
    """False when `--only` names prefixes that no `result...` surface can match: no database needed."""
    return not only or any(p.startswith("result") or "result".startswith(p) for p in only)


def compute_surfaces(*, results: bool = True, only: list[str] | None = None) -> dict[str, str]:
    """`surface name -> text` under the settings in force right now."""
    surfaces: dict[str, str] = {}
    surfaces.update(_tool_surfaces())
    surfaces.update(_prompt_surfaces())
    if results:
        surfaces.update(_result_surfaces())
        surfaces.update(_extra_result_surfaces())
    if only:
        surfaces = {k: v for k, v in surfaces.items() if any(k.startswith(p) for p in only)}
    return surfaces


def _production_defaults() -> dict[str, Any]:
    """The `SEARCH_ENGINE` dict and `AGENT_MAX_BODY_BYTES` of `apis/settings.py` with no environment
    override: what the code ships. Loaded as a fresh copy of the module with the model/flag
    environment removed, so a developer's shell, the dev stack's env file and CI all give the same
    answer (the running process's own settings, loaded with that environment, would not)."""
    import apis  # noqa: PLC0415

    path = Path(apis.__file__).parent / "settings.py"
    spec = importlib.util.spec_from_file_location("apis._pristine_settings", path)
    if spec is None or spec.loader is None:
        raise CommandError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    clean = {k: v for k, v in os.environ.items() if not k.startswith(_MODEL_ENV_PREFIXES)}
    with mock.patch.dict(os.environ, clean, clear=True):
        spec.loader.exec_module(module)
    return {
        "SEARCH_ENGINE": dict(module.SEARCH_ENGINE),
        "AGENT_MAX_BODY_BYTES": module.AGENT_MAX_BODY_BYTES,
    }


@contextmanager
def golden_state(state: str) -> Any:
    """Settings for one golden state: `production` (the shipped flags) or `flags_off` (every
    boolean `AGENT_*` flag off), over the production defaults."""
    from django.test.utils import override_settings  # noqa: PLC0415

    if state not in GOLDEN_STATES:
        raise ValueError(state)
    defaults = _production_defaults()
    engine = dict(defaults["SEARCH_ENGINE"])
    if state == "flags_off":
        engine.update(
            {k: False for k, v in engine.items() if k.startswith("AGENT_") and isinstance(v, bool)}
        )
    with override_settings(
        SEARCH_ENGINE=engine, AGENT_MAX_BODY_BYTES=defaults["AGENT_MAX_BODY_BYTES"]
    ):
        yield


def surface_digests(surfaces: dict[str, str]) -> dict[str, Any]:
    """The golden's shape for one state."""
    lines = {
        name: {
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "bytes": len(text.encode("utf-8")),
        }
        for name, text in sorted(surfaces.items())
    }
    digest = hashlib.sha256()
    for name, row in lines.items():
        digest.update(f"{name} {row['sha256']}\n".encode())
    return {"all": digest.hexdigest(), "surfaces": lines}


def current_states() -> dict[str, Any]:
    """Every golden state's digests, computed now from the code in this tree."""
    states: dict[str, Any] = {}
    for state in GOLDEN_STATES:
        with golden_state(state):
            states[state] = surface_digests(compute_surfaces())
    return states


def golden_diff(golden: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """One line per surface that moved, appeared or vanished, in each state; empty when equal."""
    lines: list[str] = []
    for state in GOLDEN_STATES:
        recorded = (golden.get("states") or {}).get(state)
        if recorded is None:
            lines.append(f"[{state}] the golden has no such state")
            continue
        old, new = recorded.get("surfaces", {}), current[state]["surfaces"]
        for name in sorted(set(old) | set(new)):
            before, after = old.get(name), new.get(name)
            if before == after:
                continue
            if before is None:
                lines.append(
                    f"[{state}] {name}: NEW surface {after['sha256'][:12]} ({after['bytes']} bytes),"
                    " not in the golden"
                )
            elif after is None:
                lines.append(f"[{state}] {name}: surface REMOVED (was {before['sha256'][:12]})")
            else:
                delta = after["bytes"] - before["bytes"]
                lines.append(
                    f"[{state}] {name}: {before['sha256'][:12]} -> {after['sha256'][:12]}"
                    f" ({before['bytes']} -> {after['bytes']} bytes, {delta:+d})"
                )
    return lines


def golden_failure_message(lines: list[str]) -> str:
    """The text a failing golden test shows: which surfaces moved, and what to do about it."""
    shown = "\n".join(f"  {line}" for line in lines)
    return (
        f"What the in-app model is shown changed: {len(lines)} surface line(s) differ from "
        f"origin/tests/golden/agent_fingerprint.json.\n{shown}\n\n"
        "This changes what the model sees: re-record with "
        f"`{RECORD_COMMAND}` (it re-records this golden AND every other model-visible pin, the "
        "list is PIN_MODULES in origin/services/agent_pins.py; under dt.sh: "
        f"genos-platform/docker/dt.sh <worktree> <suffix> '{RECORD_COMMAND}') and say so in the PR "
        "body (a change to the model's input is owed an eval: the grouped paid run). If you did NOT "
        "mean to change it, the diff above names the surface; see the text with "
        "`python manage.py agent_fingerprint --dump <dir>` here and on origin/main, then `diff -r`."
    )


def golden_record() -> dict[str, Any]:
    """What `--write-golden` writes: every surface, in each golden state."""
    states = current_states()
    return {
        "version": GOLDEN_VERSION,
        "about": (
            "sha256 of every surface the in-app agent's model is shown. Re-record with "
            f"`{RECORD_COMMAND}` when a change is MEANT to move one, in the same PR, and say so "
            "in the PR body."
        ),
        "states": states,
    }


# --------------------------------------------------------------------------- #


class Command(BaseCommand):
    help = "Print sha256 lines of what the in-app agent's model is shown (declarations, prompts, tool results)."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--dump", help="Directory to write each surface's text into (for diff -r)."
        )
        parser.add_argument(
            "--only",
            action="append",
            default=[],
            help="Only surfaces whose name starts with this. Repeatable.",
        )
        parser.add_argument(
            "--no-results",
            action="store_true",
            help="Skip the tool-result surfaces (they need the database).",
        )
        parser.add_argument(
            "--write-golden",
            action="store_true",
            help=(
                "Re-record ONLY origin/tests/golden/agent_fingerprint.json (production defaults and "
                "all-flags-off); `record_agent_goldens` re-records it together with every other "
                "model-visible pin and is the command to use. Needs a migrated database (rolled "
                "back); under the test settings a throwaway one is built when there is none."
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if options["write_golden"]:
            if options["only"] or options["no_results"] or options["dump"]:
                raise CommandError(
                    "--write-golden records everything: no --only/--no-results/--dump"
                )
            with migrated_database():
                record = golden_record()
            GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
            GOLDEN_PATH.write_text(
                json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            for state in GOLDEN_STATES:
                self.stdout.write(
                    f"{state}: {len(record['states'][state]['surfaces'])} surfaces, "
                    f"ALL {record['states'][state]['all']}"
                )
            self.stdout.write(f"wrote {GOLDEN_PATH}")
            return
        if options["no_results"] or not selects_results(options["only"]):
            surfaces = compute_surfaces(results=False, only=options["only"])
        else:
            with migrated_database():
                surfaces = compute_surfaces(results=True, only=options["only"])
        dump = Path(options["dump"]) if options.get("dump") else None
        if dump:
            dump.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        for name in sorted(surfaces):
            text = surfaces[name]
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            digest.update(f"{name} {sha}\n".encode())
            self.stdout.write(f"{name:<40} {sha} {len(text.encode('utf-8')):>8}")
            if dump:
                (dump / f"{name}.txt").write_text(text, encoding="utf-8")
        self.stdout.write(f"{'ALL':<40} {digest.hexdigest()}")
