"""Markdown → BlockNote block conversion for agent-written bodies.

The agent writes markdown. When it saves that into a note or a task
body, the body must be BlockNote-shaped JSON so the editor renders the
structure natively instead of showing one wall of plain text with
literal `##`/`**`/`|` control characters.

Vocabulary: headings, bullet / numbered / check lists (nested by
indentation), quotes, fenced code blocks, pipe tables, dividers, and
inline **bold**, *italic*, ~~strike~~, `code` and links, plus the editors'
free math and diagram blocks (below). Block and
inline shapes are the ones BlockNote 0.49's own `tryParseMarkdownToBlocks`
produces for the same input (the frontend's note import uses that
parser), so a body the agent writes is indistinguishable from one a user
imported or typed. `blocknote_render.blocks_to_markdown` is the inverse.

A backslash before ASCII punctuation or `•` makes that character text (`\\*`,
`\\_`, `\\[`, `\\#`, `\\\\`, `\\•`, …), except inside code and math, where the
backslash is part of the source. An `_` inside a bare web address is text too.
Parentheses that pair inside a web link's address are part of it, and a line
whose opening backticks are closed again on it is inline code, not a fence.

Math and diagrams (MIP-1023). The editors have two blocks whose source is
plain text with a rendered preview (`@blocknote/math-block`,
`@blocknote/diagram-block`): a fence tagged `math` (GitHub's spelling) or a
`$$` display block is a `mathBlock`, a fence tagged `mermaid` is a `diagram`,
and `$x^2$` inside text is an inline `math` node (pandoc's rule, tightened:
the opener is followed, and the closer preceded, by a non-space, and neither
touches an ASCII letter or digit on its outer side, so "$5 and $10" and
`$HOME/$USER` stay text). `blocknote_render` writes
them back the same way, so an agent that edits the text around a formula or
a diagram keeps it instead of flattening it to a paragraph of source.

Citation tokens (`[prose](type:id)` and bare `[type:id]`)
are resolved into in-app `/workspace/...` links when the caller supplies
an `entity_link_resolver` (see `entity_links.resolve_note_entity_link`;
create_note / update_note pass one bound to the caller's team); without
a resolver, or on a miss, the target degrades to its visible prose
(never a dead link).

`@` mentions and `#` references (MIP-708) become the editor's own inline
chips (`mention`, `hashTask`, …) when the caller supplies an
`entity_chip_resolver` (`entity_chips.chip_resolver`): a bare `[task:12]`
or `[user:<uuid>]`, a link labelled `@…`/`#…` (`[@Ken](user:<uuid>)`), or
a bare `#PRJ-123`. `blocknote_render` writes chips back in the link form,
so a body read and re-saved keeps them.

The output is consumed by two places, both of which this shape satisfies:
  * the BlockNote editor (default block types with the standard props;
    the task/note schemas keep every default block), and
  * the reindex chunker (`text_extraction.extract_sections`), which walks
    `content`/`children` of every block type — table cells included —
    and splits on `heading` blocks, so structured output actually
    *improves* search precision (heading-bounded sections).
"""

from __future__ import annotations

import re
import string
import uuid
from bisect import bisect_left
from collections import Counter, defaultdict
from typing import Any, Callable, Iterator

from origin.search_engine.agent.tools import md_linear

# Maps a citation token ("task:12") to (href, fallback_label), or None
# when it can't be resolved (unknown id, foreign team, unsupported type).
EntityLinkResolver = Callable[[str], "tuple[str, str] | None"]
# Maps a chip token ("task:12", "user:<uuid>", "display:MIP-7") to the
# inline `mention` / `hash*` node the editor renders as a clickable chip,
# or None to fall back to the link resolver / prose. See `entity_chips`.
EntityChipResolver = Callable[[str], "dict[str, Any] | None"]

_BASE_PROPS = {
    "textColor": "default",
    "textAlignment": "left",
    "backgroundColor": "default",
}

# Emphasis delimiter runs, paired by `_format_spans`. A run's (single,
# double) style; `~` only pairs as `~~`.
_DELIM_RUN_RE = re.compile(r"\*+|_+|~+")
_MARKER_CLUSTER_RE = re.compile(r"[*_~]+")
_DELIM_STYLES = {"*": ("italic", "bold"), "_": ("italic", "bold"), "~": (None, "strike")}
_STYLE_ORDER = ("bold", "italic", "strike")
# Code spans are cut out before any other inline rule runs: their text is
# literal, so `` `**x**` `` or `` `[a](b)` `` must not become bold or a link.
# (Code spans, links, bare chips, headings and list items are matched by the
# linear scanners in `md_linear`: the regexes they replace were quadratic.)

# A character the rules below must read as text stands, while its line is parsed, as one lone
# surrogate: no stored text can hold one, and no rule takes it for a marker, a space or a letter.
_ESCAPED = 0xDC00  # typed as `\\X`
_IN_URL = 0xDD00  # an `_` inside a bare web address
# What a backslash makes text: ASCII punctuation, and the `•` that would open a bullet. Each has a
# place after those two bases; `•` takes the first, which no punctuation has.
_ESCAPABLE = string.punctuation + "•"
_PLACE = {c: ord(c) for c in string.punctuation} | {"•": 0}
_AS_TEXT = {base + place: c for base in (_ESCAPED, _IN_URL) for c, place in _PLACE.items()}
# Code, math and link targets keep the backslash as typed.
_AS_SOURCE = {**_AS_TEXT, **{_ESCAPED + place: "\\" + c for c, place in _PLACE.items()}}
_ESCAPE_RE = re.compile(f"\\\\([{re.escape(_ESCAPABLE)}])")
_ESCAPED_START_RE = re.compile(f"\\d*\\\\[{re.escape(_ESCAPABLE)}]")
# Only `_` is kept from pairing inside an address (`__init__.py`): `*` and `~` can be the marker
# that closes right after one. ASCII, so that an address ends before `。`; the surrogates and
# `_ATOM` are masked characters of the address itself.
_BARE_URL_RE = re.compile(r"https?://(?:(?![<>()\[\]`\"])[!-~\udc00-\udfff\ufffc])+")
# A backslash that would be read as an escape: before one of those, or ending the text.
_ACTIVE_BACKSLASH_RE = re.compile(f"\\\\(?=[{re.escape(_ESCAPABLE)}]|$)")
# Left as they are at the end of an address: an `_` there closes what was opened before it.
_URL_TAIL = "*_~$.,:;!?'}"


def keep_backslashes(text: str) -> str:
    """`text` put into markdown so that its backslashes are read as typed."""
    return _ACTIVE_BACKSLASH_RE.sub(r"\\\\", text)


def _mask_url(match: re.Match) -> str:
    url = match[0]
    body = url.rstrip(_URL_TAIL)
    return body.replace("_", chr(_IN_URL + ord("_"))) + url[len(body) :]


