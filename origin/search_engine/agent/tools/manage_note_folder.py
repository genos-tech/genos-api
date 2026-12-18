"""`manage_note_folder` write tool (MIP-883, MIP-3355): create, rename or move a folder.

The rules are the pages' (`origin.services.note_folder_manage`). Two folder spaces
share one table: My Notes folders belong to one person, and Team Notes folders carry
the access rules for the notes filed in them.

What is left out on purpose:

* **Visibility and sharing.** A new top-level Team Notes folder is created private to
  its creator; "public" would give every teammate Editor on whatever is filed there,
  and on MCP no one is asked first. A subfolder inherits from its parent, as the page
  does by default.
* **Deleting.** It is its own tool.
* **Other teams' folders.** A folder another team shared with you is theirs to
  organize; the note tools do not write across teams.

Moving (`move`, MIP-3355) is the page's own rule from the same service: a My Notes
folder moves only under the owner's other My Notes folders; a Team Notes folder needs
Owner on it (the page asks Editor; the tool asks more, because nobody is watching the
tree change) and Editor on the target, in the same team and space, never under itself
or its own subfolder. A folder in another team, or another person's My Notes folder,
reads as missing.

Approval flow: `requires_approval=True`.
"""

from __future__ import annotations

from typing import Any

from apis.request_id import log_failure
from origin.models.note.personal_note_models import PersonalNoteFolder
from origin.search_engine.agent.tools.base import Tool, ToolContext, ToolError
from origin.services.note_folder_manage import (
    FolderRefused,
    create_personal_folder,
    create_team_folder,
    move_personal_folder,
    move_team_folder,
    rename_personal_folder,
    rename_team_folder,
)

_ACTIONS = ("create", "rename", "move")
_SPACES = ("personal", "team")


def _folder_id(raw: Any, name: str) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ToolError(
            f"`{name}` must be an integer (got {raw!r}). Get ids from list_note_folders."
        )


def _folder_in_team(folder_id: int, ctx: ToolContext) -> PersonalNoteFolder:
    folder = PersonalNoteFolder.objects.filter(folder_id=folder_id, team=ctx.team_id).first()
    # Another person's My Notes folder reads as missing, as it does on the page.
    if folder is None or (
        folder.scope == PersonalNoteFolder.SCOPE_PERSONAL and str(folder.owner_id) != ctx.user_id
    ):
        raise ToolError(f"Folder {folder_id} not found. Call list_note_folders for the ids.")
    return folder


def _describe(folder: PersonalNoteFolder) -> dict[str, Any]:
    out: dict[str, Any] = {
        "folder_id": folder.folder_id,
        "name": folder.name,
        "space": folder.scope,
        "parent_folder_id": folder.parent_folder_id,
    }
    if folder.scope == PersonalNoteFolder.SCOPE_TEAM:
        out["visibility"] = folder.visibility or "inherits"
    return out


