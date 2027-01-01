"""`get_note` on MCP says who made a note and who saved it last, and through which AI app or key
(MIP-4244).

Read from the note's version rows (`NoteVersionMaster`), which already record both. Nothing is
guessed: `created` is given only while version 1 is a write of someone's (a note older than
versioning has no such row), and `via` only when the write came through an API key or a connected
app. Who may read the key's or app's name is `via_for_viewer`'s rule, as on a task's history.
"""

from __future__ import annotations

from typing import Any

from origin.models.note.version_note_models import NoteVersionMaster
from origin.search_engine.agent.tools.base import ToolContext
from origin.views.public.mcp.via_privacy import via_for_viewer

DESCRIPTION = (
    " `written_by` says who made the note (`created`) and who saved it last (`last_saved`), "
    "with `via` when an AI app or API key wrote it (no `via`: not through one, or saved before "
    "that was recorded)."
)


def _entry(version: NoteVersionMaster, at, viewer_id: Any) -> dict[str, Any]:
    entry = {"by": version.editor.username, "at": at.isoformat()}
    if version.via:
        entry["via"] = via_for_viewer(version.via, version.editor_id, viewer_id)
    return entry


def with_written_by(
    payload: dict[str, Any], note_code: int | None, args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    """Call only after the note was read for this caller. Two indexed queries."""
    try:
        note_id = int(args.get("note_id"))
    except (TypeError, ValueError):
        return payload
    if note_code is None:
        return payload
    # A row with no editor is a copy kept before an edit or restore: nobody's write.
    versions = NoteVersionMaster.objects.filter(
        note_type=note_code, note_id=note_id, editor__isnull=False
    ).select_related("editor")
    last = versions.order_by("-version_no").first()
    if last is None:
        return payload
    written = {"last_saved": _entry(last, last.ts_updated_at, ctx.user_id)}
    first = last if last.version_no == 1 else versions.filter(version_no=1).first()
    if first is not None:
        written["created"] = _entry(first, first.ts_created_at, ctx.user_id)
    return {**payload, "written_by": written}