def _mask(text: str, pad: str = "") -> str:
    """`text` (with no code in it) as the inline rules read it: each `\\X` one character of text,
    followed by `pad` (`read_as_syntax` keeps the length with it), and each `_` inside a bare
    web address text too."""
    escaped = _ESCAPE_RE.sub(lambda m: chr(_ESCAPED + _PLACE[m[1]]) + pad, text)
    return _BARE_URL_RE.sub(_mask_url, escaped)


def _unmask(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The finished nodes with each masked character back as itself."""
    for node in nodes:
        if node["type"] == "text":
            node["text"] = node["text"].translate(_AS_TEXT)
        elif node["type"] == "link":
            _unmask(node["content"])
    return nodes


# Accept 1–6 `#` (markdown allows h1–h6) but cap the rendered level at 3,
# which is what BlockNote's default theme supports — a `#### Sub` heading
# renders as level 3 rather than leaking literal `####` into a paragraph.
# (`md_linear.match_heading`; list items: `match_check` before `match_bullet`,
# since `- [ ] x` is also a valid bullet.)
_QUOTE_RE = re.compile(r"^>\s?(.*)$")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})\s*([^`\s]*)")
# A `•` that would open a bullet, written so that it does not.
_ESCAPED_BULLET_RE = re.compile(r"\\•\s")
_DIVIDER_RE = re.compile(r"^(?:-\s*){3,}$|^(?:\*\s*){3,}$|^(?:_\s*){3,}$")
_TABLE_SEPARATOR_RE = re.compile(r"^\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?$")

# Fence info strings that are not code: the editors' plain-text blocks with a
# rendered preview. `latex` / `tex` are NOT here: a fenced LaTeX document is
# code, only `math` (what GitHub renders as a formula) is a formula.
_SOURCE_BLOCK_FENCES = {"math": "mathBlock", "mermaid": "diagram"}
# Inline math, pandoc's `tex_math_dollars` rule, tightened: `$` + a non-space,
# no `$` or newline inside (a backslash escapes), a non-space + `$`. Pandoc
# only keeps the closer from a digit ("$5 and $10"); here the opener also may
# not follow, and the closer may not be followed by, an ASCII letter or digit,
# so `$HOME/$USER` and `US$5-US$10` stay text. ASCII only, on purpose: CJK text
# has no spaces around a formula (エネルギーは$E=mc^2$です). An opener after a
# backslash or another `$` is literal. Scanned by hand (`_inline_math_spans`), once
# through the text: the source cannot contain a `$`, so each opener's scan stops at
# the next one.

# The language of a code block, kept to ids the editor can render (MIP-1604, the api
# half of MIP-1601). BlockNote's highlighted code block throws "Language X is not
# supported." from its node view when `props.language` is not one of the ids below
# (`typescript`, not its alias `ts`), and the note body then never mounts. So an
# imported fence name is resolved here: an id passes, an alias maps to its id,
# anything else (go, dockerfile, toml, ...) is plain `text`, and the code itself is
# never touched.
#
# KEEP IN SYNC with genos-frontend `src/components/editors/codeBlockLanguage.ts`
# (`resolveCodeLanguage`, `EXTRA_CODE_LANGUAGE_ALIASES`) and `@blocknote/code-block`'s
# `codeBlockOptions.supportedLanguages` (BlockNote 0.57). The data is copied, not
# shared; `TestCodeBlockLanguage` checks that every alias target is in the id list.
SUPPORTED_CODE_LANGUAGE_IDS = frozenset(
    (
        "text",
        "c",
        "cpp",
        "css",
        "glsl",
        "graphql",
        "haml",
        "html",
        "java",
        "javascript",
        "json",
        "jsonc",
        "jsonl",
        "jsx",
        "julia",
        "less",
        "markdown",
        "mdx",
        "php",
        "postcss",
        "pug",
        "python",
        "r",
        "regexp",
        "sass",
        "scss",
        "shellscript",
        "sql",
        "svelte",
        "typescript",
        "vue",
        "vue-html",
        "wasm",
        "wgsl",
        "xml",
        "yaml",
        "tsx",
        "haskell",
        "csharp",
        "latex",
        "lua",
        "mermaid",
        "ruby",
        "rust",
        "scala",
        "swift",
        "kotlin",
        "objective-c",
    )
)

# Aliases the editor's own language picker carries (its ``` shortcut resolves them the
# same way, so `py` lands as `python` either way).
PICKER_CODE_LANGUAGE_ALIASES = {
    "txt": "text",
    "plain": "text",
    "c++": "cpp",
    "gql": "graphql",
    "js": "javascript",
    "jl": "julia",
    "md": "markdown",
    "jade": "pug",
    "py": "python",
    "regex": "regexp",
    "bash": "shellscript",
    "sh": "shellscript",
    "shell": "shellscript",
    "zsh": "shellscript",
    "ts": "typescript",
    "yml": "yaml",
    "typescriptreact": "tsx",
    "hs": "haskell",
    "c#": "csharp",
    "cs": "csharp",
    "mmd": "mermaid",
    "rb": "ruby",
    "rs": "rust",
    "kt": "kotlin",
    "kts": "kotlin",
    "objc": "objective-c",
}

# Names the picker does not carry, each pointing at a supported id. A language with no
# highlighter in the editor is deliberately NOT here: it resolves to `text`.
EXTRA_CODE_LANGUAGE_ALIASES = {
    # JavaScript / TypeScript family
    "node": "javascript",
    "nodejs": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "javascriptreact": "jsx",
    "mts": "typescript",
    "cts": "typescript",
    # Shell
    "console": "shellscript",
    "shell-session": "shellscript",
    "shellsession": "shellscript",
    "terminal": "shellscript",
    "ksh": "shellscript",
    "fish": "shellscript",
    # Data / markup
    "htm": "html",
    "xhtml": "html",
    "svg": "xml",
    "xsd": "xml",
    "xsl": "xml",
    "plist": "xml",
    "json5": "jsonc",
    "ndjson": "jsonl",
    "yamlfrontmatter": "yaml",
    "mdown": "markdown",
    # Others
    "python3": "python",
    "py3": "python",
    "pyw": "python",
    "cc": "cpp",
    "cxx": "cpp",
    "hpp": "cpp",
    "h": "c",
    "c-sharp": "csharp",
    "golang": "text",
    "tex": "latex",
    "postgresql": "sql",
    "postgres": "sql",
    "mysql": "sql",
    "sqlite": "sql",
    "plsql": "sql",
    # Output, not code
    "plaintext": "text",
    "none": "text",
    "nohighlight": "text",
    "output": "text",
    "log": "text",
    "diff": "text",
}

_CODE_LANGUAGE_ALIASES = {**EXTRA_CODE_LANGUAGE_ALIASES, **PICKER_CODE_LANGUAGE_ALIASES}
_PLAIN_TEXT_LANGUAGE = "text"


def resolve_code_language(raw: object) -> str:
    """The editor id for a fence's language name: an id passes through, an alias (any
    case) maps to its id, anything else (including no name, or a non-string) is `text`.
    Only the first word counts, so `ts title="a.ts"` or `js {1,3}` still resolve.
    Mirrors the frontend's `resolveCodeLanguage`. Never raises."""
    if not isinstance(raw, str):
        return _PLAIN_TEXT_LANGUAGE
    name = re.split(r"[\s{]", raw.strip(), maxsplit=1)[0].lower()
    name = name.removeprefix(".").removeprefix("language-")
    if not name:
        return _PLAIN_TEXT_LANGUAGE
    if name in SUPPORTED_CODE_LANGUAGE_IDS:
        return name
    return _CODE_LANGUAGE_ALIASES.get(name, _PLAIN_TEXT_LANGUAGE)


