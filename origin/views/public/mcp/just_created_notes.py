"""Notes written minutes ago, on a `search_workspace` answer (MIP-4290), MCP only.

The index job that leaves a new task out of search (`just_created`, MIP-4275) leaves a new note
out too, so a second AI session wrote the same note again. This `augment` reads the newest notes
from the database and lists, under `just_created_notes`, the ones whose title matches the query.

A note is listed only when `get_note` would open it for the caller (`readable_note_rows`), and the
search's own narrowing arguments apply. No model, no index, no credits. The in-app agent shares
the search tool and is left as it was.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from django.db.models import Q
from django.utils import timezone

from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.search_window import SearchWindow
from origin.services import task_duplicates
from origin.services.note_scope import readable_note_rows
from origin.services.note_tags import tag_names_by_note
from origin.views.public.mcp import just_created
from origin.views.utils.note_folder_role import effective_folder_ids
from origin.views.utils.note_role import NOTE_TYPE_CHAT, NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK

log = logging.getLogger(__name__)

FIELD = "just_created_notes"
MAX_ROWS = 5
#: Newest notes of the window, of each family, whose titles are read.
SCAN_LIMIT = 200

_FAMILIES = (
    (NOTE_TYPE_PERSONAL, "personal", PersonalNoteMaster),
    (NOTE_TYPE_TASK, "task", TaskNoteMaster),
    (NOTE_TYPE_CHAT, "chat", ChatNoteMaster),
)


def _scopes(args: dict[str, Any], ctx: ToolContext) -> dict[int, Q]:
    """The search's narrowing arguments as one `Q` per note family that can still match."""
    types = args.get("entity_types")
    if isinstance(types, list) and types and "note" not in types:
        return {}
    q = Q()
    if person := str(args.get("person_id") or "").strip():
        try:
            q &= Q(owner_id=str(uuid.UUID(person)))
        except ValueError:
            return {}  # the search matches nothing for such an id too
    window = SearchWindow.from_args(args, ctx)
    if window.after:
        q &= Q(ts_updated_at__gte=window.after)
    if window.before:
        q &= Q(ts_updated_at__lte=window.before)
    project_id = just_created._int(args.get("project_id"))
    milestone_id = just_created._int(args.get("milestone_id"))
    if not (project_id or milestone_id):
        return {code: q for code, _family, _model in _FAMILIES}
    # Only a task note says which project it is in.
    if project_id:
        q &= Q(project_id=project_id)
    if milestone_id:
        q &= Q(task__milestone_id=milestone_id)
    return {NOTE_TYPE_TASK: q}


def _matches(args: dict[str, Any], ctx: ToolContext, found: set[tuple[str, int]]) -> list[tuple]:
    """`(score, made, code, family, note_id)` of the newest notes whose titles match, best first,
    without the ones the search found. Not yet checked for access."""
    query = task_duplicates.title_key(str(args.get("query") or ""))
    if not query.plain:
        return []
    scopes = _scopes(args, ctx)
    since = timezone.now() - just_created.WINDOW
    matches = []
    for code, family, model in _FAMILIES:
        if code not in scopes:
            continue
        recent = (
            model.objects.filter(scopes[code], team_id=ctx.team_id, ts_created_at__gte=since)
            .order_by("-ts_created_at")
            .values_list("note_id", "title", "ts_created_at")[:SCAN_LIMIT]
        )
        for note_id, title, made in recent:
            if (family, note_id) in found:
                continue
            if score := just_created.score(query, task_duplicates.title_key(title or "")):
                matches.append((score, made, code, family, note_id))
    matches.sort(key=lambda match: (match[0], match[1]), reverse=True)
    return matches


def _rows(
    args: dict[str, Any], ctx: ToolContext, found: set[tuple[str, int]]
) -> list[dict[str, Any]]:
    matches = _matches(args, ctx, found)
    if not matches:
        return []
    readable = readable_note_rows(ctx, [(code, note_id) for *_, code, _f, note_id in matches])
    # A skill's text is not a note the search surfaces (MIP-2121).
    skills = PersonalNoteMaster.skill_body_ids(
        [note_id for *_, code, _f, note_id in matches if code == NOTE_TYPE_PERSONAL]
    )
    matches = [
        m
        for m in matches
        if (m[2], m[4]) in readable and not (m[2] == NOTE_TYPE_PERSONAL and m[4] in skills)
    ]
    if wanted := args.get("note_tags"):
        wanted = {str(tag).strip().casefold() for tag in wanted}
        tagged = {
            (code, note_id)
            for code, _family, _model in _FAMILIES
            for note_id, names in tag_names_by_note(
                code, [m[4] for m in matches if m[2] == code]
            ).items()
            if wanted & set(names)
        }
        matches = [m for m in matches if (m[2], m[4]) in tagged]
    matches = matches[:MAX_ROWS]

    # What a link needs: a task note's task and project, and which personal notes are Team Notes.
    task_notes = {
        row["note_id"]: row
        for row in TaskNoteMaster.objects.filter(
            note_id__in=[m[4] for m in matches if m[2] == NOTE_TYPE_TASK]
        ).values("note_id", "task_id", "project_id")
    }
    folders = effective_folder_ids([m[4] for m in matches if m[2] == NOTE_TYPE_PERSONAL])
    team_folders = set(
        PersonalNoteFolder.objects.filter(
            folder_id__in=[f for f in folders.values() if f is not None],
            scope=PersonalNoteFolder.SCOPE_TEAM,
        ).values_list("folder_id", flat=True)
    )

    rows = []
    for _score, made, code, family, note_id in matches:
        row = {
            "note_id": note_id,
            "note_type": family,
            "title": readable[(code, note_id)].title,
            "created": just_created._ago(made),
        }
        if code == NOTE_TYPE_TASK and (where := task_notes.get(note_id)):
            row.update(task_id=where["task_id"], project_id=where["project_id"])
        elif code == NOTE_TYPE_PERSONAL and folders.get(note_id) in team_folders:
            row["space"] = "team"
        rows.append(row)
    return rows


def with_just_created_notes(payload: dict, args: dict, mcp_args: dict, ctx: ToolContext) -> dict:
    """`search_workspace`: add `just_created_notes` and say so in the summary. Never fails the
    search."""
    if not isinstance(payload, dict):
        return payload
    try:
        found = {
            (match.get("note_type"), just_created._int(match.get("note_id")))
            for match in payload.get("matches") or []
            if match.get("entity_type") == "note"
        }
        rows = _rows(args, ctx, found)
    except Exception as e:  # noqa: BLE001 - a hint must never break the read
        log.warning("just_created_notes lookup failed: %s", type(e).__name__)
        return payload
    if not rows:
        return payload
    minutes = int(just_created.WINDOW.total_seconds() // 60)
    note = (
        f"{len(rows)} note(s) made in the last {minutes} minutes also match: see `{FIELD}` "
        "(search may not hold them yet). Read one with `get_note` before you write a new note."
    )
    summary = payload.get("__summary__")
    return {
        **payload,
        FIELD: rows,
        "__summary__": f"{summary}\n{note}" if summary else note,
    }
