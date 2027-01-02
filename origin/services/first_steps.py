"""The first steps of a new person (MIP-4187): has an AI app connected, and what did it write first.

Read by `GET /api/v2/agent/first-steps/`, which the web app asks every few seconds while a person
connects Claude and gives it a first job. Only stored facts are answered, about the asking person
alone, in one team:

* **connected**: a live connected app (not ended, not paused) that may use this team.
* **record**: the first thing an AI app wrote for this person here: a task (its `CREATED` activity
  row carries `via`) or a note (its first saved version carries `via`). A `via` is stamped only on
  a write made through a connected app or an API key (`services/write_via`). Nothing is made up: a
  person with no such row gets `record: null`. A task is shown before a note, with its sub-tasks
  (or, without any, its checklist) as the steps.

Only what the person may open: tasks of projects they reach in this team, and notes by the one rule
of `note_scope`. Nothing here is new tracking; it reads rows the app already keeps.

The answer while waiting costs a handful of queries, whatever the team's size.
"""

from __future__ import annotations

import re
from typing import Any

from origin.models.common.mcp_connection_models import McpConnection
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools.base import ToolContext
from origin.services.mcp_client_family import COUNTED_FAMILIES, app_family
from origin.services.note_scope import readable_note_rows
from origin.services.plain_text import body_text
from origin.services.write_via import RECORDED_KINDS
from origin.views.utils.scope_guards import reachable_project_ids

# The newest work of a person who has just started is small; these bound a person who opens the
# page after months of it.
SCAN_LIMIT = 200
STEP_LIMIT = 8
PREVIEW_CHARS = 280
# The longest unfinished word the preview drops to end at a whole one. Text with no space that near
# (Japanese, Chinese, a long address) is cut at a character.
LONGEST_WORD = 40
DECISION_PREFIX = "Decision:"
DONE_STATUS = "Closed"
NOTE_PERSONAL, NOTE_TASK, NOTE_CHAT = 1, 2, 3


def preview(text: str) -> str:
    """`text` in at most `PREVIEW_CHARS`, ending with "…" when more follows (MIP-4308)."""
    if len(text) <= PREVIEW_CHARS:
        return text
    cut = text[: PREVIEW_CHARS - 1]
    if not text[len(cut)].isspace():
        unfinished = re.search(r"\s\S{0,%d}$" % LONGEST_WORD, cut)
        if unfinished:
            cut = cut[: unfinished.start()]
    return cut.rstrip() + "…"


def build(*, viewer_id: Any, team_id: str) -> dict:
    connected, app = _connection(viewer_id, team_id)
    return {"connected": connected, "app": app, "record": _record(viewer_id, team_id)}


def _connection(viewer_id: Any, team_id: str) -> tuple[bool, str | None]:
    """Is a live app connected to this team, and which official one (`claude` first)."""
    rows = McpConnection.objects.filter(
        user_id=viewer_id, revoked_at__isnull=True, suspended_at__isnull=True
    ).select_related("application")
    here = [c for c in rows if str(team_id) in (c.team_ids or [])]
    families = {app_family(c.application) for c in here}
    return bool(here), next((f for f in COUNTED_FAMILIES if f in families), None)


def _family(via: Any) -> str | None:
    app = via.get("app") if isinstance(via, dict) else None
    return app if app in COUNTED_FAMILIES else None


def _record(viewer_id: Any, team_id: str) -> dict | None:
    projects = reachable_project_ids(viewer_id, team_id)
    task_rows = _created_tasks(viewer_id, projects)
    notes = _created_notes(viewer_id, team_id)
    if not task_rows and not notes:
        return None
    decisions = sum(1 for n in notes if n["title"].startswith(DECISION_PREFIX))
    counts = {"tasks": 0, "steps": 0, "notes": len(notes) - decisions, "decisions": decisions}
    if task_rows:
        return _task_record(task_rows, projects, counts)
    return _note_record(notes[0], counts)


def _created_tasks(viewer_id: Any, projects: list) -> list[dict]:
    """The tasks an AI app created for this person, oldest first."""
    return list(
        TaskActivity.objects.filter(
            actor_id=viewer_id,
            action_type=TaskActivityActionType.CREATED,
            metadata__via__kind__in=sorted(RECORDED_KINDS),
            task__project_id__in=projects,
            task__project__is_deleted=False,
            task__is_deleted=False,
        )
        .order_by("ts_created_at", "activity_id")
        .values("task_id", "task__parent_task_id", "ts_created_at", "metadata")[:SCAN_LIMIT]
    )


