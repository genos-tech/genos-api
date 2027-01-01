"""The `decision` and `replaces` arguments of `create_note` and `update_note` (MIP-4234).

Published over MCP only (`McpTool.surface_args`), like `tags` (`note_tag_args.py`): the in-app
model's declarations are what they were, and the tools read them only when `ctx.surface == "mcp"`.
They fill the team's Decisions list (`services/note_decisions.py`). Everything is checked before
the note is written; either argument also puts the team's Decision tag on the note, which is what
lists it.
"""

from __future__ import annotations

from typing import Any

from origin.models.note.common_note_models import NoteTag
from origin.models.note.decision_models import NoteDecision
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.search_engine.agent.acl import may_read_note
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.note_targets import PERSONAL_FAMILY, normalize_note_type
from origin.services import inbox_via, note_decisions, note_tags
from origin.views.public.mcp.resolve import resolve_note_ref
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK
from origin.views.utils.request_validators import as_uuid
from origin.views.utils.scope_guards import is_live_team_member

DECISION_ARG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "On a decision note: who chose and why, shown in the team's Decisions list. Record only "
        "what you know; leave a field out rather than guess. Adds the Decision tag."
    ),
    "properties": {
        "decided_by": {
            "type": "string",
            "description": (
                "'user' (the person you work for chose it), 'ai' (you chose it and they did "
                "not), or a teammate's user id."
            ),
        },
        "why": {"type": "string", "description": "The reason in one line, up to 300 characters."},
    },
}

REPLACES_ARG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "The older decision note this one replaces: the Decisions list links them. Adds the "
        "Decision tag. `{}` removes the link."
    ),
    "properties": {
        "note_id": {"type": "string", "description": "Its Genos URL, or its numeric id."},
        "note_type": {"type": "string", "enum": ["personal", "task"]},
        "in_part": {"type": "boolean", "description": "true when only part of it changed."},
    },
}

_CODE = {"personal": NOTE_TYPE_PERSONAL, "task": NOTE_TYPE_TASK}
_MODEL = {NOTE_TYPE_PERSONAL: PersonalNoteMaster, NOTE_TYPE_TASK: TaskNoteMaster}


def _object(args: dict[str, Any], name: str, keys: set[str]) -> dict[str, Any] | None:
    raw = args.get(name)
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - keys:
        raise ToolError(
            f"`{name}` must be an object with only {', '.join(sorted(keys))}. Nothing was changed."
        )
    return raw


def _decided_by(value: Any, ctx: ToolContext) -> dict[str, Any]:
    if not isinstance(value, str):
        raise ToolError("`decision.decided_by` must be text. Nothing was changed.")
    value = value.strip()
    fields: dict[str, Any] = {"decided_by_kind": "", "decided_by_id": None, "ai_app": ""}
    if not value:
        return fields
    if value.lower() == "ai":
        app = (inbox_via.connected_app_via() or {}).get("app", "")
        return {**fields, "decided_by_kind": NoteDecision.AI, "ai_app": app}
    user_id = ctx.user_id if value.lower() == "user" else as_uuid(value)
    if user_id is None or not is_live_team_member(ctx.team_id, user_id):
        raise ToolError(
            "`decision.decided_by` must be 'user', 'ai' or the user id of someone on this team "
            "(get_team_members). Nothing was changed."
        )
    return {**fields, "decided_by_kind": NoteDecision.PERSON, "decided_by_id": user_id}


def _replaced(raw: dict[str, Any], ctx: ToolContext, own: tuple[int, int] | None) -> dict[str, Any]:
    cleared = {"replaces_type": None, "replaces_id": None, "replaces_in_part": False}
    if raw.get("note_id") in (None, ""):
        if raw:
            raise ToolError(
                "`replaces` needs `note_id`, or `{}` to remove the link. Nothing was changed."
            )
        return cleared
    note_id, linked_type = resolve_note_ref(raw["note_id"], ctx.team_id)
    note_type = linked_type or str(raw.get("note_type") or "").strip().lower()
    if note_type in PERSONAL_FAMILY:
        note_type = "personal"
    code = _CODE.get(note_type)
    if code is None:
        raise ToolError(
            "`replaces` takes a personal or task note: pass its Genos URL, or `note_id` with "
            "`note_type`. Nothing was changed."
        )
    note = (
        _MODEL[code].objects.filter(note_id=note_id, team=ctx.team_id).only("owner_id").first()
        if 0 < note_id < 2**63
        else None
    )
    # One answer for a missing note and for one the person may not read.
    if note is None or not may_read_note(
        user_id=ctx.user_id, note_type_code=code, note_id=note_id, owner_id=note.owner_id
    ):
        raise ToolError(f"`replaces`: note {note_id} was not found. Nothing was changed.")
    if own == (code, note_id):
        raise ToolError("A decision cannot replace itself. Nothing was changed.")
    # Two that replace each other would both read as replaced, and neither as the one that holds.
    if (
        own
        and NoteDecision.objects.filter(
            note_type=code, note_id=note_id, replaces_type=own[0], replaces_id=own[1]
        ).exists()
    ):
        raise ToolError(
            f"`replaces`: note {note_id} already replaces this one. Nothing was changed."
        )
    return {
        "replaces_type": code,
        "replaces_id": note_id,
        "replaces_in_part": raw.get("in_part") in (True, "true"),
    }


