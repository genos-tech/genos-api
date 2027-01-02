"""BlockNote → Markdown rendering for agent-read entity bodies.

The inverse of `blocknote_md.markdown_to_blocks`. That module exists so
the agent can *write* structure; this one exists so it can *read* it.

Until now the only way a tool could surface a body was
`text_extraction.extract_text`, a flattener built for the search index:
it walks every `content`/`children` array and joins the text runs. That
is right for embeddings — structure is noise to a vector — and wrong for
anything that has to act on the body. A task description written as

    ## Acceptance criteria
    - [ ] returns 404 for a foreign team
    - [x] covered by a test

flattens to one undifferentiated line: the heading stops being a
heading, the checkboxes vanish, and a reader cannot tell which items are
already done. Consumers that hand a task spec to an external coding
agent (the MCP surface) need the markdown back.

Scope is deliberately the same small vocabulary `markdown_to_blocks`
emits — heading / paragraph / list items / links / bold / italic — plus
the block types the *editor* can produce that it cannot: checklists,
code blocks, quotes, tables, and media. Anything unrecognised degrades
to its flattened text rather than disappearing, so this is never lossier
than `extract_text` was.

Text that `markdown_to_blocks` would read as formatting comes out behind a
backslash (`_escaped`), so a body read and saved again keeps it; all other
text comes out as it is stored. Code and math are never escaped.

Like `extract_text`, this never raises: an unknown or malformed shape
yields the best text available (or `""`), because the callers are read
paths where a body that renders badly beats a request that 500s.
"""

from __future__ import annotations

import re
import string
from typing import Any

from origin.search_engine.agent.tools import md_linear
from origin.search_engine.agent.tools.blocknote_md import (
    _DIVIDER_RE,
    _QUOTE_RE,
    _TABLE_SEPARATOR_RE,
    _display_math,
    _match_fence,
    address_reads_whole,
    keep_backslashes,
    read_as_syntax,
)

# The body-shape zoo (bare list / {"content": …} / {"blocks": …} / a
# plain string from older writers) is normalised in exactly one place.
# Importing it keeps that single source of truth rather than growing a
# second copy here that drifts the first time a writer invents a shape.
from origin.search_engine.text_extraction import _top_level_blocks, chip_label, extract_text
from origin.services.mention_extractor import AI_APP_MENTION_ID

# Blocks that form a tight run — consecutive items are one markdown list,
# not separate paragraphs.
_LIST_TYPES = frozenset({"bulletListItem", "numberedListItem", "checkListItem"})

# Media blocks render as a link/image using whatever the editor stored.
_MEDIA_TYPES = frozenset({"image", "video", "audio", "file"})

_INDENT = "  "


# Emphasis styles, in wrapping order (innermost first). Bold outside
# italic is the conventional nesting.
_EMPHASIS = (("strike", "~~"), ("italic", "*"), ("bold", "**"))
_MARKER = dict(_EMPHASIS)
# Which style opens first when two span the same runs.
_OUTERMOST_FIRST = tuple(style for style, _ in reversed(_EMPHASIS))


# A punctuation character of stored text stands, while a line is put together, as a lone surrogate
# (no stored text can hold one), so `_escaped` can tell it from the markers written around it.
_LITERAL = 0xDE00
_AS_LITERAL = {ord(c): chr(_LITERAL + ord(c)) for c in string.punctuation}
# `•` can open a bullet too. It takes the first place, which no punctuation has.
_AS_LITERAL[ord("•")] = chr(_LITERAL)
_FROM_LITERAL = {stand_in: chr(code) for code, stand_in in _AS_LITERAL.items()}
_LITERAL_RE = re.compile(f"[{''.join(_AS_LITERAL.values())}]")
# What can pair with a later character, escaped outright if a few rounds do not settle a line.
_PAIRING = frozenset("`*_~[$")
_ROUNDS = 4


def _literal(text: str) -> str:
    """Stored text, to be written so that it is read as text."""
    return text.translate(_AS_LITERAL)


