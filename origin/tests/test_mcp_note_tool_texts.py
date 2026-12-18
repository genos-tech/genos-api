"""The note and folder tools name only tools the client has (MIP-3358).

A client on `core` sees `surfaces.CORE_TOOLS` and nothing else, and a delete tool is listed only for
a connection that opted into destructive tools. A description or an error that tells the model to
"call X" for an X it cannot see sends it into a dead end. This collects every tool name written in
the descriptions and input schemas of the note and folder tools on `core`, and in the error texts
of `create_note`, and checks each is on `core`, and that no tool visible without the delete option
points to a delete tool.

A tool that is NOT on `core` (favorite_note, the sharing and history tools) may name its own kin:
the allowed list below says so, with the reason.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from django.test import SimpleTestCase

from origin.views.public.mcp import surfaces, tools

NOTE_TOOLS = (
    "create_note",
    "update_note",
    "edit_note_block",
    "get_note",
    "save_html_note",
    "list_note_folders",
    "manage_note_folder",
    "delete_note",
    "delete_note_folder",
    "search_workspace",
)
# Tools a client sees only with the destructive opt-in: a text a client without it reads must not
# send it to them.
OPT_IN_ONLY = {"delete_note", "delete_note_folder", "delete_comment"}
# name -> why a core note tool may name a tool that is not on core. Keep it empty unless needed.
ALLOWED_NOT_ON_CORE: dict[str, str] = {
    "reply_to_note_comment": "get_note says it is on the full endpoint only",
    "resolve_note_comment": "get_note says it is on the full endpoint only",
}

_NAME = re.compile(r"\b[a-z]+(?:_[a-z]+)+\b")


def _tool_names(text: str) -> set[str]:
    return {n for n in _NAME.findall(text) if n in tools.BY_NAME}


class NoteToolTextsNameOnlyAvailableToolsTests(SimpleTestCase):
    def test_core_note_tool_texts_name_only_core_tools(self):
        core = set(surfaces.CORE_TOOLS)
        problems = []
        for name in NOTE_TOOLS:
            tool = tools.BY_NAME[name]
            blob = tool.description + json.dumps(tools.input_schema(tool), default=str)
            for other in _tool_names(blob) - {name}:
                if other not in core and other not in ALLOWED_NOT_ON_CORE:
                    problems.append(f"{name} names {other}, which is not on core")
                if other in OPT_IN_ONLY and name not in OPT_IN_ONLY:
                    problems.append(f"{name} names {other}, which needs the delete option")
        self.assertEqual(problems, [])

    def test_create_note_errors_name_only_core_tools(self):
        from origin.search_engine.agent.tools import create_note

        src = Path(create_note.__file__).read_text()
        # the string literals of every ToolError(...) in the file
        raised = re.findall(r"ToolError\((.*?)\n\s*\)", src, re.S) + re.findall(
            r"ToolError\(f?\"[^\n]*\"\)", src
        )
        self.assertTrue(raised)
        core = set(surfaces.CORE_TOOLS)
        for text in raised:
            for other in _tool_names(text):
                self.assertIn(other, core, f"create_note error names {other}: {text[:80]}")

    def test_team_folder_error_says_how_to_find_the_folder(self):
        from origin.search_engine.agent.tools import create_note

        src = Path(create_note.__file__).read_text()
        self.assertIn("pass `name`", src)
        self.assertIn("note_type='personal'", src)