def parse_decision(
    args: dict[str, Any], ctx: ToolContext, *, note_type: str, note_id: int | None = None
) -> dict[str, Any] | None:
    """The `NoteDecision` fields the call asks to write, checked; None when it asks for nothing
    (not MCP, or both arguments left out). Raises `ToolError` before anything is written."""
    if ctx.surface != "mcp":
        return None
    decision = _object(args, "decision", {"decided_by", "why"})
    replaces = _object(args, "replaces", {"note_id", "note_type", "in_part"})
    if decision is None and replaces is None:
        return None
    note_type = normalize_note_type(note_type)
    code = _CODE.get("personal" if note_type in PERSONAL_FAMILY else note_type)
    if code is None:
        raise ToolError(
            "The Decisions list holds personal, team and task notes, not chat notes: leave out "
            "`decision` and `replaces`. Nothing was changed."
        )
    fields: dict[str, Any] = {}
    if decision is not None:
        if "decided_by" in decision:
            fields |= _decided_by(decision["decided_by"], ctx)
        if "why" in decision:
            why = decision["why"]
            if (
                not isinstance(why, str)
                or len(why := " ".join(why.split())) > note_decisions.MAX_WHY
            ):
                raise ToolError(
                    f"`decision.why` must be one line of at most {note_decisions.MAX_WHY} "
                    "characters. Nothing was changed."
                )
            fields["why"] = why
    if replaces is not None:
        fields |= _replaced(replaces, ctx, (code, note_id) if note_id else None)
    return fields


def _decision_tag(team_id) -> NoteTag:
    note_tags.ensure_default_tags(team_id)
    return NoteTag.objects.get(team=team_id, default_key="decision")


def with_decision_tag(
    fields: dict[str, Any] | None,
    names: list[str] | None,
    ctx: ToolContext,
    *,
    note_type: str,
    note_id: int | None = None,
) -> list[str] | None:
    """`names` (the call's `tags`) with the Decision tag a decision note needs to be listed. With
    no `tags`, the note keeps its own and gains that one. Unchanged when the call says nothing
    about a decision. Raises `ToolError`, before anything is written, if the note is full."""
    # Clearing alone (`replaces: {}`) does not make a note a decision.
    if not fields or not any(fields.values()):
        return names
    tag = _decision_tag(ctx.team_id)
    if names is None:
        code = _CODE.get("personal" if note_type in PERSONAL_FAMILY else note_type)
        names = [t.name for t in note_tags.tags_of_note(code, note_id)] if note_id else []
    if tag.name.casefold() not in {n.casefold() for n in names}:
        names = [*names, tag.name]
    if len(names) > note_tags.MAX_TAGS_PER_NOTE:
        raise ToolError(
            f"A note can carry at most {note_tags.MAX_TAGS_PER_NOTE} tags, and a decision needs "
            f"the '{tag.name}' tag. Nothing was changed."
        )
    return names


def apply_decision(
    fields: dict[str, Any], *, ctx: ToolContext, note_type: str, note_id: int
) -> dict[str, Any]:
    """Write the fields and say what the note's row holds now, for the tool's result."""
    code = _CODE["personal" if note_type in PERSONAL_FAMILY else note_type]
    row = note_decisions.record(ctx.team_id, code, note_id, fields)
    shown: dict[str, Any] = {}
    if row.decided_by_kind == NoteDecision.AI:
        shown["decided_by"] = "ai"
    elif row.decided_by_kind == NoteDecision.PERSON:
        shown["decided_by"] = str(row.decided_by_id)
    if row.replaces_id:
        shown["replaces"] = {
            "note_id": row.replaces_id,
            "note_type": note_decisions.FAMILIES[row.replaces_type],
            "in_part": row.replaces_in_part,
        }
    return shown