def _opens_block(lines: list[str], i: int, last_closer: int) -> int | None:
    """Where in line `i` of a paragraph the backslash goes that keeps it from opening a block of
    its own, counted from its first non-space character. None when it opens none."""
    stripped = lines[i].strip()
    if (
        md_linear.match_heading(stripped)
        or _QUOTE_RE.match(stripped)
        or _DIVIDER_RE.match(stripped)
        or _match_fence(stripped)
        # Display math: closed by a later line, or on this one. (Asked this way, not of
        # `_display_math` over every later line, to stay linear.)
        or (stripped.startswith("$$") and (i < last_closer or _display_math([stripped], 0)))
        or md_linear.match_bullet(stripped) is not None
        or (i and "|" in stripped and _TABLE_SEPARATOR_RE.match(stripped))
    ):
        return 0
    if md_linear.match_numbered(stripped) is not None:
        return next(at for at, char in enumerate(stripped) if not char.isdecimal())
    return None


def _openers(line: str, marker: str) -> list[int]:
    """The positions of `line`, written after `marker`, that would turn it into another block."""
    lines = line.split("\n")
    last_closer = max((i for i, t in enumerate(lines) if t.strip().endswith("$$")), default=-1)
    found: list[int] = []
    offset = 0
    for i, text in enumerate(lines):
        indent = len(text) - len(text.lstrip())
        if i == 0 and marker:
            whole = (marker + text).strip()
            if _DIVIDER_RE.match(whole) or (
                marker in ("- ", "* ") and md_linear.match_check(whole)
            ):
                found.append(indent)
        else:
            at = _opens_block(lines, i, last_closer)
            if at is not None:
                found.append(offset + indent + at)
        offset += len(text) + 1
    return found


def _line_ends(chars: list[str]) -> set[int]:
    """The positions with nothing but space after them on their line."""
    ends: set[int] = set()
    at_end = True
    for i in range(len(chars) - 1, -1, -1):
        if chars[i] == "\n":
            at_end = True
            continue
        if at_end:
            ends.add(i)
        at_end = at_end and chars[i].isspace()
    return ends


def _running_text_from(chars: list[str], marker: str | None) -> int:
    """The first position read as running text, where a `\\` ending a line is a line break: all of
    a paragraph, what follows the first line of a heading or a list item, nothing elsewhere."""
    if marker == "":
        return 0
    if marker is None or "\n" not in chars:
        return len(chars)
    return chars.index("\n")


def _write(chars: list[str], escaped: set[int]) -> tuple[str, dict[int, int]]:
    """The line with a backslash before each of `escaped`, and where each character landed."""
    out: list[str] = []
    origin: dict[int, int] = {}
    size = 0
    for i, char in enumerate(chars):
        if i in escaped:
            out.append("\\")
            size += 1
        origin[size] = i
        out.append(char)
        size += 1
    return "".join(out), origin


def _escaped(rendered: str, marker: str | None = None) -> str:
    """`rendered` with its stored text written out, a backslash before each character
    `markdown_to_blocks` would otherwise read as formatting and before no other. `marker` is what
    the line is written after ("" for a paragraph), or None where no line can open a block."""
    if not _LITERAL_RE.search(rendered):
        return rendered
    chars = list(rendered)
    literal: set[int] = set()
    for i, char in enumerate(chars):
        if _LITERAL_RE.match(char):
            literal.add(i)
            chars[i] = _FROM_LITERAL[char]
    size = len(chars)

    ends = _line_ends(chars)
    running = _running_text_from(chars, marker)
    escaped: set[int] = set()
    for i in literal:
        nxt = chars[i + 1] if i + 1 < size else "\n"
        # (A formula the renderer wrote is raw source: no stored character is inside one.)
        if chars[i] == "\\":
            if nxt in string.punctuation or nxt == "•" or (i in ends and i >= running):
                escaped.add(i)
        elif chars[i] == "$":
            # Against a formula's own `$` it would stop that being read as math.
            if any(0 <= j < size and chars[j] == "$" and j not in literal for j in (i - 1, i + 1)):
                escaped.add(i)

    pairing = {i for i in literal if chars[i] in _PAIRING}
    for _ in range(_ROUNDS):
        line, origin = _write(chars, escaped)
        found: set[int] = set()
        if marker is not None:
            found.update(origin[p] for p in _openers(line, marker) if p in origin)
        # Most prose has nothing that can pair and no link, so its inline reading need not be
        # worked out.
        if pairing or "](" in line:
            syntax, loose = read_as_syntax(line.replace("\n", " "))
            found.update(origin[p] for p in syntax if p in origin)
            # A marker of the renderer's own left as text: a stored character beside it is in
            # the way.
            if any(origin.get(p) not in literal for p in loose if p in origin):
                found |= pairing
        found = (found & literal) - escaped
        if not found:
            return line
        escaped |= found
    # A stored `)` can close a link too, one more for each that is escaped.
    closing = {i for i in literal if chars[i] == ")"} if "](" in line else set()
    return _write(chars, escaped | pairing | closing)[0]


