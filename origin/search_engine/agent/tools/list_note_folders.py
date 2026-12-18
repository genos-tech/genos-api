"""`list_note_folders` tool — show how the user's notes are filed.

Two folder spaces live in one table (`PersonalNoteFolder.scope`):

* My-Notes folders (`scope="personal"`): the user's own, owner-scoped,
  never shared.
* Team Notes folders (`scope="team"`): shared folders whose chain carries
  the ACL (`note_folder_role`). Only the ones this user can reach are
  listed, each with their role, so the agent knows where `create_note`
  (note_type='team') may put a note.

Folders are NOT indexed in OpenSearch, so `search_knowledge_base` returns
notes with no folder context; this tool is the agent's only window into
that structure. Each folder comes WITH the notes filed directly in it (plus
the unfiled My-Notes notes), so one call yields the actual organization
tree — enough to answer "what's in my Projects folder?" and to resolve a
folder NAME to the `folder_id` that `create_note` / `update_note` need.

ACL: folders and notes are filtered by `ctx.user_id` + `ctx.team_id`
(server-trusted), never by any id in the LLM args. Read only — no
approval. Folders shared from another team are not listed: the note tools
don't write across teams.

Finding one folder, and paging through one folder (MIP-3356):

* `name` (case-insensitive, contains) and `path` ("Genos Dev/Marketing/Articles",
  case-insensitive, the whole path or its last segments) answer from the
  database, so a folder is found the moment it is created. Search
  (`note_folder` hits) only sees a folder after the 10-minute reindex.
  A filtered call returns just the matching folders, each with its `path`,
  and no notes.
* `folder_id` lists the root notes of ONE folder, 50 at a time, in `note_id` order with a `cursor` (the `next_cursor` of
  the page before), so the 500-note cap of the whole-tree answer does not
  apply. `note_title` keeps the notes whose title contains it.
* A folder's `path` starts at the topmost folder the caller can read: the
  name of a folder above one they may not open is never shown.

Only ROOT notes (`parent_note_id IS NULL`) carry a meaningful
`folder_id`; child notes ride along with their root, so they're omitted
here (the tree shows roots).
"""

from __future__ import annotations

from typing import Any

from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError
from origin.views.utils.note_folder_role import load_team_folder_index, readable_team_folder_roles
from origin.views.utils.note_role import ROLE_EDITOR, ROLE_OWNER

# Defensive cap on how many notes we enumerate per space — note counts are
# typically modest, but a pathological account shouldn't produce a huge
# tool payload. Root notes only.
_MAX_NOTES = 500

_ROLE_LABEL = {ROLE_OWNER: "owner", ROLE_EDITOR: "editor"}

_PAGE_SIZE = 50
# A filtered call returns at most this many folders; narrow with `path` for more.
_MAX_MATCHES = 50
_MAX_DEPTH = 12


def _path_names(folder_id: int, names: dict[int, tuple[str, int | None]], readable) -> list[str]:
    """Names from the topmost readable folder down to this one. The walk goes
    up and stops at a folder the caller may not read (or a missing parent, or
    a loop), so a name above their reach is never shown."""
    out: list[str] = []
    seen: set[int] = set()
    current: int | None = folder_id
    while current is not None and current in names and current not in seen:
        if current not in readable or len(out) >= _MAX_DEPTH:
            break
        seen.add(current)
        name, parent = names[current]
        out.append((name or "").strip())
        current = parent
    out.reverse()
    return out


def _split_path(raw: str) -> list[str]:
    for sep in (">", "\\"):
        raw = raw.replace(sep, "/")
    return [seg.strip().lower() for seg in raw.split("/") if seg.strip()]


def _wanted(entry: dict[str, Any], names: list[str], name: str, path_segments: list[str]) -> bool:
    if name and name not in (entry["name"] or "").lower():
        return False
    if path_segments:
        have = [seg.lower() for seg in names]
        if have[-len(path_segments) :] != path_segments:
            return False
    return True


def _int_arg(args: dict[str, Any], key: str, default: int | None = None) -> int | None:
    raw = args.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ToolError(f"`{key}` must be a whole number.") from None
    if value < 0:
        raise ToolError(f"`{key}` must not be negative.")
    return value


