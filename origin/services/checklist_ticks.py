"""A check box a person ticked on a note line that names a task (MIP-4252).

The person did their part in a checklist; the task it names still says it waits. This finds such
lines when the task is read, so the reader sees who did what and when. Nothing is stored, no status
changes, and only notes the reader may open are looked at: the task's project's Task Notes and the
team's personal and team notes, edited in the last `DAYS` days.

A line counts when a PERSON changed it: its box is ticked now, or it has text under it now, and an
older saved version had the same line otherwise. A line written already ticked, or ticked by an AI
app, is not news. The tick and the text under it are judged apart, so that what an AI app added is
never reported as the person's. Lines are matched by their text, then by their block id: an AI app that rewrites a
note makes new ids, and a person may reword the line they tick.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from django.utils import timezone

from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.views.utils.note_role import (
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    readable_note_ids,
    without_skill_bodies,
)

DAYS = 30
MAX_LINES = 3
#: Notes with the task's chip looked into, newest edit first; versions walked back in each.
MAX_NOTES = 10
MAX_VERSIONS = 30
_LINE_CHARS = 200
_UNDER_CHARS = 300
_NOTE_TYPES = {"task": NOTE_TYPE_TASK, "personal": NOTE_TYPE_PERSONAL}
#: The task ids of a body's `#` chips: the expression the indexes of migration 0365 hold. If the
#: two drift, the indexes are no longer used and every recent note of the team is read again.
CHIP_TASK_IDS_SQL = (
    """jsonb_path_query_array({column}, '$.** ? (@.type == "hashTask").props.taskId'::jsonpath)"""
)


def _inline_text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    out = []
    for item in content:
        if not isinstance(item, dict):
            continue
        props = item.get("props") or {}
        kind = item.get("type")
        if kind == "text":
            out.append(str(item.get("text") or ""))
        elif kind == "link":
            out.append(_inline_text(item.get("content")))
        elif kind == "hashTask":
            out.append(str(props.get("displayId") or "#task"))
        elif kind == "mention":
            out.append(f"@{props.get('username') or ''}")
    return "".join(out)


def _names(content: Any, task_id: str) -> bool:
    return isinstance(content, list) and any(
        isinstance(item, dict)
        and item.get("type") == "hashTask"
        and str((item.get("props") or {}).get("taskId")) == task_id
        for item in content
    )


def _text_under(block: dict) -> str:
    parts = []
    for child in block.get("children") or []:
        if isinstance(child, dict):
            parts += [_inline_text(child.get("content")).strip(), _text_under(child)]
    return " / ".join(p for p in parts if p)


def task_lines(body: Any, task_id: str) -> dict[str, tuple[bool, str, str]]:
    """`{line: (ticked, text under it, block id)}` for the check box lines that name the task."""
    found: dict[str, tuple[bool, str, str]] = {}
    stack = list(reversed(body)) if isinstance(body, list) else []
    while stack:
        block = stack.pop()
        if not isinstance(block, dict):
            continue
        stack.extend(reversed(block.get("children") or []))
        if block.get("type") == "checkListItem" and _names(block.get("content"), task_id):
            line = " ".join(_inline_text(block.get("content")).split())
            ticked = bool((block.get("props") or {}).get("checked"))
            found[line] = (ticked, _text_under(block), str(block.get("id") or ""))
    return found


def _changes(note_type: int, note_id: int, task_id: str, now_lines: dict) -> dict[str, dict]:
    """`{line: {part: version row}}` for the parts (0 ticked, 1 text under) a person set.

    Walks the versions newest first, once. For each line and each of "ticked" and "text under",
    the oldest version of the run that has today's value is the one that set it; it counts when
    the version before it had the line with another value."""
    wanted = {
        (line, part): value
        for line, state in now_lines.items()
        for part, value in enumerate(state[:2])
        if value
    }
    setter: dict[tuple[str, int], dict] = {}
    found: dict[str, dict] = {}
    rows = (
        NoteVersionMaster.objects.filter(note_type=note_type, note_id=note_id)
        .order_by("-version_no")
        .values("editor_id", "editor__username", "via", "no_fold", "ts_updated_at", "body")
    )[:MAX_VERSIONS]
    for row in rows.iterator(chunk_size=5):
        lines = task_lines(row.pop("body"), task_id)
        by_id = {state[2]: state for state in lines.values() if state[2]}
        for key in list(wanted):
            line, part = key
            old = lines.get(line) or by_id.get(now_lines[line][2])
            if old is None:
                del wanted[key]  # the line begins after this version: born that way
            elif old[part] == wanted[key]:
                setter[key] = row
            else:
                del wanted[key]
                by = setter.get(key)
                if by and by["editor_id"] and not by["via"] and not by["no_fold"]:
                    found.setdefault(line, {})[part] = by
        if not wanted:
            break
    return found


def _candidates(task, user_id: str, team_id: str, since) -> list[tuple[str, dict]]:
    """`(family, {note_id, title, body})` of the readable notes that carry the task's chip. What the
    caller may read is settled before the newest `MAX_NOTES` are taken, and before a body is
    loaded, so notes of other people never crowd theirs out."""
    from origin.views.note.task_note_views import _accessible_task_notes_q  # noqa: PLC0415

    def with_chip(queryset):
        ids = CHIP_TASK_IDS_SQL.format(column=f'"{queryset.model._meta.db_table}"."body"')
        # A chip holds the id as text or as a number, by the app that wrote it.
        return (
            queryset.filter(team=team_id, ts_updated_at__gte=since)
            .extra(
                where=[f"({ids} @> %s::jsonb OR {ids} @> %s::jsonb)"],
                params=[json.dumps([str(task.task_id)]), json.dumps([int(task.task_id)])],
            )
            .order_by("-ts_updated_at")
        )

    fields = ("note_id", "title", "body", "ts_updated_at")
    notes = [
        ("task", row)
        for row in with_chip(
            TaskNoteMaster.objects.filter(
                _accessible_task_notes_q(team_id, user_id), project_id=task.project_id
            )
        ).values(*fields)[:MAX_NOTES]
    ]
    found = list(with_chip(PersonalNoteMaster.objects.all()).values_list("note_id", "owner_id"))
    if found:
        own = without_skill_bodies(
            [note_id for note_id, owner in found if str(owner) == str(user_id)]
        )
        shared = readable_note_ids(user_id, NOTE_TYPE_PERSONAL, [note_id for note_id, _ in found])
        mine = [note_id for note_id, _ in found if note_id in own or note_id in shared]
        notes += [
            ("personal", row)
            for row in PersonalNoteMaster.objects.filter(note_id__in=mine[:MAX_NOTES]).values(
                *fields
            )
        ]
    notes.sort(key=lambda pair: pair[1]["ts_updated_at"], reverse=True)
    return notes[:MAX_NOTES]


def ticked_lines(task, user_id: str, team_id: str) -> list[dict[str, Any]]:
    """The newest `MAX_LINES` lines a person ticked or wrote under, newest first. `at` is a
    datetime. The caller has checked that `user_id` may read `task`."""
    since = timezone.now() - timedelta(days=DAYS)
    task_id = str(task.task_id)
    out: list[dict[str, Any]] = []
    for family, note in _candidates(task, user_id, team_id, since):
        lines = {k: v for k, v in task_lines(note["body"], task_id).items() if v[0] or v[1]}
        if not lines:
            continue
        for line, parts in _changes(_NOTE_TYPES[family], note["note_id"], task_id, lines).items():
            parts = {part: row for part, row in parts.items() if row["ts_updated_at"] >= since}
            if not parts:
                continue
            by = max(parts.values(), key=lambda row: row["ts_updated_at"])
            under = lines[line][1]
            out.append(
                {
                    "note_type": family,
                    "note_id": note["note_id"],
                    "note": note["title"] or "",
                    "line": line[:_LINE_CHARS],
                    **({"ticked": True} if 0 in parts else {}),
                    **({"under": under[:_UNDER_CHARS]} if 1 in parts else {}),
                    "by": by["editor__username"],
                    "at": by["ts_updated_at"],
                }
            )
    out.sort(key=lambda row: row["at"], reverse=True)
    return out[:MAX_LINES]