def _wrap(text: str, style: str) -> str:
    """`text` in `style`'s markers, its edge whitespace kept outside:
    `** x**` doesn't parse as bold, `**x**` after a space does."""
    core = text.strip()
    if not core:
        return text
    lead = text[: len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()) :]
    return f"{lead}{_MARKER[style]}{core}{_MARKER[style]}{trail}"


def _nest(runs: list[tuple[str, frozenset[str]]]) -> str:
    """Rendered runs, each with its emphasis, as properly nested markers.

    At each run still missing a style, open the one that carries furthest
    and recurse into what it covers without it: bold `a `, bold-italic
    `b`, bold ` c` render `**a *b* c**`. Wrapping each style-set group on
    its own gives `**a *****b***** c**`, which no parser reads back
    (MIP-705). Depth is bounded by the three styles.
    """
    out: list[str] = []
    i = 0
    while i < len(runs):
        text, emphasis = runs[i]
        if not emphasis:
            out.append(text)
            i += 1
            continue
        best, best_end = "", i
        for style in _OUTERMOST_FIRST:
            if style not in emphasis:
                continue
            end = i + 1
            while end < len(runs) and style in runs[end][1]:
                end += 1
            if end > best_end:
                best, best_end = style, end
        inner = [(t, e - {best}) for t, e in runs[i:best_end]]
        out.append(_wrap(_nest(inner), best))
        i = best_end
    return "".join(out)


def _emphasis_of(node: dict[str, Any], strip: frozenset[str]) -> frozenset[str]:
    """The emphasis a node carries beyond `strip` (the styles an
    enclosing run already wraps). A link carries what every run of its
    label shares, so `**see [docs](u)**` wraps the link once."""
    ntype = node.get("type")
    if ntype == "text":
        styles = node.get("styles")
        if not isinstance(styles, dict):
            return frozenset()
        return frozenset(s for s, _ in _EMPHASIS if styles.get(s)) - strip
    if ntype == "link":
        runs = node.get("content")
        if not isinstance(runs, list) or not runs:
            return frozenset()
        shared = [_emphasis_of(r, strip) if isinstance(r, dict) else frozenset() for r in runs]
        return frozenset.intersection(*shared)
    return frozenset()


def _styled(text: str, styles: dict[str, Any]) -> str:
    """One text run, in a code span if it is code. Emphasis is wrapped
    by `_inline`, outside the span — ``**`x`**`` renders (and
    `markdown_to_blocks` reads it back as bold code), but `` `**x**` ``
    would show literal asterisks inside it.
    """
    if styles.get("code"):
        # The fence must be longer than any backtick run inside, and
        # padded when the text starts/ends with one (CommonMark), or a
        # span holding a backtick re-parses as a different span.
        longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
        fence = "`" * (longest + 1)
        pad = " " if text.startswith("`") or text.endswith("`") else ""
        return f"{fence}{pad}{text}{pad}{fence}"
    return _literal(text)