def _all_visible_folders(ctx: ToolContext) -> list[tuple[dict[str, Any], list[str]]]:
    """Every folder the caller can read, both spaces, each with its path."""
    mine = list(
        PersonalNoteFolder.objects.filter(
            team=ctx.team_id, owner=ctx.user_id, scope=PersonalNoteFolder.SCOPE_PERSONAL
        ).values("folder_id", "parent_folder_id", "name")
    )
    personal_names = {f["folder_id"]: (f["name"], f["parent_folder_id"]) for f in mine}
    out = []
    for f in mine:
        names = _path_names(f["folder_id"], personal_names, personal_names)
        entry = {
            "folder_id": f["folder_id"],
            "name": f["name"],
            "path": "/".join(names),
            "parent_folder_id": f["parent_folder_id"],
            "space": "my_notes",
        }
        out.append((entry, names))
    index = load_team_folder_index(ctx.team_id)
    roles = readable_team_folder_roles(ctx.user_id, ctx.team_id, index)
    if roles:
        team_names = {fid: (f.name, f.parent_folder_id) for fid, f in index.items()}
        for folder_id, role in roles.items():
            folder = index.get(folder_id)
            if folder is None:
                continue
            names = _path_names(folder_id, team_names, roles)
            entry = {
                "folder_id": folder_id,
                "name": folder.name,
                "path": "/".join(names),
                "parent_folder_id": folder.parent_folder_id,
                "space": "team_notes",
                "your_role": _ROLE_LABEL.get(role, "viewer"),
                "can_add_notes": role <= ROLE_EDITOR,
            }
            out.append((entry, names))
    return out


