"""`update_note(body_append / body_prepend)` over MCP: add text without rewriting the note (MIP-4248).

Adding a few lines used to mean reading the whole body and sending all of it back as `content_text`,
which overwrites whatever changed in between.

* **Append** is made on the note's LIVE document when there is one: the new blocks are inserted after
  the last block by genos-collab (the same call `edit_note_block` makes), so every other block, and
  anything a person is typing into the note, is left alone. A note nobody has opened has no live
  document; its stored body is then the truth and the blocks are added there.
* **Prepend** has no such collab call (it can only insert AFTER a block), so it goes the way
  `update_task(body_prepend=...)` does: the stored blocks with the new ones ahead of them, unchanged
  blocks keeping their ids.

MCP only: the in-app agent declares neither argument, and they are ignored on its surface.
"""

from __future__ import annotations

from typing import Any

from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.body_limits import check_body_size
from origin.search_engine.agent.tools.template_prompts import _is_blank
from origin.services import collab_push

APPEND = "body_append"
PREPEND = "body_prepend"


def requested(args: dict[str, Any], ctx: ToolContext) -> tuple[str, str] | None:
    """`(argument name, markdown)` of the call's partial edit, None when it has none. Checked here,
    before anything is read or written."""
    if ctx.surface != "mcp":
        return None
    sent = [key for key in ("content_text", APPEND, PREPEND) if args.get(key) is not None]
    if not sent or sent == ["content_text"]:
        return None
    if len(sent) > 1:
        raise ToolError(
            f"Send only one of content_text, {APPEND}, {PREPEND} (got {', '.join(sent)}). "
            "Nothing was changed."
        )
    mode, text = sent[0], args[sent[0]]
    if not isinstance(text, str) or not text.strip():
        raise ToolError(f"`{mode}` must be non-empty markdown. Nothing was changed.")
    check_body_size(text, mode)
    return mode, text


def spliced(body: Any, blocks: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    """The stored `body` with `blocks` at its start or end. At the end they go ahead of the editor's
    trailing blank paragraph."""
    if body and not isinstance(body, list):
        raise ToolError("Text cannot be added to this note's stored body. Nothing was changed.")
    current = list(body or [])
    if mode == PREPEND:
        return [*blocks, *current]
    if current and _is_blank(current[-1]):
        return [*current[:-1], *blocks, current[-1]]
    return [*current, *blocks]


def _is_blank_live(block: dict[str, Any]) -> bool:
    """`_is_blank` for a block as collab lists it (id, type, text)."""
    return block.get("type") == "paragraph" and not (block.get("text") or block.get("hasChildren"))


def live_anchor(note_type: str, note_id: int) -> tuple[str, str] | None:
    """`(block_id, op)` that puts blocks at the end of the note's LIVE document, or None when there
    is no document to edit (nobody has opened the note, or collab cannot be read): the caller then
    adds to the stored body."""
    live = collab_push.read_note_blocks(note_type, note_id)
    if not live or not live["exists"]:
        return None
    top = [b for b in live["blocks"] if isinstance(b, dict) and not b.get("depth") and b.get("id")]
    if not top:
        return None
    if _is_blank_live(top[-1]):
        # An empty note is one blank line: take its place. Otherwise stay above the blank line the
        # editor keeps at the end.
        return (top[0]["id"], "replace") if len(top) == 1 else (top[-2]["id"], "insert_after")
    return top[-1]["id"], "insert_after"


def insert_live(
    note_type: str, note_id: int, anchor: tuple[str, str], blocks: list[dict[str, Any]]
) -> list[dict[str, Any]] | None:
    """Insert `blocks` into the live document and return the whole body after it, or None when the
    document is gone (add to the stored body instead). Any other refusal raises with nothing saved.
    Never retried: an insert is not idempotent."""
    block_id, op = anchor
    try:
        done = collab_push.edit_note_block(
            note_type, note_id, block_id=block_id, op=op, blocks=blocks
        )
    except collab_push.BlockEditError as err:
        if err.kind == "no_document":
            return None
        if err.kind == "unknown":
            raise ToolError(
                "The text was sent but no answer came back, so it may or may not have been added. "
                "Read the note with `get_note` before adding it again, or it may appear twice."
            )
        if err.kind == "refused":
            raise ToolError(f"The editor service rejected the text: {err}. Nothing was changed.")
        raise ToolError(
            "The text could not be added right now (the note's editor service could not be "
            "reached, or the note changed at that moment). Nothing was changed; try again."
        )
    return done["blocks"]
