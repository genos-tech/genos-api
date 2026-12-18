"""The `tags` argument of `create_note` and `update_note` (MIP-3276).

Published over MCP only (`McpTool.surface_args`), so the in-app model's declaration of these tools
is what it was; the tool reads it only when the call came through MCP (`ctx.surface == "mcp"`), as it
does `base_body_hash`. The work itself is `services/note_tags.py`, shared with the REST views.

`tags` is a list of tag NAMES, matched without regard to case: "decision" is the team's "Decision".
A name the team has not got is REFUSED before anything is written (the error lists the team's tags),
as task tags are: the vocabulary grows in the app, not one agent spelling at a time. On
`create_note` the list is the note's tags; on `update_note` it REPLACES them, so a caller that means
to add one reads the note's `tags` with `get_note` first.
"""

from __future__ import annotations

from typing import Any

from origin.models.note.common_note_models import NoteTagLink
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.services import note_tags

TAGS_ARG_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        'Tags for the note, by name, e.g. ["Decision"]. The team starts with Decision, '
        "Findings and Plan, and people add more in the app; a name the team does not have is "
        "refused (the error lists the tags there are). Matched without regard to case; at most 10 per note, 40 characters each. On `create_note` these are "
        "the note's tags. On `update_note` they REPLACE the note's tags, so read them with "
        "`get_note` first to keep the ones you do not mean to remove; `[]` removes every tag; "
        "omit to leave the tags unchanged."
    ),
}

# `save_html_note` (MIP-3290): same names, same refusal; on a replace the list REPLACES the tags.
HTML_TAGS_ARG_SCHEMA: dict[str, Any] = {
    **TAGS_ARG_SCHEMA,
    "description": (
        'Tags for the note, by name, e.g. ["Findings"]. The team starts with Decision, '
        "Findings and Plan, and people add more in the app; a name the team does not have is "
        "refused before anything is saved (the error lists the tags there are). Matched without "
        "regard to case; at most 10 per note, 40 characters each. When you create a note these "
        "are its tags. With `note_id` they REPLACE the note's tags, so read them with `get_note` "
        "first to keep the ones you do not mean to remove; `[]` removes every tag; omit to "
        "leave the tags unchanged."
    ),
}


def parse_tag_names(args: dict[str, Any], ctx: ToolContext) -> list[str] | None:
    """The tag names the call asks for, cleaned; None when it asks for nothing (not MCP, or the
    argument was left out). Raises `ToolError` for a value that is not a list of names, before the
    caller has written anything."""
    if ctx.surface != "mcp" or args.get("tags") is None:
        return None
    raw = args["tags"]
    if not isinstance(raw, list) or not all(isinstance(name, str) for name in raw):
        raise ToolError('`tags` must be a list of tag names, e.g. ["Decision"].')
    try:
        cleaned = [note_tags.clean_name(name) for name in raw]
    except note_tags.NoteTagError as e:
        raise ToolError(f"{e} Nothing was changed.")
    # Repeats, in any case, are one tag: the first spelling.
    seen: dict[str, str] = {}
    for name in cleaned:
        seen.setdefault(name.casefold(), name)
    names = list(seen.values())
    if len(names) > note_tags.MAX_TAGS_PER_NOTE:
        raise ToolError(
            f"A note can carry at most {note_tags.MAX_TAGS_PER_NOTE} tags. Nothing was changed."
        )
    # Before the caller writes anything, so a name that is not a tag makes no note and changes none.
    try:
        note_tags.match_names(ctx.team_id, names)
    except note_tags.NoteTagError as e:
        raise ToolError(f"{e} Nothing was changed.")
    return names


def apply_tag_names(
    names: list[str], *, ctx: ToolContext, note_type_code: int, note_id: int
) -> tuple[list[str], bool]:
    """Make `names` the note's tags: `(the note's tag names now, whether that changed them)`.

    The caller has already checked that the user may edit the note. Every tag is the TEAM's own
    (`ctx.team_id`): the vocabulary a tool call writes to is the one of the team its key belongs to."""
    before = set(
        NoteTagLink.objects.filter(note_type=note_type_code, note_id=note_id).values_list(
            "tag_id", flat=True
        )
    )
    try:
        tags = note_tags.match_names(ctx.team_id, names)
        saved = note_tags.set_note_tags(ctx.team_id, note_type_code, note_id, tags)
    except note_tags.NoteTagError as e:
        raise ToolError(f"{e} The note's tags were not changed.")
    return [t.name for t in saved], {t.tag_id for t in saved} != before