def _create(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    space = args.get("space")
    if space is not None and space not in _SPACES:
        raise ToolError(f"`space` must be one of {list(_SPACES)} (got {space!r}).")

    parent_id = None
    if args.get("parent_folder_id") is not None:
        parent_id = _folder_id(args["parent_folder_id"], "parent_folder_id")
        parent = _folder_in_team(parent_id, ctx)
        if space is not None and space != parent.scope:
            raise ToolError(
                f"Folder {parent_id} is in {parent.scope} notes, so a folder inside it is too. "
                "Leave `space` out, or choose a parent in the space you mean."
            )
        space = parent.scope
    space = space or "personal"

    try:
        if space == "personal":
            folder = create_personal_folder(
                team_id=ctx.team_id,
                owner_id=ctx.user_id,
                name=args.get("name"),
                parent_folder_id=parent_id,
            )
        else:
            # A top-level folder has to state a visibility; this tool states the
            # narrow one. A subfolder inherits.
            folder, _owning_team_id = create_team_folder(
                team_id=ctx.team_id,
                user_id=ctx.user_id,
                name=args.get("name"),
                parent_folder_id=parent_id,
                visibility=PersonalNoteFolder.VISIBILITY_PRIVATE if parent_id is None else None,
            )
    except FolderRefused as refused:
        raise ToolError(f"{refused.message} Nothing was created.")
    except Exception as e:  # noqa: BLE001
        ref = log_failure("manage_note_folder create failed", e)
        raise ToolError(f"Failed to create the folder (ref {ref}).")

    where = "Team Notes" if space == "team" else "My Notes"
    summary = f'Created the {where} folder "{folder.name}"'
    if space == "team" and parent_id is None:
        summary += ". It is private to you; this tool can't share a folder or change who sees it"
    return {**_describe(folder), "__summary__": summary}


def _rename(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    folder_id = _folder_id(args.get("folder_id"), "folder_id")
    existing = _folder_in_team(folder_id, ctx)
    before = existing.name
    try:
        if existing.scope == PersonalNoteFolder.SCOPE_PERSONAL:
            folder = rename_personal_folder(
                team_id=ctx.team_id,
                owner_id=ctx.user_id,
                folder_id=folder_id,
                name=args.get("name"),
            )
        else:
            folder = rename_team_folder(
                team_id=ctx.team_id,
                user_id=ctx.user_id,
                folder_id=folder_id,
                name=args.get("name"),
            )
    except FolderRefused as refused:
        raise ToolError(f"{refused.message} Nothing was changed.")
    except Exception as e:  # noqa: BLE001
        ref = log_failure("manage_note_folder rename failed", e)
        raise ToolError(f"Failed to rename the folder (ref {ref}).")
    return {
        **_describe(folder),
        "previous_name": before,
        "__summary__": f'Renamed the folder "{before}" to "{folder.name}"',
    }


def _path(folder: PersonalNoteFolder | None) -> str:
    """ "Work / Q4 / Plans": the names from the top down. Bounded, so a corrupt loop
    cannot spin."""
    names: list[str] = []
    seen: set[int] = set()
    while folder is not None and folder.folder_id not in seen and len(names) < 50:
        seen.add(folder.folder_id)
        names.append(folder.name)
        folder = (
            PersonalNoteFolder.objects.filter(
                folder_id=folder.parent_folder_id, team=folder.team_id, scope=folder.scope
            ).first()
            if folder.parent_folder_id is not None
            else None
        )
    return " / ".join(reversed(names))


def _parent_label(parent_id: int | None, scope: str, team_id: str) -> str:
    if parent_id is None:
        return "the top level"
    parent = PersonalNoteFolder.objects.filter(
        folder_id=parent_id, team=team_id, scope=scope
    ).first()
    return f'"{parent.name}" (folder {parent_id})' if parent else f"folder {parent_id}"


def _move(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    folder_id = _folder_id(args.get("folder_id"), "folder_id")
    if "parent_folder_id" not in args:
        raise ToolError(
            "`parent_folder_id` is required for move: the folder to move it into, or null "
            "for the top level of its space."
        )
    target = args["parent_folder_id"]
    target_id = None if target is None else _folder_id(target, "parent_folder_id")
    existing = _folder_in_team(folder_id, ctx)
    old_parent_id = existing.parent_folder_id
    old_path = _path(existing)
    try:
        if existing.scope == PersonalNoteFolder.SCOPE_PERSONAL:
            folder = move_personal_folder(
                team_id=ctx.team_id,
                owner_id=ctx.user_id,
                folder_id=folder_id,
                target_parent_id=target_id,
            )
        else:
            folder = move_team_folder(
                team_id=ctx.team_id,
                user_id=ctx.user_id,
                folder_id=folder_id,
                target_parent_id=target_id,
                require_owner=True,
            )
    except FolderRefused as refused:
        raise ToolError(f"{refused.message} Nothing was changed.")
    except Exception as e:  # noqa: BLE001
        ref = log_failure("manage_note_folder move failed", e)
        raise ToolError(f"Failed to move the folder (ref {ref}).")
    old_label = _parent_label(old_parent_id, folder.scope, ctx.team_id)
    new_label = _parent_label(folder.parent_folder_id, folder.scope, ctx.team_id)
    path = _path(folder)
    return {
        **_describe(folder),
        "previous_parent_folder_id": old_parent_id,
        "previous_path": old_path,
        "path": path,
        "__summary__": f'Moved the folder "{folder.name}" from {old_label} to {new_label}. '
        f"It is now at {path}",
    }


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    action = args.get("action")
    if action not in _ACTIONS:
        raise ToolError(f"`action` must be one of {list(_ACTIONS)} (got {action!r}).")
    if action == "create":
        return _create(args, ctx)
    return _rename(args, ctx) if action == "rename" else _move(args, ctx)


MANAGE_NOTE_FOLDER = Tool(
    name="manage_note_folder",
    description=(
        "Create a folder for notes, rename one, or move one. REQUIRES USER APPROVAL. Call "
        "`list_note_folders` FIRST: it gives the folder ids and shows what exists. action "
        "'create' makes a My Notes folder (space 'personal', the default) or a Team Notes "
        "folder (space 'team'), at the top or inside `parent_folder_id` (the space then "
        "follows the parent). A new top-level Team Notes folder is private to its creator; "
        "this tool can't share a folder or change who sees it. action 'rename' changes a "
        "folder's name. action 'move' puts `folder_id` inside `parent_folder_id` (null = "
        "top level; the key is required), in the same space, never inside itself; Team "
        "Notes needs Owner on the folder. It can't delete a folder."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": list(_ACTIONS),
                "description": "'create', 'rename' or 'move' a folder.",
            },
            "name": {
                "type": "STRING",
                "description": "create, rename: the folder's name (1-255 characters).",
            },
            "space": {
                "type": "STRING",
                "enum": list(_SPACES),
                "description": "create: 'personal' (My Notes, the default) or 'team' (Team "
                "Notes). Leave out when `parent_folder_id` is given.",
            },
            "parent_folder_id": {
                "type": "INTEGER",
                "description": "create: put the folder inside this one (from "
                "list_note_folders), or leave out for the top. move: the new parent; null = top.",
            },
            "folder_id": {
                "type": "INTEGER",
                "description": "rename or move: the folder (from list_note_folders).",
            },
        },
        "required": ["action"],
    },
    run=_run,
    requires_approval=True,
)
