"""Ready-to-paste markdown links on every task, note and milestone an MCP answer names (MIP-2673).

A connected app had to build the link from `task_id`, `display_id` and `title`, and mostly did not:
replies named items by bare id. Each row of a result that IS a task, a note or a milestone now
carries `link_md`, in the form the comment and body tools already turn into a chip
(`agent/chip_syntax.py`):

    [#MIP-123](task:3841)      [#Release plan](note:task:441)      [#Q3 launch](milestone:12)

Those targets open only inside Genos text, so the row also carries `url_md`, the web address form
for a reply read anywhere else (Ken, 2026-11-29):

    [MIP-123 Long title](https://<app>/workspace/tasks/project/5/task/3841)

An address needs the project, which many rows do not show. It comes from the row itself, else
from the tasks the tool LOADED while it ran (`collecting`), so nothing extra is read. A row whose
project is not known that way gets `link_md` only.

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
* a `<name>_task_id` + `<name>_display_id` pair (a parent, a blocker) gets `<name>_link_md`
  and `<name>_url_md`.
"""

from __future__ import annotations

import os
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, NamedTuple

from django.db.models.signals import post_init, post_save

from origin.models.task.task_models import TaskMaster
from origin.services import app_links

FLAG_ENV = "MCP_RESULT_LINKS"
FIELD = "link_md"
URL_FIELD = "url_md"
_TRUE = frozenset({"1", "true", "yes", "on"})
#: A title in a label is cut here: the row already has the full one.
LABEL_MAX_CHARS = 60

#: Said once, in the server instructions, while the switch is on. The reply comes first (MIP-3229):
#: a `task:` target opens only inside Genos, and a model reading "replies outside it" used `link_md`
#: in a terminal answer.
INSTRUCTION = (
    "In your reply, link items with `url_md`; `link_md` only works in text saved in Genos; "
    "never name an item by its internal id."
)

#: Rows of these tools are notes of one family and do not say so.
_UNTYPED_NOTES = {"list_note_folders": "personal"}
_NOTE_FAMILIES = frozenset({"personal", "task"})
#: Columns a milestone row has and a task row does not.
_MILESTONE_COLUMNS = ("tasks_total", "total_tasks", "folder_id")
#: Keys whose value is somebody's own data under names we must not read as ours.
_OPAQUE_KEYS = frozenset({"custom_fields", "links", "suggested_arguments"})


#: `{task_id: project_id}` of the tasks loaded during the current call; None outside one.
_LOADED: ContextVar[dict[int, int] | None] = ContextVar("mcp_loaded_task_projects", default=None)


def _note_loaded(sender: Any, instance: TaskMaster, **kwargs: Any) -> None:
    projects = _LOADED.get()
    if projects is None:
        return
    # `__dict__`, never the attribute: reading a deferred column would query.
    task_id = instance.__dict__.get("task_id")
    project_id = instance.__dict__.get("project_id")
    if task_id and project_id:
        projects[task_id] = project_id


for _signal in (post_init, post_save):
    _signal.connect(_note_loaded, sender=TaskMaster, dispatch_uid="mcp_result_links")


@contextmanager
def collecting() -> Iterator[dict[int, int]]:
    """While the tool runs: remember the project of each task it loads or saves."""
    projects: dict[int, int] = {}
    token = _LOADED.set(projects)
    try:
        yield projects
    finally:
        _LOADED.reset(token)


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


def web_link(name: Any, url: str) -> str | None:
    # No `<` or `>` either: outside Genos, `<https://…>` in a label is a link of its own.
    label = _label(str(name or "").translate(str.maketrans("", "", "<>")))
    return f"[{label}]({url})" if label else None


def _says_it_has_no_task(row: dict[str, Any]) -> bool:
    """A project-level task note has no task and no chip: it would paste as plain text. Only a row
    that carries where the task would be can say so."""
    if "task_id" in row:
        return _id(row["task_id"]) is None
    where = row.get("parent_context")
    return isinstance(where, dict) and _id(where.get("task_id")) is None