def _find_folders(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    name = str(args.get("name") or "").strip().lower()
    path_segments = _split_path(str(args.get("path") or ""))
    if args.get("note_title") or args.get("cursor"):
        raise ToolError("`note_title` and `cursor` go with `folder_id`: name the folder first.")
    if not name and not path_segments:
        raise ToolError("`name` or `path` is empty: give a folder name or a path like A/B/C.")
    hits = [(f, n) for f, n in _all_visible_folders(ctx) if _wanted(f, n, name, path_segments)]
    # An exact name first, then the shorter path, then the path itself.
    hits.sort(
        key=lambda h: (
            (h[0]["name"] or "").strip().lower() != name,
            len(h[1]),
            h[0]["path"].lower(),
        )
    )
    shown = [f for f, _ in hits[:_MAX_MATCHES]]
    note = (
        f" Showing the first {_MAX_MATCHES}: add `path` to narrow."
        if len(hits) > _MAX_MATCHES
        else ""
    )
    return {
        "matches": shown,
        "__summary__": f"{len(hits)} folder(s) match.{note}",
    }


def _list_one_folder(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    folder_id = _int_arg(args, "folder_id")
    limit = _PAGE_SIZE
    after = _int_arg(args, "cursor", 0)
    title = str(args.get("note_title") or "").strip()

    # The folder is resolved from the caller's own reach, never trusted from the id.
    visible = {f["folder_id"]: f for f, _ in _all_visible_folders(ctx)}
    folder = visible.get(folder_id)
    if folder is None:
        raise ToolError(
            f"No folder {folder_id} you can open. Find it with `name` or `path` on list_note_folders."
        )
    qs = PersonalNoteMaster.objects.filter(
        team=ctx.team_id, folder_id=folder_id, parent_note_id__isnull=True
    )
    if folder["space"] == "my_notes":
        qs = qs.filter(owner=ctx.user_id)
    if title:
        qs = qs.filter(title__icontains=title)
    rows = list(
        qs.filter(note_id__gt=after).values("note_id", "title").order_by("note_id")[: limit + 1]
    )
    more = len(rows) > limit
    rows = rows[:limit]
    notes = [{"note_id": r["note_id"], "title": r["title"] or ""} for r in rows]
    out: dict[str, Any] = {"folder": folder, "notes": notes}
    if more:
        out["next_cursor"] = str(rows[-1]["note_id"])
    out["__summary__"] = f"{len(notes)} note(s) in {folder['path'] or folder['name']}" + (
        "; pass next_cursor for more." if more else "."
    )
    return out


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if args.get("folder_id") not in (None, ""):
        if args.get("name") or args.get("path"):
            raise ToolError("Give `folder_id` or `name`/`path`, not both.")
        return _list_one_folder(args, ctx)
    if args.get("name") or args.get("path"):
        return _find_folders(args, ctx)
    if args.get("note_title") or args.get("cursor"):
        raise ToolError("`note_title` and `cursor` go with `folder_id`: name the folder first.")
    return _list_tree(ctx)


def _list_tree(ctx: ToolContext) -> dict[str, Any]:
    folders = list(
        PersonalNoteFolder.objects.filter(
            team=ctx.team_id, owner=ctx.user_id, scope=PersonalNoteFolder.SCOPE_PERSONAL
        )
        .values("folder_id", "parent_folder_id", "name")
        .order_by("name")
    )
    personal_ids = {f["folder_id"] for f in folders}

    root_notes = list(
        PersonalNoteMaster.objects.filter(
            team=ctx.team_id, owner=ctx.user_id, parent_note_id__isnull=True
        )
        .exclude(folder_id__in=_team_folder_ids(ctx))
        # A Genos Skill's body note is not one of the user's notes to list (MIP-2121).
        .exclude(folder_id__in=PersonalNoteFolder.skill_folder_ids())
        .values("note_id", "title", "folder_id")
        .order_by("title")[:_MAX_NOTES]
    )

    notes_by_folder: dict[int, list[dict[str, Any]]] = {}
    top_level_notes: list[dict[str, Any]] = []
    for n in root_notes:
        entry = {"note_id": n["note_id"], "title": n["title"] or ""}
        if n["folder_id"] is None or n["folder_id"] not in personal_ids:
            top_level_notes.append(entry)
        else:
            notes_by_folder.setdefault(n["folder_id"], []).append(entry)

    personal_names = {f["folder_id"]: (f["name"], f["parent_folder_id"]) for f in folders}
    folder_out = [
        {
            "folder_id": f["folder_id"],
            "name": f["name"],
            "path": "/".join(_path_names(f["folder_id"], personal_names, personal_names)),
            "parent_folder_id": f["parent_folder_id"],
            "notes": notes_by_folder.get(f["folder_id"], []),
        }
        for f in folders
    ]

    team_out = _team_folders(ctx)

    return {
        "folders": folder_out,
        "top_level_notes": top_level_notes,
        "team_folders": team_out,
        "__summary__": (
            f"{len(folder_out)} My-Notes folder(s), {len(root_notes)} note(s) "
            f"({len(top_level_notes)} unfiled); {len(team_out)} Team Notes folder(s)."
        ),
    }


def _team_folder_ids(ctx: ToolContext) -> list[int]:
    return list(
        PersonalNoteFolder.objects.filter(
            team=ctx.team_id, scope=PersonalNoteFolder.SCOPE_TEAM
        ).values_list("folder_id", flat=True)
    )


def _team_folders(ctx: ToolContext) -> list[dict[str, Any]]:
    """Team Notes folders this user can reach, with their role and the
    notes filed in each (anyone's — the folder is what shares them)."""
    roles = readable_team_folder_roles(ctx.user_id, ctx.team_id)
    if not roles:
        return []
    index = load_team_folder_index(ctx.team_id)
    team_names = {fid: (f.name, f.parent_folder_id) for fid, f in index.items()}

    notes_by_folder: dict[int, list[dict[str, Any]]] = {}
    for n in (
        PersonalNoteMaster.objects.filter(
            team=ctx.team_id, folder_id__in=list(roles), parent_note_id__isnull=True
        )
        .values("note_id", "title", "folder_id")
        .order_by("title")[:_MAX_NOTES]
    ):
        notes_by_folder.setdefault(n["folder_id"], []).append(
            {"note_id": n["note_id"], "title": n["title"] or ""}
        )

    out = []
    for folder_id, role in roles.items():
        folder = index.get(folder_id)
        if folder is None:
            continue
        out.append(
            {
                "folder_id": folder_id,
                "name": folder.name,
                "path": "/".join(_path_names(folder_id, team_names, roles)),
                "parent_folder_id": folder.parent_folder_id,
                "your_role": _ROLE_LABEL.get(role, "viewer"),
                "can_add_notes": role <= ROLE_EDITOR,
                "notes": notes_by_folder.get(folder_id, []),
            }
        )
    out.sort(key=lambda f: (f["name"] or "").lower())
    return out


LIST_NOTE_FOLDERS = Tool(
    name="list_note_folders",
    description=(
        "Show how the user's notes are organized into sidebar folders. "
        "`folders` are the user's own My-Notes folders (id, name, "
        "parent_folder_id for nesting) WITH the notes filed directly in "
        "each, plus `top_level_notes` (unfiled). `team_folders` are the "
        "Team Notes folders the user can reach, each with `your_role`, "
        "`can_add_notes` and its notes; every folder has a `path`. `name`/`path` "
        "finds folders; `folder_id` lists one folder's notes (`cursor`, `note_title`). Use this to answer questions about "
        "note organization ('what's in my Projects folder?') and to resolve "
        "a folder NAME to its numeric folder_id before create_note (a "
        "My-Notes folder for note_type='personal', a team folder with "
        "can_add_notes for note_type='team') or moving a note with "
        "update_note. Folders are NOT "
        "in search_knowledge_base."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "name": {"type": "STRING"},
            "path": {"type": "STRING"},
            "folder_id": {"type": "INTEGER"},
            "note_title": {"type": "STRING"},
            "cursor": {"type": "STRING"},
        },
    },
    run=_run,
    requires_approval=False,
)
