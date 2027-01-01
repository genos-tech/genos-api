"""`get_note` and `get_task` read a long body in parts (MIP-1367, phase 2, behind `MCP_RESULT_LIMITS`).

A note can be 273,000 characters and a task body 262,000: far more than the model's context should
take in one answer. With the switch on, both reads take two more arguments:

* `offset`: where to start, in characters of the body as shown (`body_markdown` for a note,
  `content_markdown` for a task). Default 0.
* `max_chars`: how much to return at most. Default 20,000 (`MCP_BODY_PAGE_CHARS`), lowest 1,000;
  the answer still has to fit `MCP_RESULT_MAX_CHARS` with everything else in it, so the part can
  be shorter than asked.

The part ends at a paragraph break when there is one in its last 30 percent, else at a line break,
else at the character (`cut_point`). An answer that is not the whole body says so, in the
`truncated` notice and in two fields that are there only then: `body_total_chars` and, when more
is left, `next_offset`.

**A partial read can never be written back.** `get_task` returns a `body_hash` that `update_task`
takes as `base_body_hash` ("refuse my edit if the body changed since I read it"). It is returned
only for a COMPLETE read, offset 0 and the whole body: a hash handed out for a part would let a
caller say "I read the whole body" after reading a tenth of it. (`result_limits._with_notice` does
the removal, so a body cut by the generic guard loses it too.) `update_note` has no such hash; the
notice says "partial: do not write this back" and that is all that protects a note (see the PR).

**An HTML note's page** (MIP-3144). `get_note(include_html=true)` also carries the page as `html`,
up to 512 KB. An answer that fits is left as it is. One that does not holds the page only, in parts
by `html_offset` (`html_next_offset`, `html_total_chars`), and not the text made from that page. A
later part of the TEXT (`offset`) of such a note leaves the page out, and says there is more.

**One comment** (MIP-3066). A comment is cut at `MCP_ITEM_MAX_CHARS` in the ordinary answer, so
`get_task` also takes `comment_id`: the answer is then that comment alone, whole or in parts by the
same `offset` and `max_chars`. `comment_read.py` loads it; `page_comment` cuts it. Such a read says
nothing about the description, so it leaves the partial-read marker below as it was.

A get_task body is read together with its newest comments. When the comments leave less than
`MIN_BODY_SHARE` characters for the body, the OLDEST comments are left out first (the newest are
what a reader acts on) and the notice says how many. Their ids join `older_comment_ids`, with the
ids of the comments older than the ones the tool lists (`comment_read.py`), so each can still be
read by `comment_id` (MIP-3067).
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Callable

from django.conf import settings
from django.core.cache import cache

from origin.search_engine.agent.tools.base import ToolError
from origin.search_engine.agent.tools.note_targets import PERSONAL_FAMILY
from origin.views.public.mcp.result_limits import (
    BODY_FIELDS,
    CUT_COMMENT_HINT,
    MCP_RESULT_MAX_CHARS,
    OLDER_COMMENTS_HINT,
    Cuts,
    _env_int,
)

log = logging.getLogger(__name__)

MIN_PAGE_CHARS = 1_000
DEFAULT_PAGE_CHARS = _env_int("MCP_BODY_PAGE_CHARS", 20_000, MIN_PAGE_CHARS)
#: What a get_task body is guaranteed before comments are left out to make room.
MIN_BODY_SHARE = 8_000
#: Room kept for the `truncated` notice and the fields a partial read adds.
NOTICE_ROOM = 1_800
#: The part ends at a paragraph break found in this last share of its window.
BREAK_WINDOW = 0.3

#: The tool a body is edited with, for the sentence that says not to write a part back.
_WRITE_TOOL = {"get_task": "update_task", "get_note": "update_note"}
_WHAT = {"get_task": "task description", "get_note": "note"}

PAGE_ARGS = ("offset", "max_chars")
#: `get_task` only: read one comment instead of the task.
COMMENT_ARG = "comment_id"
#: `get_note` only, while `HTML_NOTES` is on: where to start reading an HTML note's page.
HTML_ARG = "html_offset"
#: How many ids of left-out comments one answer lists (the newest of them).
MAX_OLDER_IDS = 200


def add_older_comments(payload: dict[str, Any], ids: list[int]) -> None:
    """Add left-out comments, oldest first and all newer than the ones already listed, to
    `older_comment_ids`. `older_comment_count` counts them all, past `MAX_OLDER_IDS` too."""
    if not ids:
        return
    listed = payload.get("older_comment_ids", [])
    payload["older_comment_count"] = payload.get("older_comment_count", 0) + len(ids)
    payload["older_comment_ids"] = [*listed, *ids][-MAX_OLDER_IDS:]


def _pages_html(tool: str) -> bool:
    return tool == "get_note" and bool(getattr(settings, "HTML_NOTES", False))


def arg_names(tool: str) -> tuple[str, ...]:
    if tool == "get_task":
        return (*PAGE_ARGS, COMMENT_ARG)
    return (*PAGE_ARGS, HTML_ARG) if _pages_html(tool) else PAGE_ARGS


def schema_properties(tool: str) -> dict[str, dict[str, Any]]:
    """The two parameters, as published while the switch is on."""
    what = _WHAT[tool]
    field = BODY_FIELDS[tool][0]
    or_comment = " With `comment_id`, they count in that comment." if tool == "get_task" else ""
    props = {
        "offset": {
            "type": "integer",
            "minimum": 0,
            "description": (
                f"Where to start reading the {what}, in characters of `{field}`. Default 0. A long "
                "body comes back in parts: pass the `next_offset` of the previous part."
                f"{or_comment}"
            ),
        },
        "max_chars": {
            "type": "integer",
            "minimum": MIN_PAGE_CHARS,
            "description": (
                f"The most characters of `{field}` to return. Default {DEFAULT_PAGE_CHARS:,}. The "
                "answer is cut at a paragraph break, so a part can be shorter."
            ),
        },
    }
    if _pages_html(tool):
        props[HTML_ARG] = {
            "type": "integer",
            "minimum": 0,
            "description": (
                "For an HTML note whose page is too long for one answer: where to start reading "
                "`html`. Implies `include_html`. Pass the `html_next_offset` of the previous part "
                "and join the parts in order; `max_chars` caps each one."
            ),
        }
    if tool == "get_task":
        props[COMMENT_ARG] = {
            "type": "integer",
            "minimum": 1,
            "description": (
                "Read one comment of this task in full instead of the task: the `comment_id` of "
                "a comment marked `comment_truncated`, or one of `older_comment_ids` (the "
                "comments an answer leaves out). The answer holds that comment only; a long one "
                "comes back in parts, by `offset` and `max_chars`."
            ),
        }
    return props


def _int_arg(args: dict[str, Any], name: str, default: int, low: int) -> int:
    value = args.get(name)
    if value is None or value == "":
        return default
    bad = ToolError(f"`{name}` must be a whole number (got {repr(value)[:40]}).")
    if isinstance(value, bool):
        raise bad
    if isinstance(value, float):
        # JSON allows 5.7, Infinity and NaN; the schema says integer.
        if not value.is_integer():
            raise bad
        value = int(value)
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise bad from None
    if number < low:
        raise ToolError(f"`{name}` must be at least {low} (got {number}).")
    return number


def validate(args: dict[str, Any]) -> tuple[int, int]:
    """`(offset, max_chars)` from the call, or a `ToolError` in words a model can act on."""
    offset = _int_arg(args, "offset", 0, 0)
    max_chars = _int_arg(args, "max_chars", DEFAULT_PAGE_CHARS, MIN_PAGE_CHARS)
    _int_arg(args, COMMENT_ARG, 1, 1)
    _int_arg(args, HTML_ARG, 0, 0)
    return offset, max_chars


def cut_point(body: str, start: int, window: int) -> int:
    """Where the part that starts at `start` and may be `window` characters long ends: after a
    paragraph break in its last `BREAK_WINDOW`, else after a line break there, else at the limit."""
    limit = min(start + window, len(body))
    if limit >= len(body):
        return len(body)
    floor = start + int(window * (1 - BREAK_WINDOW))
    for needle in ("\n\n", "\n"):
        at = body.rfind(needle, floor, limit)
        if at != -1:
            return at + len(needle)
    return limit


def _fits_room(payload: dict[str, Any], field: str, render: Callable[[dict], str]) -> int:
    """Characters the answer takes without its body text."""
    held = payload[field]
    payload[field] = ""
    try:
        return len(render(payload))
    finally:
        payload[field] = held


def page_body(
    tool: str,
    payload: dict[str, Any],
    args: dict[str, Any],
    render: Callable[[dict], str],
    cuts: Cuts,
    cap: int | None = None,
) -> None:
    """Cut `payload`'s body to the part asked for, in place, and say so in `cuts` and in the
    fields a partial read carries. A complete read changes nothing."""
    cap = cap or MCP_RESULT_MAX_CHARS
    offset, max_chars = validate(args)
    page_left_out = False
    if tool == "get_note" and isinstance(payload.get("html"), str):
        html_offset = _int_arg(args, HTML_ARG, 0, 0)
        if html_offset or _page_needs_the_room(payload, max_chars, render, cap):
            if offset and args.get(HTML_ARG) in (None, ""):
                del payload["html"]
                page_left_out = True
            else:
                _page_html(payload, html_offset, max_chars, render, cuts, cap)
                return
    field = next((f for f in BODY_FIELDS[tool] if isinstance(payload.get(f), str)), None)
    if field is None:
        return
    body = payload[field]
    total = len(body)
    if offset and offset >= total:
        raise ToolError(
            f"`offset` is past the end: the {_WHAT[tool]} has {total} characters. "
            "Pass the `next_offset` of the previous part."
        )

    comments = payload.get("comments") if tool == "get_task" else None
    comments_left_out = 0
    room = cap - _fits_room(payload, field, render) - NOTICE_ROOM
    wanted = min(max_chars, max(total - offset, 0))
    while isinstance(comments, list) and comments and room < min(wanted, MIN_BODY_SHARE):
        add_older_comments(payload, [comments.pop(0)["comment_id"]])
        comments_left_out += 1
        room = cap - _fits_room(payload, field, render) - NOTICE_ROOM
    window = max(min(max_chars, room), 200)

    end = _part_end(payload, payload, field, offset, window, "body_total_chars", render, cap)
    if comments_left_out:
        cuts.drop("comments", comments_left_out)
    if offset == 0 and end >= total:
        if comments_left_out:
            cuts.has_more = False
            cuts.next_call = (
                f"{comments_left_out} older comment(s) are left out to make room for the "
                f"description. {OLDER_COMMENTS_HINT}"
            )
        return

    payload[field] = body[offset:end]
    payload["body_total_chars"] = total
    more = end < total
    if more:
        payload["next_offset"] = end
    cuts.field(field)
    cuts.has_more = more
    write = _WRITE_TOOL[tool]
    shown = f"characters {offset}-{end} of {total} of the {_WHAT[tool]}"
    if more:
        sentence = (
            f"Partial read: {shown}. Pass offset={end} for the next part. This is not the whole "
            f"body, so do not write it back with {write}."
        )
    else:
        sentence = (
            f"Partial read: {shown}, the last part. This is not the whole body, so do not write "
            f"it back with {write}."
        )
    if comments_left_out:
        sentence += f" {comments_left_out} older comment(s) are left out. {OLDER_COMMENTS_HINT}"
    if isinstance(comments, list) and any(c.get("comment_truncated") for c in comments):
        sentence += f" {CUT_COMMENT_HINT}"
    if page_left_out:
        cuts.field("html (left out)")
        cuts.has_more = True
        sentence += (
            " The page (`html`) is left out of a part of the text: to read it, call again with "
            "html_offset=0 and no offset."
        )
    cuts.next_call = sentence


def _page_needs_the_room(
    payload: dict[str, Any], max_chars: int, render: Callable[[dict], str], cap: int
) -> bool:
    """Would the answer not fit with the text AND the page? Over the cap, or so close under it that
    trimming the text for the page (and saying so) would push it over, and the size guard would
    then cut the page with no way to read the rest."""
    size = len(render(payload))
    if size > cap:
        return True
    field = next((f for f in BODY_FIELDS["get_note"] if isinstance(payload.get(f), str)), None)
    if field is None or size <= cap - NOTICE_ROOM:
        return False
    room = cap - _fits_room(payload, field, render) - NOTICE_ROOM
    return len(payload[field]) > max(min(max_chars, room), 200)


def _page_html(
    payload: dict[str, Any],
    start: int,
    max_chars: int,
    render: Callable[[dict], str],
    cuts: Cuts,
    cap: int,
) -> None:
    """The part of an HTML note's page that starts at `start`, in place of the whole answer's body
    text, which is only made from the page and would take the room the page needs."""
    html = payload["html"]
    total = len(html)
    if start and start >= total:
        raise ToolError(
            f"`{HTML_ARG}` is past the end: the page has {total} characters. "
            "Pass the `html_next_offset` of the previous part."
        )
    dropped = [f for f in BODY_FIELDS["get_note"] if payload.pop(f, None) is not None]
    room = cap - _fits_room(payload, "html", render) - NOTICE_ROOM
    # Long comment threads or a block list would leave the page a sliver per call: they go first.
    crowded = []
    for extra in ("comment_threads", "blocks"):
        if room < min(max_chars, total - start, MIN_BODY_SHARE) and payload.get(extra):
            del payload[extra]
            crowded.append(extra)
            room = cap - _fits_room(payload, "html", render) - NOTICE_ROOM
    window = max(min(max_chars, room), 200)
    end = _part_end(
        payload,
        payload,
        "html",
        start,
        window,
        "html_total_chars",
        render,
        cap,
        next_key="html_next_offset",
    )
    for field in (*dropped, *crowded):
        cuts.field(f"{field} (left out)")
    text_note = " `body_markdown`, the text made from the page, is left out to make room."
    if crowded:
        names = " and ".join(f"`{name}`" for name in crowded)
        text_note += f" So is {names}: call without include_html to read it."
    if start == 0 and end >= total:
        if dropped or crowded:
            # `has_more` is left to the notice: True if the size guard drops list items too.
            cuts.next_call = (
                f"The page is complete.{text_note} Call without include_html to read the text."
            )
        return

    payload["html"] = html[start:end]
    payload["html_total_chars"] = total
    more = end < total
    cuts.field("html")
    cuts.has_more = more
    shown = f"characters {start}-{end} of {total} of the page (`html`)"
    if more:
        payload["html_next_offset"] = end
        lead = f"Partial read: {shown}. Pass html_offset={end} for the next part."
    else:
        lead = f"Partial read: {shown}, the last part."
    cuts.next_call = (
        f"{lead} Join the parts in order, and start again if `html_rev` changes between them. "
        f"Do not save one part with save_html_note: it replaces the whole page.{text_note}"
    )


def _part_end(
    payload: dict[str, Any],
    holder: dict[str, Any],
    field: str,
    offset: int,
    window: int,
    total_key: str,
    render: Callable[[dict], str],
    cap: int,
    next_key: str = "next_offset",
) -> int:
    """Where the part of `holder[field]` that starts at `offset` ends, so that `payload` (which is
    or holds `holder`) still fits with it. `holder` is left as it was.

    The part is sized in characters but the answer is measured as JSON text, where a newline, a
    quote or a backslash costs two: dense markdown renders far larger than it counts. Shrink the
    part until the answer, with the fields a partial read adds, fits, BEFORE `next_offset` is set:
    a part the generic guard cut afterwards would leave a gap between two parts."""
    body = holder[field]
    total = len(body)
    target = cap - NOTICE_ROOM
    for _ in range(12):
        end = cut_point(body, offset, window)
        holder[field] = body[offset:end]
        probe = payload
        if offset or end < total:
            probe = {**payload, total_key: total, next_key: end}
        size = len(render(probe))
        if size <= target or window <= 200:
            break
        window = max(200, min(window - 1, int(window * target / size * 0.97)))
    holder[field] = body
    return end


def page_comment(
    payload: dict[str, Any],
    args: dict[str, Any],
    render: Callable[[dict], str],
    cuts: Cuts,
    cap: int | None = None,
) -> None:
    """`page_body` for the one comment a `comment_id` read answers with (`payload["comment"]`)."""
    cap = cap or MCP_RESULT_MAX_CHARS
    comment = payload["comment"]
    offset, max_chars = validate(args)
    body = comment["markdown"]
    total = len(body)
    if offset and offset >= total:
        raise ToolError(
            f"`offset` is past the end: the comment has {total} characters. "
            "Pass the `next_offset` of the previous part."
        )
    comment["markdown"] = ""
    room = cap - len(render(payload)) - NOTICE_ROOM
    comment["markdown"] = body
    window = max(min(max_chars, room), 200)
    end = _part_end(
        payload, comment, "markdown", offset, window, "comment_total_chars", render, cap
    )
    if offset == 0 and end >= total:
        return
    comment["markdown"] = body[offset:end]
    payload["comment_total_chars"] = total
    more = end < total
    cuts.field("comment.markdown")
    cuts.has_more = more
    shown = f"characters {offset}-{end} of {total} of the comment"
    if more:
        payload["next_offset"] = end
        cuts.next_call = (
            f"Partial read: {shown}. Call again with the same comment_id and offset={end} for "
            "the next part."
        )
    else:
        cuts.next_call = f"Partial read: {shown}, the last part."


# --------------------------------------------------------------------------
# a partial read is not written back
# --------------------------------------------------------------------------

#: How long "this caller has read only part of that body" is remembered, in seconds.
PARTIAL_READ_TTL = 3_600
#: The write tools, and the argument of each that REPLACES the whole body.
_REPLACES_BODY = {"update_note": "content_text", "update_task": "content_text"}
_READ_OF = {"update_note": "get_note", "update_task": "get_task"}
_WRITE_ALTERNATIVE = {
    "update_task": (
        "or change one part of it with `body_append`, `body_prepend` or `body_replace`, which do "
        "not need the rest"
    ),
    "update_note": (
        "or add text with `body_append` or `body_prepend`, or change one block of it with "
        "`edit_note_block` (find the block with `get_note` and `blocks_matching`, a phrase it "
        "contains); neither needs the rest"
    ),
}


def _ident(tool: str, args: dict[str, Any]) -> str | None:
    if tool in ("get_task", "update_task"):
        return f"task:{args.get('task_id')}"
    if tool in ("get_note", "update_note"):
        # `update_note` takes `team` and `shared` for a note of the personal family (the same table
        # and ids as `personal`), and `get_note` only `personal`: one family, or a part read as
        # `personal` could be written back as `team`.
        note_type = str(args.get("note_type") or "").lower().strip()
        if note_type in PERSONAL_FAMILY:
            note_type = "personal"
        return f"note:{note_type}:{args.get('note_id')}"
    return None


def _marker(user_id: str, ident: str) -> str:
    return "mcp:partial-body:" + hashlib.sha256(f"{user_id}|{ident}".encode()).hexdigest()[:32]


def is_partial(tool: str, payload: dict[str, Any]) -> bool:
    """Is this answer less than the whole body? A part (it says `body_total_chars`), or a body the
    generic guard cut (the notice lists the field)."""
    if "body_total_chars" in payload:
        return True
    notice = payload.get("truncated")
    if isinstance(notice, dict) and "original_chars" in notice:
        fields = BODY_FIELDS.get(tool, ())
        return any(str(f).split(" ")[0] in fields for f in notice.get("fields") or ())
    return False


def remember_read(tool: str, args: dict[str, Any], payload: dict[str, Any], user_id: str) -> None:
    """After a read of a note or task: remember, for this caller and this item, whether what they
    were shown was partial. A complete read forgets it. A cache that fails changes nothing (the
    refusal below is then simply not made, as on a deployment without the switch)."""
    ident = _ident(tool, args)
    if ident is None:
        return
    try:
        if is_partial(tool, payload):
            cache.set(_marker(user_id, ident), 1, PARTIAL_READ_TTL)
        else:
            cache.delete(_marker(user_id, ident))
    except Exception:  # noqa: BLE001 - a marker never fails a read
        log.warning("MCP partial-read marker not stored for %s", tool, exc_info=True)


def refusal_for_write(tool: str, args: dict[str, Any], user_id: str) -> str | None:
    """The sentence that refuses a write which would REPLACE a body this caller has only partly
    read (`update_note` or `update_task` with `content_text`), else None. Nothing is changed."""
    field = _REPLACES_BODY.get(tool)
    if field is None or args.get(field) is None:
        return None
    ident = _ident(tool, args)
    try:
        partial = ident is not None and bool(cache.get(_marker(user_id, ident)))
    except Exception:  # noqa: BLE001 - fail open, as the rest of the layer does
        log.warning("MCP partial-read marker not read for %s", tool, exc_info=True)
        return None
    if not partial:
        return None
    what = _WHAT[_READ_OF[tool]]
    return (
        f"You have read only part of this {what} (`{_READ_OF[tool]}` answered in parts), and "
        f"`{field}` replaces the WHOLE body, so this write would delete the rest. Nothing was "
        f"changed. Read it completely first (a body of about 20,000 characters or less comes back "
        f"whole), {_WRITE_ALTERNATIVE[tool]}."
    )