def _task_record(rows: list[dict], projects: list, counts: dict) -> dict:
    made = {r["task_id"]: r for r in rows}
    # The first task, or the one above it that the app also made (a plan's own row).
    head_id = rows[0]["task_id"]
    seen = {head_id}
    while (parent := made[head_id]["task__parent_task_id"]) in made and parent not in seen:
        seen.add(parent)
        head_id = parent
    head = TaskMaster.objects.select_related("project").get(task_id=head_id)

    children = TaskMaster.objects.filter(
        parent_task_id=head_id, project_id__in=projects, is_deleted=False
    ).order_by("task_id")
    steps = [
        {"title": title, "done": status == DONE_STATUS}
        for title, status in children.values_list("title", "status")[:SCAN_LIMIT]
    ] or _checklist(head.content)

    counts["tasks"] = sum(1 for r in rows if r["task__parent_task_id"] not in made)
    counts["steps"] = len(steps)
    return {
        "kind": "task",
        "app": _family(made[head_id]["metadata"].get("via")),
        "at": rows[0]["ts_created_at"].isoformat(),
        "title": head.title,
        "display_id": head.display_id,
        "task": {"task_id": head.task_id, "project_id": head.project_id},
        "steps": steps[:STEP_LIMIT],
        "counts": counts,
    }


def _checklist(body: Any) -> list[dict]:
    """The check-list lines of a task body, in reading order."""
    out: list[dict] = []
    stack = list(reversed(body)) if isinstance(body, list) else []
    while stack and len(out) < SCAN_LIMIT:
        block = stack.pop()
        if not isinstance(block, dict):
            continue
        if block.get("type") == "checkListItem":
            props = block.get("props")
            text = body_text([{**block, "children": []}]).strip()
            if text:
                done = isinstance(props, dict) and props.get("checked") is True
                out.append({"title": preview(text), "done": done})
        if isinstance(block.get("children"), list):
            stack.extend(reversed(block["children"]))
    return out


def _created_notes(viewer_id: Any, team_id: str) -> list[dict]:
    """The notes an AI app wrote first for this person and that they can still open, oldest
    first. A skill's own body note is not a piece of work and is left out."""
    rows = list(
        NoteVersionMaster.objects.filter(
            team_id=team_id,
            editor_id=viewer_id,
            version_no=1,
            via__kind__in=sorted(RECORDED_KINDS),
        )
        .order_by("ts_created_at", "id")
        .values("note_type", "note_id", "via", "ts_created_at")[:SCAN_LIMIT]
    )
    if not rows:
        return []
    readable = readable_note_rows(
        ToolContext(team_id=str(team_id), user_id=str(viewer_id)),
        {(r["note_type"], r["note_id"]) for r in rows},
    )
    skill_notes = PersonalNoteMaster.skill_subtree_ids(viewer_id)
    out = []
    for r in rows:
        key = (r["note_type"], r["note_id"])
        note = readable.get(key)
        if note is None or (key[0] == NOTE_PERSONAL and key[1] in skill_notes):
            continue
        out.append({**r, "title": note.title or ""})
    return out


def _note_record(note: dict, counts: dict) -> dict:
    note_type, note_id = note["note_type"], note["note_id"]
    model = {
        NOTE_PERSONAL: PersonalNoteMaster,
        NOTE_TASK: TaskNoteMaster,
        NOTE_CHAT: ChatNoteMaster,
    }[note_type]
    row = model.objects.get(note_id=note_id)
    where: dict[str, Any] = {"note_type": note_type, "note_id": note_id}
    if note_type == NOTE_PERSONAL:
        where["team_folder"] = PersonalNoteFolder.objects.filter(
            folder_id=row.folder_id, scope=PersonalNoteFolder.SCOPE_TEAM
        ).exists()
    elif note_type == NOTE_TASK:
        where |= {"project_id": row.project_id, "task_id": row.task_id}
    else:
        where |= {
            "chat_type": row.chat_type,
            "chat_id": str(row.channel_id),
            "thread_id": str(row.thread_root_id) if row.thread_root_id else None,
        }
    return {
        "kind": "note",
        "app": _family(note["via"]),
        "at": note["ts_created_at"].isoformat(),
        "title": note["title"],
        "note": where,
        "preview": preview(body_text(row.body)),
        "steps": [],
        "counts": counts,
    }