def _inline(nodes: Any, strip: frozenset[str] = frozenset()) -> str:
    """Render one block's inline `content` array to markdown.

    Neighbouring runs sharing a style are wrapped in it once (`_nest`):
    per-run wrapping turns bold code followed by bold text into
    ``**`x`**** y**``, whose middle `****` re-parses as literal
    asterisks — and agents edit bodies by re-saving this rendering.
    """
    if isinstance(nodes, str):
        return _literal(nodes)
    if not isinstance(nodes, list):
        return ""
    runs: list[tuple[str, frozenset[str]]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        emphasis = _emphasis_of(node, strip)
        rendered = _inline_node(node, strip | emphasis)
        if not rendered:
            continue  # an empty run must not split a group into `**a****b**`
        runs.append((rendered, emphasis))
    return _nest(runs)


def _inline_node(node: dict[str, Any], strip: frozenset[str]) -> str:
    ntype = node.get("type")
    if ntype == "text":
        styles = node.get("styles")
        text = str(node.get("text") or "")
        return _styled(text, styles) if text and isinstance(styles, dict) else _literal(text)
    if ntype == "link":
        href = str(node.get("href") or "")
        label = _inline(node.get("content"), strip) or _literal(href)
        return _link(label, href) if href else label
    if ntype == "customEmoji":
        name = (node.get("props") or {}).get("name")
        return _literal(f":{name}:") if name else ""
    if ntype == "math":
        return _inline_math(node.get("content"))
    if ntype in _CHIP_TOKENS:
        return _chip(node)
    # Unknown inline type — recover any text it carries rather than
    # dropping the run (mirrors _walk_inline's fallback).
    text = node.get("text")
    return _literal(str(text)) if text else ""


def _link(label: str, href: str) -> str:
    """`[label](href)`. A `]` of the label's own text would end it early, and in a label holding a
    code span so would a `[`, the nearest to the `]` opening the link. The address is written
    as it is (its backslashes are read as typed), but one at its end would escape the `)`, and in
    a web address a `)` that would end it early is percent-encoded."""
    label = label.replace(_literal("]"), "\\]")
    if "`" in label:  # only a code span puts an unmarked backtick there
        label = label.replace(_literal("["), "\\[")
    if href.endswith("\\"):
        href = href[:-1] + "%5C"
    if ")" in href and href.startswith(md_linear.WEB_SCHEMES) and not address_reads_whole(href):
        href = href.replace(")", "%29")
    return f"[{label}]({href})"


def _inline_math(content: Any) -> str:
    """Inline math as `$source$`, what `blocknote_md` reads back. LaTeX has
    no bare `$` (a dollar sign is `\\$`), so a source with one, which `$...$`
    could not carry, degrades to a code span rather than being dropped."""
    source = " ".join(str(content or "").split())
    if not source:
        return ""
    if re.search(r"(?<!\\)\$", source):
        return f"`{source}`"
    return f"${source}$"


def _note_token(props: dict[str, Any]) -> str | None:
    # Note families share no id space, so the token names the family. A
    # chat-note chip has no token `entity_chips` resolves; it renders as
    # its label alone.
    kind = props.get("noteKind")
    if kind == "task":
        return "note:task:{noteId}"
    if kind in ("my", "shared", "team"):
        return "note:personal:{noteId}"
    return None


# Chip node type → token template, or a function of props returning one:
# what `blocknote_md` + `entity_chips` read back into the same chip.
_CHIP_TOKENS: dict[str, Any] = {
    "mention": "user:{userId}",
    "mentionGroup": "group:{groupId}",
    "hashTask": "task:{taskId}",
    "hashProject": "project:{projectId}",
    "hashNote": _note_token,
    "hashChat": "chat:gm:{chatId}",
}


def _chip(node: dict[str, Any]) -> str:
    """A chip as `[@Ken](user:<uuid>)` / `[#MIP-708 · Chips](task:1577)`:
    readable as markdown, and re-parsed into the same chip when the body
    is saved back (MIP-708). Rendering only the label, as this used to
    for mentions (and nothing at all for `#` chips), made every
    read-modify-write of a body silently strip them."""
    label = chip_label(node)
    if not label:
        return ""
    props = node.get("props") or {}
    # "AI app" (MIP-4335) is no person: plain words, never a user chip to read back.
    if node["type"] == "mention" and props.get("userId") == AI_APP_MENTION_ID:
        return label
    # A compact task chip (MIP-739) shows its id alone; written that way
    # its label is what `blocknote_md` reads back as compact.
    if node["type"] == "hashTask" and props.get("labelMode") == "id" and props.get("displayId"):
        label = f"#{props['displayId']}"
    template = _CHIP_TOKENS[node["type"]]
    template = template(props) if callable(template) else template
    try:
        token = template.format(**{k: str(v) for k, v in props.items()}) if template else ""
    except (KeyError, IndexError, ValueError):
        token = ""
    # An empty id (`task:`) or a stray bracket would not survive the
    # round trip; the label alone is the honest rendering then.
    if not token or token.endswith(":") or re.search(r"[\s()\[\]]", token):
        return _literal(label)
    # `]` would close the label early, and `[`…`]` inside it would re-parse
    # as a link of its own. A backslash or a backtick of the name's would
    # break the link, so the chip would be lost.
    safe = label.replace("[", "(").replace("]", ")")
    safe = keep_backslashes(safe).replace("`", "\\`")
    return f"[{safe}]({token})"


def _plain(nodes: Any) -> str:
    """Inline content with no markers — for code blocks, where markdown
    syntax inside the source must stay literal."""
    if isinstance(nodes, str):
        return nodes
    if not isinstance(nodes, list):
        return ""
    return "".join(
        str(n.get("text") or "") for n in nodes if isinstance(n, dict) and n.get("type") == "text"
    )


def _is_checked(props: dict[str, Any]) -> bool:
    """BlockNote has stored `checked` as both a bool and the string
    "true" over its lifetime; the frontend's renderer accepts either, so
    this does too."""
    checked = props.get("checked")
    return checked is True or checked == "true"


def _render_table(block: dict[str, Any]) -> str:
    """Best-effort pipe table. Falls back to flattened text when the
    shape isn't the `{"rows": [{"cells": [[inline…], …]}]}` we know."""
    content = block.get("content")
    rows = content.get("rows") if isinstance(content, dict) else None
    if not isinstance(rows, list) or not rows:
        return _escaped(_inline(block.get("content")))
    rendered: list[list[str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        cells = row.get("cells")
        if not isinstance(cells, list):
            continue
        # A cell is an inline array; newer BlockNote wraps it in a dict.
        rendered.append(
            [
                _escaped(_inline(cell.get("content") if isinstance(cell, dict) else cell)).replace(
                    "|", "\\|"
                )
                for cell in cells
            ]
        )
    if not rendered:
        return ""
    width = max(len(r) for r in rendered)
    lines = []
    for i, row in enumerate(rendered):
        padded = row + [""] * (width - len(row))
        lines.append("| " + " | ".join(padded) + " |")
        if i == 0:
            # The editor has no header concept, but markdown requires a
            # separator for the table to render at all — treat row 0 as
            # the header, which is what the UI displays anyway.
            lines.append("| " + " | ".join(["---"] * width) + " |")
    return "\n".join(lines)


def _render_media(block: dict[str, Any], btype: str) -> str:
    props = block.get("props") or {}
    url = str(props.get("url") or "")
    label = str(props.get("caption") or props.get("name") or btype)
    if not url:
        return _escaped(_literal(label), "") if label != btype else ""
    link = _escaped(_link(_literal(label), url))
    return f"!{link}" if btype == "image" else link


# The editors' plain-text blocks with a rendered preview, and the fence tag
# `blocknote_md` reads each back from.
_SOURCE_BLOCK_FENCES = {"mathBlock": "math", "diagram": "mermaid"}


def _render_source_block(tag: str, source: str, indent: str) -> str:
    """A fenced block, its fence longer than any backtick run in the source
    so the source cannot close it early."""
    longest = max((len(run) for run in re.findall(r"`+", source)), default=0)
    fence = "`" * max(3, longest + 1)
    body = "\n".join(f"{indent}{line}" for line in source.split("\n")) if indent else source
    return f"{indent}{fence}{tag}\n{body}\n{indent}{fence}"


def _render_leaf(block: dict[str, Any], depth: int, bullet: str) -> str:
    """One non-list block, indented for its nesting depth."""
    indent = _INDENT * depth
    btype = str(block.get("type") or "")
    props = block.get("props") if isinstance(block.get("props"), dict) else {}

    if btype == "heading":
        try:
            level = int(props.get("level") or 1)
        except (TypeError, ValueError):
            level = 1
        level = min(max(level, 1), 6)
        marker = "#" * level + " "
        text = _escaped(_inline(block.get("content")), marker)
        return f"{indent}{marker}{text}" if text else ""

    if btype == "codeBlock":
        language = str(props.get("language") or "")
        return _render_source_block(language, _plain(block.get("content")), indent)

    if btype in _SOURCE_BLOCK_FENCES:
        return _render_source_block(
            _SOURCE_BLOCK_FENCES[btype], _plain(block.get("content")), indent
        )

    if btype == "quote":
        text = _escaped(_inline(block.get("content")))
        return "\n".join(f"{indent}> {line}" for line in text.split("\n")) if text else ""

    if btype == "table":
        table = _render_table(block)
        if not table:
            return ""
        return "\n".join(f"{indent}{line}" for line in table.split("\n")) if indent else table

    if btype in _MEDIA_TYPES:
        media = _render_media(block, btype)
        return f"{indent}{media}" if media else ""

    if btype == "divider":
        return indent + bullet * 3

    # paragraph and anything unrecognised: render whatever inline content
    # it has. Never drop the block.
    text = _escaped(_inline(block.get("content")), "")
    return f"{indent}{text}" if text else ""


def _render_list_item(block: dict[str, Any], depth: int, number: int, bullet: str) -> list[str]:
    indent = _INDENT * depth
    btype = block.get("type")
    if btype == "numberedListItem":
        marker = f"{number}. "
    elif btype == "checkListItem":
        props = block.get("props") if isinstance(block.get("props"), dict) else {}
        marker = f"{bullet} [x] " if _is_checked(props) else f"{bullet} [ ] "
    else:
        marker = f"{bullet} "
    lines = [f"{indent}{marker}{_escaped(_inline(block.get('content')), marker)}"]
    # Children stay inside the same list part so the run isn't broken by
    # a blank line, which would end the list in most markdown parsers.
    for part in _render_blocks(block.get("children") or [], depth + 1, bullet):
        lines.extend(part.split("\n"))
    return lines


def _render_blocks(blocks: Any, depth: int = 0, bullet: str = "-") -> list[str]:
    """Render blocks into markdown *parts* — each part is one logical
    chunk, later joined by blank lines. Consecutive list items collapse
    into a single part so the list stays tight."""
    if not isinstance(blocks, list):
        return []
    parts: list[str] = []
    pending: list[str] = []
    number = 0

    def flush() -> None:
        nonlocal pending, number
        if pending:
            parts.append("\n".join(pending))
            pending = []
        number = 0

    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "")

        if btype in _LIST_TYPES:
            number = number + 1 if btype == "numberedListItem" else 0
            pending.extend(_render_list_item(block, depth, number, bullet))
            continue

        flush()
        leaf = _render_leaf(block, depth, bullet)
        if leaf:
            parts.append(leaf)
        # A non-list block can still nest (toggle blocks, table cells in
        # some versions) — render children as siblings at one more depth.
        parts.extend(_render_blocks(block.get("children") or [], depth + 1, bullet))

    flush()
    return parts


def blocks_to_markdown(body: Any, *, bullet: str = "-") -> str:
    """Render a BlockNote body to markdown. `bullet` is `-` or `*`, for lists and dividers.

    Never raises — an unknown shape degrades to `extract_text`'s plain
    output, and a wholly unparseable one to `""`.
    """
    try:
        blocks = _top_level_blocks(body)
        if not blocks:
            # Plain strings and shapes we don't recognise: extract_text
            # already handles both, and its answer beats an empty one.
            return extract_text(body)
        return "\n\n".join(_render_blocks(blocks, bullet=bullet)).strip()
    except Exception:  # noqa: BLE001 - read path; a bad body must not 500
        return extract_text(body)
