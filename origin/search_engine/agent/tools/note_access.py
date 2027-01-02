"""Find a note the caller may act on, for the note tools past create and update
(MIP-883).

Three note tables share ids, so a note is named by its family and its id. A note that
is missing, in another team, or not readable by the caller all read the same way, as
they do on the page's 404, so a guessed id confirms nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster
from origin.search_engine.agent.acl import may_read_note
from origin.search_engine.agent.tools import shared_write
from origin.search_engine.agent.tools.base import ToolContext, ToolError, ToolForbidden
from origin.search_engine.agent.tools.note_targets import PERSONAL_FAMILY, normalize_note_type
from origin.search_engine.agent.tools.task_access import as_int
from origin.views.utils.note_role import (
    NOTE_TYPE_CHAT,
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    ROLE_EDITOR,
    ROLE_OWNER,
    get_effective_role,
    get_explicit_role,
)
from origin.views.utils.request_validators import as_uuid
from origin.views.utils.scope_guards import shared_task_notes_q

_MODELS = {"personal": PersonalNoteMaster, "task": TaskNoteMaster, "chat": ChatNoteMaster}
_CODES = {"personal": NOTE_TYPE_PERSONAL, "task": NOTE_TYPE_TASK, "chat": NOTE_TYPE_CHAT}


@dataclass(frozen=True)
class NoteRef:
    family: str  # "personal" (also Team Notes and shared), "task" or "chat"
    code: int  # the NOTE_TYPE_* the permission tables use
    note_id: int
    note: Any


def note_not_found(note_id: int, *, exists: bool = False) -> ToolError:
    """The ONE answer to every kind of "no" on a note: missing, in another team, or here and not
    readable by the caller (MIP-1512). Only the class differs: a note that exists and is refused
    is a `ToolForbidden`, which counts toward the MCP refusal alarm; the words the model reads
    never differ, so a guessed id confirms nothing."""
    message = f"Note {note_id} not found. Find its id with a search or `list_note_folders`."
    return ToolForbidden(message) if exists else ToolError(message)


def _shared_task_note(family: str, note_id: int, ctx: ToolContext) -> bool:
    """A task note of a project shared with the team, as the team's Notes list shows it."""
    if family != "task" or as_uuid(ctx.team_id) is None:
        return False
    shared = shared_task_notes_q(ctx.user_id, ctx.team_id)
    return shared is not None and TaskNoteMaster.objects.filter(shared, note_id=note_id).exists()


def other_team_note(
    family: str,
    note: Any,
    ctx: ToolContext,
    *,
    need: str = shared_write.NOTE_EDIT,
    exists: bool = True,
) -> ToolError:
    """What a write raises for a note of another team (MIP-4317). A person who can read it here
    (a task note of a shared project) hears why; anyone else hears what a missing note says.
    `exists`: that answer's class, as in `note_not_found`."""
    if _shared_task_note(family, note.note_id, ctx) and may_read_note(
        user_id=ctx.user_id,
        note_type_code=_CODES[family],
        note_id=note.note_id,
        owner_id=note.owner_id,
    ):
        project = ProjectMaster.objects.filter(project_id=note.project_id, is_deleted=False).first()
        if project is not None:
            if need == shared_write.NOTE_EDIT:
                app_lets = has_write_permission(
                    owner_id=note.owner_id,
                    note_id=note.note_id,
                    note_type_code=_CODES[family],
                    ctx=ctx,
                )
            elif need == shared_write.NOTE_SHARE:
                role = get_explicit_role(ctx.user_id, _CODES[family], note.note_id)
                app_lets = role == ROLE_OWNER
            else:
                app_lets = True
            words = shared_write.note_words(
                note.note_id, project, ctx, need=need, app_lets=app_lets
            )
            return ToolError(words)
    return note_not_found(note.note_id, exists=exists)


def load_readable_note(
    args: dict[str, Any], ctx: ToolContext, *, reading: bool = False, writing: str = ""
) -> NoteRef:
    """`reading`: for a tool that changes nothing, which also opens a shared project's task note.
    `writing`: for a tool that writes, what that write asks in the app (`shared_write.NOTE_*`):
    it then says why such a note cannot be changed."""
    note_type = normalize_note_type(args.get("note_type"))
    family = "personal" if note_type in PERSONAL_FAMILY else note_type
    note_id = as_int(args.get("note_id"), "note_id")
    note = _MODELS[family].objects.filter(note_id=note_id).first()
    if writing and note is not None and str(getattr(note, "team_id", "") or "") != ctx.team_id:
        raise other_team_note(family, note, ctx, need=writing, exists=False)
    if (
        note is None
        or (
            str(getattr(note, "team_id", "") or "") != ctx.team_id
            and not (reading and _shared_task_note(family, note_id, ctx))
        )
        or not may_read_note(
            user_id=ctx.user_id,
            note_type_code=_CODES[family],
            note_id=note_id,
            owner_id=getattr(note, "owner_id", None),
        )
    ):
        raise note_not_found(note_id)
    return NoteRef(family=family, code=_CODES[family], note_id=note_id, note=note)


def has_write_permission(*, owner_id, note_id: int, note_type_code: int, ctx: ToolContext) -> bool:
    """True if ctx.user_id may edit the note.

    Check 1: owner, who always has write permission (covers legacy personal notes
             created before role rows existed). Only for a PERSONAL note: a chat note's author
             (MIP-1492) or a task note's (MIP-1511) who left the chat, the project or the team
             is resolved by Check 2 like anyone.
    Check 2: effective role is Editor or stronger, the same resolution the REST layer's
             `require_write_role` uses: an explicit NotePermissionMaster row wins;
             otherwise task-note project members and chat members are implicit Editors,
             and a personal note's Team Notes folder grants what it grants.
    """
    if note_type_code == NOTE_TYPE_PERSONAL and str(owner_id or "") == ctx.user_id:
        return True
    role = get_effective_role(ctx.user_id, note_type_code, note_id)
    return role is not None and role <= ROLE_EDITOR