# A nested list item is indented at least this far past its parent's
# marker column (CommonMark accepts 2 for `-`, and 2–4 is what models emit).
_MIN_NEST_INDENT = 2


def _text_node(text: str, styles: dict[str, bool] | None = None) -> dict[str, Any]:
    return {"type": "text", "text": text, "styles": styles or {}}


class _Delim:
    """One run of `*`, `_` or `~~`; `lo`..`hi` are its characters not yet
    used as markers."""

    __slots__ = ("char", "seq", "lo", "hi", "length", "can_open", "can_close")

    def __init__(self, char: str, seq: int, lo: int, hi: int, can_open: bool, can_close: bool):
        self.char, self.seq, self.lo, self.hi = char, seq, lo, hi
        self.length, self.can_open, self.can_close = hi - lo, can_open, can_close


def _ascii_alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _delims(text: str) -> list[_Delim]:
    """The delimiter runs that can open and/or close emphasis. A run
    opens when followed by non-space and closes when preceded by one —
    CommonMark's flanking rule without its punctuation clauses. Those
    refuse `**注意:**本文`, the shape Japanese bodies take, and markers
    stacked against each other (`**~~x~~**y`), which is what
    `blocks_to_markdown` writes where a style ends mid-word. `_` never
    opens or closes inside a word, so `snake_case_name` stays literal;
    `*` may (`**a*b***` is bold `a` then bold-italic `b`), as on GitHub.

    Flanking is judged from the text around the whole cluster of
    markers, so in ` ~~**x` the `**` opens and can't close on the `~`
    before it — that would steal an enclosing `*`'s match."""
    out: list[_Delim] = []
    clusters = {m.start(): m.end() for m in _MARKER_CLUSTER_RE.finditer(text)}
    cluster = (0, 0)
    for m in _DELIM_RUN_RE.finditer(text):
        char, lo, hi = m.group()[0], m.start(), m.end()
        if lo in clusters:
            cluster = (lo, clusters[lo])
        if char == "~" and hi - lo != 2:
            continue
        before = text[cluster[0] - 1] if cluster[0] else " "
        after = text[cluster[1]] if cluster[1] < len(text) else " "
        can_open, can_close = not after.isspace(), not before.isspace()
        if char == "_":
            can_open = can_open and not _ascii_alnum(before)
            can_close = can_close and not _ascii_alnum(after)
        if can_open or can_close:
            out.append(_Delim(char, len(out), lo, hi, can_open, can_close))
    return out


def _format_spans(text: str) -> list[tuple[int, int, dict[str, bool]]]:
    """`(start, end, styles)` for each run of `text` once the
    bold/italic/strike markers are dropped; unmarked runs carry `{}`.

    Markers pair by CommonMark's delimiter-stack algorithm ("process
    emphasis"), so emphasis nests — `**bold *it* more**`, `***x***`,
    `~~**x**~~` — which a regex alternation can't express (MIP-705). It
    is iterative and visits each delimiter a bounded number of times, so
    a line of thousands of `*` costs linear time, not recursion depth.
    """
    matches: list[tuple[int, int, str]] = []  # styled ranges, markers excluded
    markers: list[tuple[int, int]] = []
    openers: list[_Delim] = []
    # CommonMark's `openers_bottom`: where a failed search for this kind
    # of closer stopped, so the next one doesn't rescan the same openers.
    bottom: dict[tuple[str, bool, int], int] = {}
    for closer in _delims(text):
        while closer.can_close and closer.lo < closer.hi:
            key = (closer.char, closer.can_open, closer.length % 3)
            j = len(openers) - 1
            while j >= 0 and openers[j].seq > bottom.get(key, -1):
                opener = openers[j]
                # The "rule of 3": `*a**b*` must not pair `*` with `**`.
                odd = (opener.can_close or closer.can_open) and (
                    (opener.length + closer.length) % 3 == 0
                    and (opener.length % 3 or closer.length % 3)
                )
                if opener.char == closer.char and not odd:
                    break
                j -= 1
            else:
                bottom[key] = closer.seq - 1
                break
            opener = openers[j]
            use = 2 if opener.hi - opener.lo >= 2 and closer.hi - closer.lo >= 2 else 1
            markers += [(opener.hi - use, opener.hi), (closer.lo, closer.lo + use)]
            matches.append((opener.hi, closer.lo, _DELIM_STYLES[closer.char][use - 1]))
            opener.hi -= use
            closer.lo += use
            # Delimiters between the pair can no longer match anything.
            del openers[j + 1 :]
            if opener.lo == opener.hi:
                openers.pop()
        if closer.can_open and closer.lo < closer.hi:
            openers.append(closer)

    if not matches:
        return [(0, len(text), {})] if text else []
    marker_starts = {lo for lo, _ in markers}
    delta: dict[int, Counter] = defaultdict(Counter)
    for lo, hi, style in matches:
        delta[lo][style] += 1
        delta[hi][style] -= 1
    cuts = sorted({0, len(text), *delta, *(p for span in markers for p in span)})
    level: Counter = Counter()
    spans: list[tuple[int, int, dict[str, bool]]] = []
    for start, end in zip(cuts, cuts[1:]):
        level.update(delta.get(start, {}))
        if start in marker_starts:
            continue
        styles = {s: True for s in _STYLE_ORDER if level[s] > 0}
        if spans and spans[-1][1] == start and spans[-1][2] == styles:
            spans[-1] = (spans[-1][0], end, styles)
        else:
            spans.append((start, end, styles))
    return spans


# Bare citation token in prose — `[task:12]` — that is NOT the label of
# a markdown link (no following paren). Same vocabulary as the frontend's
# CITATION_PATTERN.
_BARE_TOKEN_RE = re.compile(r"\[((?:chat|task|note|project|todo|milestone):[^\]\s]{1,200})\](?!\()")

# Chip forms (MIP-708), all explicit, because a name is never guessed:
#   - a bare `[task:12]` / `[user:<uuid>]` / `[group:4]` token;
#   - a link whose label starts with `@` or `#`: `[@Ken](user:<uuid>)`,
#     `[#MIP-708 · Chips](task:1577)`. The label is the model's; the chip
#     shows the entity's own name, from the DB. A citation link with any
#     other label (`[the plan](task:12)`) stays a link, as before;
#   - a bare `#PRJ-123` display id, which is what people type. Not inside
#     a word (`a#B-1`) and not a heading (headings are cut off by then).
_DISPLAY_ID_RE = re.compile(r"(?<![\w#/&])#([A-Za-z][A-Za-z0-9_]*-\d+)\b")

