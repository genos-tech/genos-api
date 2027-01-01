"""The Decisions list (MIP-4234): what `NoteDecision` records, and which notes a person is shown.

A decision note is a personal, team, shared or task note carrying the team's Decision tag
(`default_key="decision"`, so a renamed tag still counts). Chat notes are not listed. Who decided,
why and what replaced it are written by a connected AI app through `create_note` / `update_note`
(`agent/tools/note_decision_args.py`). Nothing is read out of a note's text: a note nobody
described is listed without claiming who decided.

`list_decisions` answers with the notes the person's Notes lists would show them in that team, in
a fixed number of queries whatever the number of notes.
"""

from __future__ import annotations

import re
from typing import Any

from origin.models.note.common_note_models import NoteTagLink
from origin.models.note.decision_models import NoteDecision
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services import change_feed
from origin.views.public.mcp.via_privacy import via_for_viewer
from origin.views.utils.note_role import (
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    readable_note_ids,
    without_skill_bodies,
)

MAX_WHY = 300
PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
FAMILIES = {NOTE_TYPE_PERSONAL: "personal", NOTE_TYPE_TASK: "task"}
VIEWS = ("people", "ai", "all")

# The list shows "Use Postgres" for a note titled "Decision: Use Postgres".
_TITLE_PREFIX = re.compile(r"^\s*decision\s*[:：]\s*", re.IGNORECASE)


def short_title(title: str | None) -> str:
    return _TITLE_PREFIX.sub("", title or "", count=1) or (title or "")


def record(team_id, note_type: int, note_id: int, fields: dict[str, Any]) -> NoteDecision:
    """Write the fields given, leaving the others as they are. The caller has already checked that
    the user may edit the note."""
    row, _created = NoteDecision.objects.update_or_create(
        note_type=note_type, note_id=note_id, defaults=fields
    )
    change_feed.bump_notes(
        team_id,
        personal=note_type == NOTE_TYPE_PERSONAL,
        task=note_type == NOTE_TYPE_TASK,
        chat=False,
    )
    return row


def listed_notes(team_id, user_id) -> dict[tuple[int, int], dict[str, Any]]:
    """`{(note_type, note_id): note}`: the team's Decision-tagged notes this person may open."""
    # Local import: the view's module reaches the note tools, which import this one.
    from origin.views.note.task_note_views import _accessible_task_notes_q  # noqa: PLC0415

    links = NoteTagLink.objects.filter(
        tag__team=team_id,
        tag__default_key="decision",
        note_type__in=list(FAMILIES),
    ).values_list("note_type", "note_id")
    tagged: dict[int, set[int]] = {code: set() for code in FAMILIES}
    for note_type, note_id in links:
        tagged[note_type].add(note_id)

    notes: dict[tuple[int, int], dict[str, Any]] = {}
    if tagged[NOTE_TYPE_TASK]:
        # The rule of the Task Notes list (`_listed_task_notes_q`), for the team's own notes.
        for row in TaskNoteMaster.objects.filter(
            _accessible_task_notes_q(team_id, user_id),
            team=team_id,
            note_id__in=tagged[NOTE_TYPE_TASK],
        ).values("note_id", "title", "ts_created_at", "project_id", "task_id"):
            notes[(NOTE_TYPE_TASK, row["note_id"])] = row
    if tagged[NOTE_TYPE_PERSONAL]:
        rows = list(
            PersonalNoteMaster.objects.filter(
                team=team_id, note_id__in=tagged[NOTE_TYPE_PERSONAL]
            ).values("note_id", "title", "ts_created_at", "owner_id")
        )
        # A personal note's owner reads it with no role row (`acl.may_read_note`).
        own = without_skill_bodies(r["note_id"] for r in rows if str(r["owner_id"]) == str(user_id))
        readable = own | readable_note_ids(
            user_id, NOTE_TYPE_PERSONAL, [r["note_id"] for r in rows if r["note_id"] not in own]
        )
        for row in rows:
            if row["note_id"] in readable:
                notes[(NOTE_TYPE_PERSONAL, row["note_id"])] = row
    return notes


def decision_facts(notes) -> dict[tuple[int, int], dict[str, Any]]:
    ids: dict[int, list[int]] = {code: [] for code in FAMILIES}
    for note_type, note_id in notes:
        ids[note_type].append(note_id)
    out: dict[tuple[int, int], dict[str, Any]] = {}
    for note_type, note_ids in ids.items():
        if not note_ids:
            continue
        for row in NoteDecision.objects.filter(note_type=note_type, note_id__in=note_ids).values(
            "note_type",
            "note_id",
            "decided_by_kind",
            "decided_by_id",
            "decided_by__username",
            "ai_app",
            "why",
            "replaces_type",
            "replaces_id",
            "replaces_in_part",
        ):
            out[(row["note_type"], row["note_id"])] = row
    return out


