"""A project's tasks as a CSV file that the importer reads back (MIP-2743).

The columns are the importer's fields, in its order (`services/task_import.FIELDS`), under headers
it maps by itself. These rules keep the round trip whole:

* A cell a spreadsheet would read as a formula gets a leading apostrophe (`neutralise`). So does
  a formula character inside a cell that follows a `;`, a tab or a line break (MIP-4113): where the
  list separator is `;`, a spreadsheet splits this comma file there and ignores the quoting. The
  importer takes exactly those apostrophes off again (`restore`), and only for a file with these
  headers, so any other CSV is read as before.
* Bullets and dividers of a description are written with `*`, which starts no formula.
* A comma or semicolon inside a tag name is written with a backslash (`join_tags`/`split_tags`).
* `ID` is the display id and `Parent` is the parent's, so the hierarchy comes back. Parents are
  written before their children, so a file cut into parts still imports parts in order.

The file is made in chunks of `CHUNK` tasks: one query for the tree, one per chunk.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator

from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools.blocknote_render import blocks_to_markdown
from origin.services import task_ancestry

HEADERS = (
    "Title",
    "Description",
    "Status",
    "Priority",
    "Assignee",
    "Due date",
    "Start date",
    "Tags",
    "Parent",
    "ID",
)

CHUNK = 500
BOM = "\ufeff"

# A leading `= + - @`, tab or line break, or the full-width forms a Japanese spreadsheet also reads.
# The apostrophes in front are counted too, so a cell that already starts `'=` gets one more and
# `restore` is an exact inverse.
_FORMULA = re.compile("'*[=+\\-@\t\r\n＝＋－＠]")

# The same inside a cell, after a character another spreadsheet may split at. Quotes are passed
# over too: there `"=x` can be read as an empty quoted text followed by `=x`.
_STARTS_AFTER_BREAK = "(?=[\"']*[=+\\-@＝＋－＠])"
_AFTER_BREAK = re.compile("([;\t\r\n])" + _STARTS_AFTER_BREAK)
_MARKED_AFTER_BREAK = re.compile("([;\t\r\n])'" + _STARTS_AFTER_BREAK)

_TAG_SPECIAL = re.compile(r"([\\,;、])")
_TAG_PART = re.compile(r"(?:\\.|\\$|[^\\,;、])+", re.DOTALL)


def neutralise(value: str) -> str:
    value = _AFTER_BREAK.sub(r"\1'", value)
    return "'" + value if _FORMULA.match(value) else value


def restore(value: str) -> str:
    if value.startswith("'") and _FORMULA.match(value, 1):
        value = value[1:]
    return _MARKED_AFTER_BREAK.sub(r"\1", value)


def is_export(headers: list[str]) -> bool:
    """Is this a file this module wrote? A spreadsheet may add or move columns, not lose ours."""
    return {h.lower() for h in HEADERS} <= {h.strip().lower() for h in headers}


def join_tags(names: list[str]) -> str:
    return ", ".join(_TAG_SPECIAL.sub(r"\\\1", name) for name in names)


def split_tags(value: str) -> list[str]:
    parts = _TAG_PART.findall(value)
    return [re.sub(r"\\(.)", r"\1", part, flags=re.DOTALL).strip() for part in parts]


def _project_tasks(project_id):
    return TaskMaster.objects.filter(project_id=project_id, is_deleted=False, is_init_task=False)


def _tree(project_id) -> tuple[list[int], dict[int, int], dict[int, str]]:
    """(ids to write, parents first; child id -> parent id; id -> display number). One query.

    A task that is Deleted, or under a Deleted task or milestone, is left out (MIP-1413)."""
    rows = list(
        _project_tasks(project_id).values_list(*task_ancestry.COLUMNS, "project_task_number")
    )
    narrow = [row[:-1] for row in rows]
    verdicts = task_ancestry.ancestor_verdicts(narrow)
    live = {
        task_id
        for task_id, _, _, _, status, _ in rows
        if task_ancestry.effective(status, verdicts.get(task_id)).status != task_ancestry.DELETED
    }
    numbers = {row[0]: row[-1] for row in rows if row[0] in live}
    backing = {row[1]: row[0] for row in rows if row[3] and row[1] is not None}

    parents: dict[int, int] = {}
    for task_id, milestone_id, parent_id, is_milestone, _, _ in rows:
        if parent_id is None and not is_milestone:
            parent_id = backing.get(milestone_id)
        if task_id in live and parent_id in live and parent_id != task_id:
            parents[task_id] = parent_id

    ordered: list[int] = []
    done: set[int] = set()
    for task_id in sorted(live):
        chain: list[int] = []
        seen: set[int] = set()  # a loop in the links ends the walk
        current = task_id
        while current is not None and current not in done and current not in seen:
            chain.append(current)
            seen.add(current)
            current = parents.get(current)
        ordered.extend(reversed(chain))
        done.update(chain)
    return ordered, parents, numbers


def _display_id(code: str, task_id: int, number: int | None) -> str:
    """`TaskMaster.display_id` from the two narrow values."""
    return f"{code}-{number}" if code and number is not None else f"#{task_id}"


def _tag_names(tags) -> list[str]:
    if not isinstance(tags, list):
        return []
    return [t["tagName"] for t in tags if isinstance(t, dict) and t.get("tagName")]


def _lines(rows: list[list[str]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, quoting=csv.QUOTE_ALL)
    writer.writerows([[neutralise(cell) for cell in row] for row in rows])
    return buffer.getvalue().encode("utf-8", errors="replace")


def stream(project) -> Iterator[bytes]:
    """The file, header first. The caller has already checked that the reader may have it."""
    yield BOM.encode("utf-8") + _lines([list(HEADERS)])
    ordered, parents, numbers = _tree(project.project_id)
    code = project.code or ""
    for start in range(0, len(ordered), CHUNK):
        ids = ordered[start : start + CHUNK]
        found = {
            t["task_id"]: t
            # The project filter again: a task moved away since `_tree` read it stays out.
            for t in _project_tasks(project.project_id)
            .filter(task_id__in=ids)
            .exclude(status=task_ancestry.DELETED)
            .values(
                "task_id",
                "title",
                "content",
                "status",
                "priority",
                "assignee__email",
                "due_date",
                "start_date",
                "tags",
            )
        }
        rows = []
        for task_id in ids:
            task = found.get(task_id)
            if task is None:
                continue
            parent = parents.get(task_id)
            rows.append(
                [
                    task["title"] or "",
                    blocks_to_markdown(task["content"], bullet="*") if task["content"] else "",
                    task["status"] or "",
                    task["priority"] or "",
                    task["assignee__email"] or "",
                    task["due_date"].isoformat() if task["due_date"] else "",
                    task["start_date"].isoformat() if task["start_date"] else "",
                    join_tags(_tag_names(task["tags"])),
                    _display_id(code, parent, numbers.get(parent)) if parent else "",
                    _display_id(code, task_id, numbers.get(task_id)),
                ]
            )
        if rows:
            yield _lines(rows)