# Stands in for an atom (code span, link) in the line handed to the
# emphasis pass, so `**`x` y**` and `**see [docs](u)**` still pair their
# markers across it. Atoms are found again by offset, never by this
# character, so a literal U+FFFC in the text stays text.
_ATOM = "\ufffc"

# One line mid-tokenising: literal text, or an atom's finished nodes.
_Parts = list["str | list[dict[str, Any]]"]

# Stands in for a code span while links are looked for; like `_ESCAPED`, no stored text holds it.
_CODE = "\ud800"
# The `[` of a link whose label holds a code span: no other bracket in the label, so of two `[`
# the one nearer the `]`, and no code before the address ends.
_CODE_LABEL_RE = re.compile(f"\\[(?=[^\\[\\]{_CODE}]*{_CODE}[^\\[\\]]*\\]\\([^){_CODE}]+\\))")


def _link_node(href: str, content: list[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "link", "href": href, "content": content}


def _with_styles(node: dict[str, Any], styles: dict[str, bool]) -> dict[str, Any]:
    """An atom node under enclosing emphasis: a code run keeps `code` and
    gains the style; a link passes it to every run of its label."""
    if not styles:
        return node
    if node["type"] == "link":
        return {**node, "content": [_with_styles(c, styles) for c in node["content"]]}
    if node["type"] != "text":
        return node  # a chip (`content: "none"`) carries no styles
    return {**node, "styles": {**node["styles"], **styles}}


def _code_label_links(text: str) -> list[tuple[int, int, int]]:
    """`(start, label_end, end)` of each link whose label holds a code span: a web address or a
    reference, any other `[..](..)` around code staying as the line shows it. Code is cut out of a
    line before links are looked for, which would take such a link apart, so these are found
    first. Their brackets and target are outside code."""
    if "](" not in text or "`" not in text:
        return []
    chars = list(text)
    for start, end, _ in md_linear.iter_code_spans(text, escapes=True):
        chars[start:end] = _CODE * (end - start)
    masked = _mask("".join(chars), pad=_ATOM)  # same offsets
    openers = {m.start() for m in _CODE_LABEL_RE.finditer(masked)}
    # A `[` inside a link or a formula that lies between two code spans is theirs.
    for stretch in re.finditer(f"[^{_CODE}]+", masked):
        rest = list(stretch[0])
        taken = []
        for first, last, _, _ in md_linear.iter_links(stretch[0], web_parens=True):
            taken.append((first, last))
            rest[first:last] = "\n" * (last - first)  # math stops at a link
        taken += [(first, last) for first, last, _ in _inline_math_spans("".join(rest))]
        for first, last in taken:
            openers.difference_update(range(stretch.start() + first, stretch.start() + last))
    if not openers:
        return []
    view = "".join(_ATOM if c == "[" and i not in openers else c for i, c in enumerate(masked))
    return [
        (start, start + 1 + len(label), end)
        for start, end, label, target in md_linear.iter_links(view, web_parens=True)
        if _CODE not in target
        and (target.startswith(md_linear.WEB_SCHEMES) or _REFERENCE_TARGET_RE.fullmatch(target))
    ]


def _collect_code(
    text: str,
    resolver: EntityLinkResolver | None,
    chips: EntityChipResolver | None,
    parts: _Parts,
) -> None:
    """A stretch of a line: code spans are cut out first, since their text is literal, then links
    and citation tokens are read in what lies between them."""
    cursor = 0
    for span_start, span_end, code in md_linear.iter_code_spans(text, escapes=True):
        _collect_links(_mask(text[cursor:span_start]), resolver, chips, parts)
        # CommonMark strips one space each side so `` `` `x` `` `` can
        # hold a backtick; ordinary spans are unaffected.
        if len(code) > 2 and code.startswith(" ") and code.endswith(" "):
            code = code[1:-1]
        parts.append([_text_node(code, {"code": True})])
        cursor = span_end
    _collect_links(_mask(text[cursor:]), resolver, chips, parts)


def _styled_parts(parts: _Parts) -> list[dict[str, Any]]:
    """The parts of a line, or of a link's label, as inline nodes. Emphasis is matched over the
    whole of it with the atoms held in place, so a marker pair wrapping one styles it too."""
    line: list[str] = []
    atoms: dict[int, list[dict[str, Any]]] = {}
    offset = 0
    for part in parts:
        if isinstance(part, str):
            line.append(part)
            offset += len(part)
        else:
            atoms[offset] = part
            line.append(_ATOM)
            offset += 1
    run = "".join(line)
    atom_offsets = sorted(atoms)

    out: list[dict[str, Any]] = []
    for start, end, styles in _format_spans(run):
        cursor = start
        for pos in atom_offsets[bisect_left(atom_offsets, start) : bisect_left(atom_offsets, end)]:
            if pos > cursor:
                out.append(_text_node(run[cursor:pos], dict(styles)))
            out.extend(_with_styles(node, styles) for node in atoms[pos])
            cursor = pos + 1
        if end > cursor:
            out.append(_text_node(run[cursor:end], dict(styles)))
    return out


def _tokenize_inline(
    text: str,
    resolver: EntityLinkResolver | None = None,
    chips: EntityChipResolver | None = None,
) -> list[dict[str, Any]]:
    """Inline content for one line: code spans, links and citation tokens each become an atom,
    then math, then emphasis over the whole line."""
    if not text:
        return []
    parts: _Parts = []
    cursor = 0
    for start, label_end, end in _code_label_links(text):
        _collect_code(text[cursor:start], resolver, chips, parts)
        label: _Parts = []
        _collect_code(text[start + 1 : label_end], None, None, label)
        parts.extend(_link_parts(label, _mask(text[label_end + 2 : end - 1]), resolver, chips))
        cursor = end
    _collect_code(text[cursor:], resolver, chips, parts)
    return _unmask(_styled_parts(_math_atoms(parts)))


def _markers(run: str) -> set[int]:
    """The positions of `run` that pair up as emphasis markers, so are not shown as text."""
    used = set(range(len(run)))
    for start, end, _ in _format_spans(run):
        used.difference_update(range(start, end))
    return used


def read_as_syntax(line: str) -> tuple[set[int], set[int]]:
    """How `_tokenize_inline` reads one line, for `blocks_to_markdown` to know what to escape:
    the positions it takes as syntax, and the positions of `*` and `~` it leaves as text (outside
    code, links and math)."""
    syntax: set[int] = set()
    loose: set[int] = set()
    view = [_ATOM] * len(line)  # what emphasis is matched over; code, links and math stay atoms

    def emphasis(run: str, offset: int, *, own: bool = True) -> None:
        used = _markers(run)
        syntax.update(offset + i for i in used)
        if own:
            loose.update(offset + i for i, c in enumerate(run) if c in "*~" and i not in used)

    def segment(start: int, end: int) -> None:
        """A stretch with no code span: links, typed reference tokens, then math."""
        masked = _mask(line[start:end], pad=_ATOM)
        plain = list(masked)
        links = md_linear.iter_links(masked, web_parens=True)
        for link_start, link_end, label, target in links:
            syntax.add(start + link_start)
            # A `)` within the address: the one closing the link is then not the first, and if
            # it is stored text it has to be escaped.
            if ")" in target:
                syntax.add(start + link_end - 1)
            # A chip's label is the entity's name: a `*` in it is no marker of ours.
            emphasis(label, start + link_start + 1, own=not label.startswith(("#", "@")))
            plain[link_start:link_end] = "\n" * (link_end - link_start)  # math stops at it
        text = "".join(plain)
        syntax.update(start + at for at, _, _ in md_linear.iter_bare_chips(text))
        syntax.update(start + m.start() for m in _BARE_TOKEN_RE.finditer(text))
        for math_start, math_end, _ in _inline_math_spans(text):
            syntax.update((start + math_start, start + math_end - 1))
            plain[math_start:math_end] = "\n" * (math_end - math_start)
        view[start:end] = [_ATOM if c == "\n" else c for c in plain]

    def code_spans(start: int, end: int) -> Iterator[tuple[int, int]]:
        """The code spans of `line[start:end]`, their backticks taken as syntax."""
        for first, last, code in md_linear.iter_code_spans(line[start:end], escapes=True):
            ticks = (last - first - len(code)) // 2
            syntax.update(range(start + first, start + first + ticks))
            syntax.update(range(start + last - ticks, start + last))
            yield start + first, start + last

    def stretch(start: int, end: int) -> None:
        """`_collect_code`'s reading of `line[start:end]`."""
        cursor = start
        for first, last in code_spans(start, end):
            segment(cursor, first)
            cursor = last
        segment(cursor, end)

    cursor = 0
    for start, label_end, end in _code_label_links(line):
        stretch(cursor, start)
        syntax.add(start)
        label = list(line[start + 1 : label_end])
        for first, last in code_spans(start + 1, label_end):
            label[first - start - 1 : last - start - 1] = _ATOM * (last - first)
        words = _mask("".join(label), pad=_ATOM)
        emphasis(words, start + 1, own=not words.startswith(("#", "@")))
        if ")" in _mask(line[label_end + 2 : end - 1]):
            syntax.add(end - 1)
        cursor = end
    stretch(cursor, len(line))
    emphasis("".join(view), 0)
    return syntax, loose


def address_reads_whole(href: str) -> bool:
    """Is `[label](href)` read with all of `href` as its address? A web address takes parentheses
    that pair, with no space among them."""
    target = _mask(href)
    found = next(md_linear.iter_links(f"[a]({target})", web_parens=True), None)
    return found is not None and found[3] == target


def _collect_links(
    text: str,
    resolver: EntityLinkResolver | None,
    chips: EntityChipResolver | None,
    parts: _Parts,
) -> None:
    """A code-free run: its markdown links (`_link_parts`), and the citation tokens between."""
    cursor = 0
    for link_start, link_end, label, target in md_linear.iter_links(text, web_parens=True):
        _collect_citation_tokens(text[cursor:link_start], resolver, chips, parts)
        parts.extend(_link_parts([label], target, resolver, chips))
        cursor = link_end
    _collect_citation_tokens(text[cursor:], resolver, chips, parts)


def _link_parts(
    label: _Parts,
    target: str,
    resolver: EntityLinkResolver | None,
    chips: EntityChipResolver | None,
) -> _Parts:
    """What one markdown link adds to a line. `label` is its parts, text first, and `target` is
    masked. Real URLs always become BlockNote link nodes, and `[prose](task:5)`-style citation
    targets when an entity-link resolver is supplied (create_note / update_note pass one bound to
    the caller's team, so saved notes carry working in-app links). An unresolvable citation target
    degrades to its prose so the note never carries a dead link. A target labelled `@…` or `#…`
    becomes a chip when the chip resolver knows it."""
    words = label[0]
    href = target.translate(_AS_SOURCE)
    # The label as written: an escaped `\\@` is text and mentions nobody.
    chip = chips(href) if chips and words.lstrip().startswith(("@", "#")) else None
    if chip:
        if len(label) == 1 and _is_bare_display_id(words.translate(_AS_TEXT), chip):
            _make_compact(chip)
        return [[chip]]
    if not href.startswith(md_linear.WEB_SCHEMES):
        resolved = resolver(href) if resolver else None
        if not resolved:
            return label  # a non-URL target we can't resolve: keep the prose
        href = resolved[0]  # citation target → in-app link, keeping the model's prose
    return [[_link_node(href, _styled_parts(label))]]


# The forms that name a Genos object or a person, whether or not they resolve. Whole ids only, so
# `[see](note:12 is still open)` and `[chat:gpt-4]` are words the writer typed.
_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_REFERENCE = (
    rf"(?:user|group|task|milestone|project):(?:[0-9]+|{_UUID})"
    r"|note:(?:(?:personal|task):)?[0-9]+"
    rf"|chat:(?:(?:gm|dm|pm|mdm):)?{_UUID}(?::thread:{_UUID})?"
    r"|display:[A-Za-z][A-Za-z0-9_]*-[0-9]+"
    r"|todo:[0-9]{4}-[0-9]{2}-[0-9]{2}:item:[0-9]+"
)
# As a link target, with or without a quoted title; as a bare token.
_REFERENCE_TARGET_RE = re.compile(rf'(?:{_REFERENCE})(?:\s+"[^"]*")?')
_BARE_REFERENCE_RE = re.compile(rf"\[({_REFERENCE})\](?!\()")


def _hide_bare_id(match: re.Match) -> str:
    """`[task:12]` that resolved to nothing reads as `[task]`: never a raw id."""
    return f"[{match[1].partition(':')[0]}]"


def _web_target_end(text: str, start: int) -> int | None:
    """Where the `)` closing a web link's target is, when the target starts at `start`: parentheses
    inside a URL are part of it (`.../Foo_(bar)`). None when it cannot be read whole (a space, such
    as before a title, or an unclosed parenthesis)."""
    depth = 0
    for i in range(start, len(text)):
        char = text[i]
        if char.isspace():
            break
        if char == "(":
            depth += 1
        elif char == ")":
            if not depth:
                return i
            depth -= 1
    return None


def reference_inline(
    text: str, *, resolver: EntityLinkResolver, chips: EntityChipResolver
) -> list[dict[str, Any]]:
    """Inline content for one line in which only references and web links are read (MIP-3506):
    chips, app links and http(s) / mailto links as `markdown_to_blocks` makes them, and every other
    character as typed (emphasis, code, math, headings). A reference that resolves to nothing shows
    its label, never its id. Nothing inside a code span is read."""
    code = [(start, end) for start, end, _ in md_linear.iter_code_spans(text)]
    chars = list(text)
    for start, end in code:
        chars[start:end] = _ATOM * (end - start)
    masked = "".join(chars)  # same offsets; a link cannot start or end inside code

    parts: _Parts = []
    cursor = next_code = 0

    def unlinked(end: int) -> None:
        """`text[cursor:end]`, which holds no markdown link: bare tokens and `#PRJ-1`."""
        nonlocal cursor, next_code
        while cursor < end:
            span = code[next_code] if next_code < len(code) else None
            stop = min(span[0], end) if span else end
            found: _Parts = []
            _collect_citation_tokens(text[cursor:stop], resolver, chips, found)
            parts.extend(
                _BARE_REFERENCE_RE.sub(_hide_bare_id, p) if isinstance(p, str) else p for p in found
            )
            cursor = stop
            if span and stop == span[0] and stop < end:
                parts.append(text[span[0] : span[1]])
                cursor, next_code = span[1], next_code + 1

    for start, end, masked_label, _ in md_linear.iter_links(masked):
        if start < cursor:
            continue  # inside the URL before it
        label_end = start + 1 + len(masked_label)
        opener = masked_label.rfind("[")
        if 0 <= opener < len(masked_label) - 1:
            start += opener + 1  # a `[` left open in the words before the link is theirs
        label, target = text[start + 1 : label_end], text[label_end + 2 : end - 1].strip()
        web = target.startswith(("http://", "https://", "mailto:"))
        if web:
            close = _web_target_end(text, label_end + 2)
            if close is None:
                continue  # read as words, by the `unlinked` that follows
            target, end = text[label_end + 2 : close], close + 1
        unlinked(start)
        chip = chips(target) if label.lstrip().startswith(("@", "#")) else None
        if chip:
            if _is_bare_display_id(label, chip):
                _make_compact(chip)
            parts.append([chip])
        elif web:
            parts.append([_link_node(target, [_text_node(label)])])
        elif _REFERENCE_TARGET_RE.fullmatch(target):
            resolved = resolver(target)
            parts.append([_link_node(resolved[0], [_text_node(label)])] if resolved else label)
        else:
            parts.append(text[start:end])
        cursor = end
        while next_code < len(code) and code[next_code][0] < end:
            next_code += 1  # a code span inside the link
    unlinked(len(text))

    out: list[dict[str, Any]] = []
    run = ""
    for part in parts:
        if isinstance(part, str):
            run += part
            continue
        if run:
            out.append(_text_node(run))
            run = ""
        out.extend(part)
    if run:
        out.append(_text_node(run))
    return out


def _is_bare_display_id(label: str, chip: dict[str, Any]) -> bool:
    """`[#MIP-739](task:12)`: a task chip labelled with its id alone."""
    if chip.get("type") != "hashTask":
        return False
    display_id = str((chip.get("props") or {}).get("displayId") or "")
    return bool(display_id) and label.strip().lstrip("#").strip().lower() == display_id.lower()


def _make_compact(chip: dict[str, Any]) -> None:
    """Mark a task chip compact (MIP-739): it renders as `#MIP-739`, the
    title on hover. Other chip types have no compact form."""
    if chip.get("type") == "hashTask":
        chip.setdefault("props", {})["labelMode"] = "id"


def _collect_citation_tokens(
    text: str,
    resolver: EntityLinkResolver | None,
    chips: EntityChipResolver | None,
    parts: _Parts,
) -> None:
    """A link-free run: bare `[type:id]` tokens and `#PRJ-123` display
    ids become chips when the chip resolver knows them; otherwise a bare
    token becomes a link when a link resolver is supplied (label = the
    entity's display_id/name/title). On a miss the literal text stays."""
    if resolver is None and chips is None:
        parts.append(text)
        return
    found: list[tuple[int, int, list[dict[str, Any]]]] = []
    for chip_start, chip_end, token in md_linear.iter_bare_chips(text) if chips else ():
        chip = chips(token.translate(_AS_SOURCE))
        if chip:
            found.append((chip_start, chip_end, [chip]))
    for m in _DISPLAY_ID_RE.finditer(text) if chips else ():
        chip = chips(f"display:{m.group(1)}")
        if chip:
            # Written as a bare id, so it stays one: a compact chip.
            _make_compact(chip)
            found.append((m.start(), m.end(), [chip]))
    taken = [(s, e) for s, e, _ in found]
    for m in _BARE_TOKEN_RE.finditer(text) if resolver else ():
        if any(s <= m.start() < e for s, e in taken):
            continue
        resolved = resolver(m.group(1).translate(_AS_SOURCE))
        if resolved:
            # The entity's own name — literal, never emphasis-parsed.
            found.append((m.start(), m.end(), [_link_node(resolved[0], [_text_node(resolved[1])])]))
    cursor = 0
    for start, end, nodes in sorted(found, key=lambda f: f[0]):
        if start < cursor:
            continue  # a `#X-1` inside a token already taken
        parts.append(text[cursor:start])
        parts.append(nodes)
        cursor = end
    parts.append(text[cursor:])


def _block(
    block_type: str,
    text: str,
    *,
    level: int | None = None,
    resolver: EntityLinkResolver | None = None,
    chips: EntityChipResolver | None = None,
    extra_props: dict[str, Any] | None = None,
) -> dict[str, Any]:
    props = dict(_BASE_PROPS)
    if level is not None:
        props["level"] = level
    if extra_props:
        props.update(extra_props)
    return {
        "type": block_type,
        "props": props,
        "content": _tokenize_inline(text, resolver, chips),
        "children": [],
    }


def _match_fence(line: str) -> re.Match[str] | None:
    """The fence `line` opens, if any. Backticks closed by as many again on the same line are a
    code span, not a fence ("```a``b```")."""
    fence = _FENCE_RE.match(line)
    if fence and fence[1][0] == "`" and fence[1] in line[len(fence[1]) :]:
        return None
    return fence


def _indent_of(line: str) -> int:
    """Leading-whitespace width, a tab counting as four columns."""
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4
        else:
            break
    return width


def _split_row(line: str) -> list[str]:
    """Cells of one pipe-table row. `\\|` is a literal pipe, not a
    boundary; the optional outer pipes are dropped."""
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    cells = re.split(r"(?<!\\)\|", row)
    return [cell.strip().replace("\\|", "|") for cell in cells]


def _is_table_start(lines: list[str], i: int) -> bool:
    """A header row followed by a `| --- |` separator. Requiring the
    separator keeps prose that merely contains a pipe a paragraph."""
    if i + 1 >= len(lines):
        return False
    header = lines[i].strip()
    sep = lines[i + 1].strip()
    if "|" not in header or "|" not in sep or not _TABLE_SEPARATOR_RE.match(sep):
        return False
    return len(_split_row(header)) == len(_split_row(sep))


def _table_block(
    rows: list[list[str]],
    resolver: EntityLinkResolver | None,
    chips: EntityChipResolver | None,
) -> dict[str, Any]:
    """BlockNote 0.49 table: row 0 is the header (`headerRows: 1`), and
    every row is padded/truncated to the header's width, which is how
    BlockNote's own parser treats a ragged GFM table."""
    width = len(rows[0])
    cell_props = {**_BASE_PROPS, "colspan": 1, "rowspan": 1}
    return {
        "type": "table",
        "props": {"textColor": "default"},
        "content": {
            "type": "tableContent",
            "columnWidths": [None] * width,
            "headerRows": 1,
            "rows": [
                {
                    "cells": [
                        {
                            "type": "tableCell",
                            "props": dict(cell_props),
                            "content": _tokenize_inline(cell, resolver, chips),
                        }
                        for cell in (row + [""] * width)[:width]
                    ]
                }
                for row in rows
            ],
        },
        "children": [],
    }


def _code_block(language: str, source: str) -> dict[str, Any]:
    return {
        "type": "codeBlock",
        "props": {"language": resolve_code_language(language)},
        # Literal: no inline parsing inside code.
        "content": [_text_node(source)] if source else [],
        "children": [],
    }


def _source_block(block_type: str, source: str) -> dict[str, Any]:
    """A `mathBlock` or `diagram`: no props, the source as plain text, the
    shape the editors' packages produce."""
    return {
        "type": block_type,
        "props": {},
        "content": [_text_node(source)] if source.strip() else [],
        "children": [],
    }


def _display_math(lines: list[str], i: int) -> tuple[str, int] | None:
    """`$$ x $$` on one line, or `$$` ... `$$` over several (text may share
    the opening or closing line). Returns the source and the next line
    index, or None when this is not display math or is never closed."""
    first = lines[i].strip()
    if not first.startswith("$$"):
        return None
    rest = first[2:]
    if len(rest.strip()) > 2 and rest.rstrip().endswith("$$"):
        source = rest.rstrip()[:-2].strip()
        return (source, i + 1) if source else None
    body = [rest.strip()] if rest.strip() else []
    for j in range(i + 1, len(lines)):
        line = lines[j].strip()
        if line.endswith("$$"):
            tail = line[:-2].strip()
            if tail:
                body.append(tail)
            return "\n".join(body), j + 1
        body.append(line)
    return None


def _is_ascii_alnum(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _inline_math_spans(text: str) -> list[tuple[int, int, str]]:
    """`(start, end, source)` of each inline math span in one line of text, by the
    rule above. Mirrors `findInlineMath` in genos-frontend `noteMarkdown.ts`, so the
    editor's markdown import and the agent read a body the same way."""
    spans: list[tuple[int, int, str]] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != "$":
            i += 1
            continue
        before = text[i - 1] if i else ""
        after_open = text[i + 1] if i + 1 < n else ""
        if (before and (_is_ascii_alnum(before) or before in "\\$")) or (
            not after_open or after_open.isspace() or after_open == "$"
        ):
            i += 1
            continue
        j = i + 1
        close = -1
        while j < n:
            ch = text[j]
            if ch == "\n":
                break
            if ch == "\\":
                if j + 1 >= n or text[j + 1] == "\n":
                    break
                j += 2
                continue
            if ch == "$":
                last = text[j - 1]
                after = text[j + 1] if j + 1 < n else ""
                if (
                    not last.isspace()
                    and last != "\\"
                    and not _is_ascii_alnum(after)
                    and after != "$"
                ):
                    close = j
                break
            j += 1
        if close < 0:
            i += 1
            continue
        spans.append((i, close + 1, text[i + 1 : close]))
        i = close + 1
    return spans


def _math_atoms(parts: _Parts) -> _Parts:
    """Cut inline math out of the plain-text runs. Done after links, chips and
    code spans are atoms, so a `$` inside one of them is never read as math,
    and the math source (an atom too) is never touched by emphasis."""
    merged: _Parts = []
    for part in parts:
        if isinstance(part, str) and merged and isinstance(merged[-1], str):
            merged[-1] += part
        else:
            merged.append(part)
    out: _Parts = []
    for part in merged:
        if not isinstance(part, str) or "$" not in part:
            out.append(part)
            continue
        cursor = 0
        for start, end, source in _inline_math_spans(part):
            if start > cursor:
                out.append(part[cursor:start])
            source = source.translate(_AS_SOURCE)
            out.append([{"type": "math", "props": {}, "content": source}])
            cursor = end
        if cursor < len(part):
            out.append(part[cursor:])
    return out


def _divider_block() -> dict[str, Any]:
    return {"type": "divider", "props": {}, "children": []}


def _list_item(stripped: str) -> tuple[str, str, dict[str, Any]] | None:
    """(block_type, text, extra_props) when the line is a list item."""
    check = md_linear.match_check(stripped)
    if check:
        mark, text = check
        return "checkListItem", text, {"checked": mark != " "}
    bullet = md_linear.match_bullet(stripped)
    if bullet is not None:
        return "bulletListItem", bullet, {}
    numbered = md_linear.match_numbered(stripped)
    if numbered is not None:
        return "numberedListItem", numbered, {}
    return None


def _without_hard_break(line: str) -> str:
    """A `\\` ending a line of running text is a line break; `\\\\` there is a backslash."""
    backslashes = len(line) - len(line.rstrip("\\"))
    return line[:-1] if backslashes % 2 else line


def _opens_code(line: str) -> bool:
    """Does the line leave a code span open (an odd number of unescaped backticks)?"""
    return (line.count("`") - line.count("\\`")) % 2 == 1


def _keeps_its_line(stripped: str) -> bool:
    """Is this continuation line escaped so as not to open a block? Its writer means a line that
    begins with those characters, so the break before it stays."""
    if not _ESCAPED_START_RE.match(stripped):
        return False
    bare = _ESCAPE_RE.sub(r"\1", stripped)
    return bool(
        md_linear.match_heading(bare)
        or _FENCE_RE.match(bare)
        or _QUOTE_RE.match(bare)
        or _DIVIDER_RE.match(bare)
        or _list_item(bare)
        or bare.startswith("$$")
        or ("|" in bare and _TABLE_SEPARATOR_RE.match(bare))
        # `\\\\• x`: the text `\\• x`.
        or _ESCAPED_BULLET_RE.match(bare)
    )


def _starts_block(stripped: str, lines: list[str], i: int) -> bool:
    """Would this line open a non-paragraph block? (Ends a paragraph.)"""
    return bool(
        md_linear.match_heading(stripped)
        or _match_fence(stripped)
        or (stripped.startswith("$$") and _display_math(lines, i) is not None)
        or _QUOTE_RE.match(stripped)
        or _DIVIDER_RE.match(stripped)
        or _list_item(stripped)
        or _is_table_start(lines, i)
    )


def markdown_to_blocks(
    markdown: str,
    *,
    entity_link_resolver: EntityLinkResolver | None = None,
    entity_chip_resolver: EntityChipResolver | None = None,
    line_breaks: bool = False,
) -> list[dict[str, Any]]:
    """Parse the agent's markdown into BlockNote `PartialBlock`-shaped dicts.

    Handles headings (# … ######, capped at level 3), bullet / numbered /
    check lists nested by indentation, `>` quotes, fenced code blocks,
    pipe tables, `---` dividers and paragraphs, with inline **bold**,
    *italic*, ~~strike~~, `code` and markdown links. Anything
    unrecognised degrades to a plain paragraph rather than being dropped.

    Returns `[]` for empty input (a deliberately title-only note), matching
    the previous `_wrap_blocknote` contract.

    `line_breaks=True` keeps every line of running text as its own paragraph
    instead of joining a paragraph's lines with a space, the markdown rule.
    To-do notes take it (MIP-1334): they were stored one paragraph per line
    before they were markdown, so a plain-text note keeps the look it had.
    """
    text = (markdown or "").strip("\n")
    if not text.strip():
        return []

    resolver = entity_link_resolver
    chips = entity_chip_resolver
    lines = text.split("\n")
    blocks: list[dict[str, Any]] = []
    # Open list items as (marker_indent, block): a deeper-indented item
    # becomes a child of the nearest shallower one.
    list_stack: list[tuple[int, dict[str, Any]]] = []
    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i]
        stripped = raw.strip()

        # Blank line — block boundary (but a list may continue after it).
        if not stripped:
            i += 1
            continue

        # Fenced code block: everything up to the matching fence is
        # literal, including lines that look like headings or lists. An
        # unclosed fence runs to the end, as in CommonMark.
        fence = _match_fence(stripped)
        if fence:
            marker = fence.group(1)
            body: list[str] = []
            fence_indent = _indent_of(raw)
            i += 1
            while i < n:
                closing = lines[i].strip()
                if closing.startswith(marker[0] * len(marker)) and not closing.strip(marker[0]):
                    i += 1
                    break
                line = lines[i]
                # Drop the fence's own indentation from each line, so a
                # fence nested under a list item isn't shifted right.
                body.append(line[min(fence_indent, _indent_of(line)) :])
                i += 1
            list_stack.clear()
            source_block = _SOURCE_BLOCK_FENCES.get(fence.group(2).strip().lower())
            if source_block:
                blocks.append(_source_block(source_block, "\n".join(body)))
            else:
                blocks.append(_code_block(fence.group(2), "\n".join(body)))
            continue

        # `$$` display math, one line or several. No closing `$$` means it
        # was never a block: it falls through to a paragraph.
        display = _display_math(lines, i)
        if display:
            source, i = display
            list_stack.clear()
            blocks.append(_source_block("mathBlock", source))
            continue

        heading = md_linear.match_heading(stripped)
        if heading:
            hashes, heading_text = heading
            level = min(hashes, 3)
            list_stack.clear()
            blocks.append(
                _block("heading", heading_text, level=level, resolver=resolver, chips=chips)
            )
            i += 1
            continue

        # Divider before lists: `- - -` and `* * *` are rules, not bullets.
        if _DIVIDER_RE.match(stripped):
            list_stack.clear()
            blocks.append(_divider_block())
            i += 1
            continue

        if _is_table_start(lines, i):
            rows = [_split_row(lines[i])]
            i += 2  # header + separator
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_row(lines[i]))
                i += 1
            list_stack.clear()
            blocks.append(_table_block(rows, resolver, chips))
            continue

        quote = _QUOTE_RE.match(stripped)
        if quote:
            # Consecutive `>` lines are one quote; lines join with a
            # space, like BlockNote's parser.
            buf = [quote.group(1).strip()]
            i += 1
            while i < n:
                more = _QUOTE_RE.match(lines[i].strip())
                if not more:
                    break
                buf.append(more.group(1).strip())
                i += 1
            list_stack.clear()
            blocks.append(
                _block("quote", " ".join(p for p in buf if p), resolver=resolver, chips=chips)
            )
            continue

        item = _list_item(stripped)
        if item:
            block_type, item_text, extra = item
            indent = _indent_of(raw)
            block = _block(block_type, item_text, resolver=resolver, chips=chips, extra_props=extra)
            while list_stack and indent < list_stack[-1][0] + _MIN_NEST_INDENT:
                list_stack.pop()
            if list_stack:
                list_stack[-1][1]["children"].append(block)
            else:
                blocks.append(block)
            list_stack.append((indent, block))
            i += 1
            continue

        # Paragraph: gather until a blank line or a block-starting line.
        list_stack.clear()
        buf = [_without_hard_break(stripped)]
        in_code = _opens_code(buf[0])
        i += 1
        while i < n and not line_breaks:
            nxt = lines[i].strip()
            if not nxt or _starts_block(nxt, lines, i):
                break
            line = _without_hard_break(nxt)
            # Inside a code span the break is the span's own, which reads it as a space.
            buf.append(("\n" if not in_code and _keeps_its_line(nxt) else " ") + line)
            in_code ^= _opens_code(line)
            i += 1
        blocks.append(_block("paragraph", "".join(buf), resolver=resolver, chips=chips))

    return blocks