class _Item(NamedTuple):
    """What a row is: `kind` ("task", "milestone", "personal", "task_note"), its id, the name in
    the chip and the name in the web link."""

    kind: str
    item_id: int
    chip_name: Any
    name: Any


_TARGETS = {
    "task": "task",
    "milestone": "milestone",
    "personal": "note:personal",
    "task_note": "note:task",
}


def _row_item(row: dict[str, Any], key: str, tool: str) -> _Item | None:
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
        title = row.get("title") or "Untitled"
        return _Item("task_note" if family == "task" else family, note_id, title, title)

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
        return _Item("milestone", milestone_id, row.get("title"), row.get("title"))

    task_id = _id(row.get("task_id"))
    if task_id is None:
        return None
    if display_id := row.get("display_id"):
        name = f"{display_id} {row.get('title') or ''}"
        return _Item("task", task_id, display_id, name)
    if kind == "task":
        return _Item("task", task_id, row.get("title"), row.get("title"))
    return None


def _row_url(row: dict[str, Any], item: _Item, projects: dict[int, int]) -> str | None:
    """The web address of the row's item, or None when the answer and the loaded tasks do not say
    where it is."""
    if item.kind == "personal":
        return app_links.note_url(item.item_id, team=row.get("space") == "team")
    where = row.get("parent_context")
    where = where if isinstance(where, dict) else {}
    # `path` is the address `save_html_note` itself worked out.
    if item.kind == "task_note" and str(row.get("path") or "").startswith("/workspace/"):
        return app_links.app_url(row["path"])
    task_id = item.item_id if item.kind == "task" else None
    if task_id is None:
        # A task note's task; a milestone's own row.
        task_id = _id(row.get("task_id")) or _id(where.get("task_id"))
    project_id = (
        _id(row.get("project_id")) or _id(where.get("project_id")) or projects.get(task_id or 0)
    )
    if project_id is None:
        return None
    if item.kind == "task":
        return app_links.task_url(project_id, item.item_id)
    if item.kind == "milestone":
        return app_links.milestone_url(project_id, item.item_id)
    if task_id is None:
        return None
    return app_links.task_note_url(project_id, task_id, item.item_id)


def _walk(value: Any, key: str, tool: str, projects: dict[int, int]) -> Any:
    if isinstance(value, list):
        return [_walk(item, key, tool, projects) for item in value]
    if not isinstance(value, dict):
        return value
    out = {k: v if k in _OPAQUE_KEYS else _walk(v, k, tool, projects) for k, v in value.items()}
    if item := _row_item(value, key, tool):
        if link := markdown_link(item.chip_name, f"{_TARGETS[item.kind]}:{item.item_id}"):
            out[FIELD] = link
            if (url := _row_url(value, item, projects)) and (web := web_link(item.name, url)):
                out[URL_FIELD] = web
    for name, display_id in value.items():
        if not (isinstance(name, str) and name.endswith("_display_id") and display_id):
            continue
        prefix = name.removesuffix("_display_id")
        task_id = _id(value.get(f"{prefix}_task_id"))
        if task_id is None or not (link := markdown_link(display_id, f"task:{task_id}")):
            continue
        out[f"{prefix}_{FIELD}"] = link
        # A parent is in its child's project; a blocker may be in any.
        project_id = projects.get(task_id) or (
            _id(value.get("project_id")) if prefix == "parent" else None
        )
        if project_id is not None:
            web = web_link(
                f"{display_id} {value.get(f'{prefix}_title') or ''}",
                app_links.task_url(project_id, task_id),
            )
            if web:
                out[f"{prefix}_{URL_FIELD}"] = web
    return out


def add_links(
    tool: str, payload: dict[str, Any], projects: dict[int, int] | None = None
) -> dict[str, Any]:
    """`payload` with `link_md`, and `url_md` where the address is known, on every item row.
    `projects` is what `collecting` gathered. A new structure; `payload` is not changed."""
    return _walk(payload, "", tool, projects or {})
