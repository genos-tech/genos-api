"""A ready-to-paste markdown link on every task, note and milestone an MCP answer names (MIP-2673).

A connected app had to build the link from `task_id`, `display_id` and `title`, and mostly did not:
replies named items by bare id. Each row of a result that IS a task, a note or a milestone now
carries `link_md`, in the form the comment and body tools already turn into a chip
(`agent/chip_syntax.py`):

    [#MIP-123](task:3841)      [#Release plan](note:task:441)      [#Q3 launch](milestone:12)

The switch is `MCP_RESULT_LINKS` (env, default OFF, read on every call). Off, every answer, the
instructions and the descriptions are what they were, byte for byte.

One walker over the finished payload (`tools.call`), not a line in each tool, so the in-app agent,
which shares the registry tools, sees none of it. It reads nothing: a link repeats only the id and
name the row already shows this caller.

What makes a row an item:

* note: `note_id` + `note_type` ("personal" or "task"; a chat note has no chip form, and neither
  has a project-level task note) + `title`;
* milestone: `milestone_id` + `title`, and the row says it is one (`type` / `entity_type`, the
  `milestone` key, or a column only a milestone row has). A TASK also carries `milestone_id`
  (where it sits), so the id alone proves nothing;
* task: `task_id` + `display_id`, or a row typed "task" with a `title`;
* a `<name>_task_id` + `<name>_display_id` pair (a parent, a blocker) gets `<name>_link_md`.
"""

from __future__ import annotations

import os
import unicodedata
from typing import Any

FLAG_ENV = "MCP_RESULT_LINKS"
FIELD = "link_md"
_TRUE = frozenset({"1", "true", "yes", "on"})
#: A title in a label is cut here: the row already has the full one.
LABEL_MAX_CHARS = 60

#: Said once, in the server instructions, while the switch is on.
INSTRUCTION = "Name a task, note or milestone by pasting its `link_md`."

#: Rows of these tools are notes of one family and do not say so.
_UNTYPED_NOTES = {"list_note_folders": "personal"}
_NOTE_FAMILIES = frozenset({"personal", "task"})
#: Columns a milestone row has and a task row does not.
_MILESTONE_COLUMNS = ("tasks_total", "total_tasks", "folder_id")
#: Keys whose value is somebody's own data under names we must not read as ours.
_OPAQUE_KEYS = frozenset({"custom_fields", "links", "suggested_arguments"})


def links_on() -> bool:
    return os.environ.get(FLAG_ENV, "").strip().lower() in _TRUE


def with_instruction(instructions: str) -> str:
    """The handshake text with the sentence about `link_md`, right after the first paragraph (a
    client that cuts long instructions keeps the start). Off: `instructions` unchanged."""
    if not links_on():
        return instructions
    first, separator, rest = instructions.partition("\n\n")
    if not separator:
        return f"{instructions} {INSTRUCTION}"
    return f"{first}\n\n{INSTRUCTION}\n\n{rest}"


def _label(name: Any) -> str:
    """`name` made safe inside `[#…]`: one line, no brackets, backslashes or backticks (a title is
    text somebody typed; it must not close the label early, and a code span would break the link),
    no invisible characters, and short."""
    text = str(name or "")
    text = "".join(
        " " if ch.isspace() else ch
        for ch in text
        if ch.isspace() or unicodedata.category(ch) not in ("Cc", "Cf")
    )
    text = " ".join(text.translate(str.maketrans("", "", "[]\\`")).split())
    if len(text) > LABEL_MAX_CHARS:
        text = text[: LABEL_MAX_CHARS - 1].rstrip() + "…"
    return text


def _id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value) or None
    return None


def markdown_link(name: Any, target: str) -> str | None:
    label = _label(name)
    return f"[#{label}]({target})" if label else None


def _says_it_has_no_task(row: dict[str, Any]) -> bool:
    """A project-level task note has no task and no chip: it would paste as plain text. Only a row
    that carries where the task would be can say so."""
    if "task_id" in row:
        return _id(row["task_id"]) is None
    where = row.get("parent_context")
    return isinstance(where, dict) and _id(where.get("task_id")) is None


def _row_link(row: dict[str, Any], key: str, tool: str) -> str | None:
    kind = row.get("entity_type") or row.get("type")
    if not isinstance(kind, str):
        kind = None

    if row.get("note_id") is not None:
        # Never read as a task: a task note's row names its task too. A search hit carries the
        # key on every kind of row, null where it is not a note.
        family = row.get("note_type") or _UNTYPED_NOTES.get(tool)
        note_id = _id(row.get("note_id"))
        if note_id is None or family not in _NOTE_FAMILIES or "title" not in row:
            return None
        if family == "task" and _says_it_has_no_task(row):
            return None
        return markdown_link(row.get("title") or "Untitled", f"note:{family}:{note_id}")

    # A search hit that is a chat, a to-do or a folder may name the task it hangs from.
    if row.get("entity_type") and kind not in ("task", "milestone"):
        return None

    milestone_id = _id(row.get("milestone_id"))
    if milestone_id is not None and (
        kind == "milestone"
        or key == "milestone"
        or any(column in row for column in _MILESTONE_COLUMNS)
        or (row.get("task_id") is None and "title" in row and kind != "task")
    ):
        return markdown_link(row.get("title"), f"milestone:{milestone_id}")

    task_id = _id(row.get("task_id"))
    if task_id is None:
        return None
    if row.get("display_id"):
        return markdown_link(row["display_id"], f"task:{task_id}")
    if kind == "task":
        return markdown_link(row.get("title"), f"task:{task_id}")
    return None


def _walk(value: Any, key: str, tool: str) -> Any:
    if isinstance(value, list):
        return [_walk(item, key, tool) for item in value]
    if not isinstance(value, dict):
        return value
    out = {k: v if k in _OPAQUE_KEYS else _walk(v, k, tool) for k, v in value.items()}
    if link := _row_link(value, key, tool):
        out[FIELD] = link
    for name, display_id in value.items():
        if not (isinstance(name, str) and name.endswith("_display_id") and display_id):
            continue
        prefix = name.removesuffix("_display_id")
        task_id = _id(value.get(f"{prefix}_task_id"))
        if task_id is not None and (link := markdown_link(display_id, f"task:{task_id}")):
            out[f"{prefix}_{FIELD}"] = link
    return out


def add_links(tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    """`payload` with `link_md` on every item row. A new structure; `payload` is not changed."""
    return _walk(payload, "", tool)