def replacements(notes, facts) -> dict[tuple[int, int], tuple[tuple[int, int], bool]]:
    """`{older note: (newer note, in part)}`, only where the person is shown BOTH: a newer
    decision they cannot open says nothing about the older one. A full replacement wins over a
    partial one, then the newest."""
    found: dict[tuple[int, int], tuple[tuple[bool, Any, tuple[int, int]], bool]] = {}
    for key, row in facts.items():
        older = (row["replaces_type"], row["replaces_id"])
        if older not in notes or older == key:
            continue
        part = row["replaces_in_part"]
        rank = (not part, notes[key]["ts_created_at"], key)
        if older not in found or rank > found[older][0]:
            found[older] = (rank, part)
    return {older: (rank[2], part) for older, (rank, part) in found.items()}


def _member_projects(team_id, user_id, project_ids) -> dict[int, str]:
    """Names of the projects among `project_ids` that the person is on: a note shared with someone
    outside its project names neither the project nor the task."""
    if not project_ids:
        return {}
    return dict(
        ProjectMembers.objects.filter(
            team=team_id, attendee=user_id, project_id__in=project_ids
        ).values_list("project_id", "project__project_name")
    )


def list_decisions(
    *,
    team_id,
    user_id,
    view: str | None = None,
    project_id: int | None = None,
    query: str = "",
    offset: int = 0,
    limit: int = PAGE_SIZE,
) -> dict[str, Any]:
    """One page of the list, newest first. With no `view` it answers the first one: what people
    decided, or everything while nothing says a person did."""
    notes = listed_notes(team_id, user_id)
    facts = decision_facts(notes)
    replaced = replacements(notes, facts)

    def kind(key) -> str:
        return facts.get(key, {}).get("decided_by_kind", "")

    people_total = sum(1 for key in notes if kind(key) == NoteDecision.PERSON)
    view = view if view in VIEWS else ("people" if people_total else "all")
    projects = _member_projects(
        team_id, user_id, {n["project_id"] for n in notes.values() if n.get("project_id")}
    )

    needle = " ".join(query.split()).casefold()
    matched = [
        key
        for key, note in notes.items()
        if (project_id is None or note.get("project_id") == project_id)
        and (
            not needle
            or needle in short_title(note["title"]).casefold()
            or needle in facts.get(key, {}).get("why", "").casefold()
        )
    ]
    counts = {
        "people": sum(1 for key in matched if kind(key) == NoteDecision.PERSON),
        "ai": sum(1 for key in matched if kind(key) == NoteDecision.AI),
        "all": len(matched),
    }
    wanted = {"people": NoteDecision.PERSON, "ai": NoteDecision.AI}.get(view)
    rows = sorted(
        (key for key in matched if wanted is None or kind(key) == wanted),
        key=lambda key: (notes[key]["ts_created_at"], key),
        reverse=True,
    )
    page = rows[offset : offset + limit]

    task_ids = {
        notes[key]["task_id"]
        for key in page
        if notes[key].get("task_id") and notes[key].get("project_id") in projects
    }
    task_keys = (
        {
            task.task_id: task.display_id
            for task in TaskMaster.objects.filter(task_id__in=task_ids)
            .select_related("project")
            .only("task_id", "project_task_number", "project__code")
        }
        if task_ids
        else {}
    )

    items = []
    for key in page:
        note, fact = notes[key], facts.get(key, {})
        decided_by = None
        if fact.get("decided_by_kind") == NoteDecision.PERSON:
            decided_by = {
                "kind": NoteDecision.PERSON,
                "userId": str(fact["decided_by_id"]) if fact["decided_by_id"] else None,
                "name": fact["decided_by__username"],
            }
        elif fact.get("decided_by_kind") == NoteDecision.AI:
            # The app's family as everyone may read it (`SHOW_OAUTH_APP_TO_EVERYONE`).
            shown = via_for_viewer({"kind": "oauth", "app": fact["ai_app"]}, None, None)
            decided_by = {"kind": NoteDecision.AI, "app": shown.get("app")}
        newer = replaced.get(key)
        in_project = note.get("project_id") in projects
        items.append(
            {
                "noteType": FAMILIES[key[0]],
                "noteId": key[1],
                "title": short_title(note["title"]),
                "why": fact.get("why", ""),
                "date": note["ts_created_at"],
                "decidedBy": decided_by,
                "projectId": note.get("project_id"),
                "projectName": projects.get(note.get("project_id")),
                "taskId": note.get("task_id"),
                "taskKey": task_keys.get(note.get("task_id")) if in_project else None,
                "replacedBy": (
                    {
                        "noteType": FAMILIES[newer[0][0]],
                        "noteId": newer[0][1],
                        "projectId": notes[newer[0]].get("project_id"),
                        "taskId": notes[newer[0]].get("task_id"),
                        "title": short_title(notes[newer[0]]["title"]),
                        "inPart": newer[1],
                    }
                    if newer
                    else None
                ),
            }
        )

    return {
        "view": view,
        "counts": counts,
        "total": len(notes),
        "peopleTotal": people_total,
        "projects": [
            {"projectId": pid, "projectName": name}
            for pid, name in sorted(projects.items(), key=lambda p: (p[1] or "").casefold())
        ],
        "items": items,
        "nextOffset": offset + limit if offset + limit < len(rows) else None,
    }