def todo_notes_blocks(
    markdown: str, *, entity_chip_resolver: EntityChipResolver | None = None
) -> list[dict[str, Any]] | None:
    """A to-do's notes written by a tool, shaped like notes the editor saved
    (MIP-1334). The notes editor is BlockNote on the shared schema, so the
    same markdown as a task body: links, lists, checklists, code, tables and
    `@`/`#` chips. Two differences from `task_body_blocks`: each line of
    running text stays its own paragraph (`line_breaks`), as the plain-text
    notes always did, and empty input is None, which is what "no notes" is
    on `ToDoItem.notes`.

    A chip is display only here: to-dos notify nobody (no mention extraction
    on this surface), so a `@` in a note shows the person and pings no one.
    """
    blocks = markdown_to_blocks(
        (markdown or "").strip(), entity_chip_resolver=entity_chip_resolver, line_breaks=True
    )
    if not blocks:
        return None
    for block in blocks:
        block.setdefault("id", str(uuid.uuid4()))
    return blocks + [{"id": str(uuid.uuid4()), **_block("paragraph", "")}]


def task_body_blocks(
    markdown: str, *, entity_chip_resolver: EntityChipResolver | None = None
) -> list[dict[str, Any]]:
    """A task body written by a tool, shaped like one the editor saved.

    Every tool that writes `TaskMaster.content` goes through this, so the
    same text produces the same document whichever tool wrote it.
    `create_task` used to keep its own copy that split on newlines, which
    stored `###` and `- ` as literal text (MIP-691) while `update_task`
    parsed the same input as markdown.

    On top of `markdown_to_blocks` it adds the two things a user-typed body
    always has: a stable `id` on every top-level block, and the trailing
    blank paragraph the editor keeps as its last line. Empty input stays
    `[]` (a title-only task).

    `entity_chip_resolver` turns `@`/`#` tokens into chips (MIP-708). Task
    bodies get no link resolver: a token the chip resolver misses stays
    literal, so a body only ever links to what its writer could read.
    """
    blocks = markdown_to_blocks((markdown or "").strip(), entity_chip_resolver=entity_chip_resolver)
    if not blocks:
        return []
    for block in blocks:
        block.setdefault("id", str(uuid.uuid4()))
    return blocks + [{"id": str(uuid.uuid4()), **_block("paragraph", "")}]
