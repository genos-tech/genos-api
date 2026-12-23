"""Task ids named in a pull request's title and description (MIP-2055).

A branch name is not the only way a PR can say which task it belongs to. As on GitHub issues:

  * `Closes MIP-123` (also `Close`, `Closed`, `Fix`, `Fixes`, `Fixed`, `Resolve`, `Resolves`,
    `Resolved`) links the task and closes it on merge, by the rule a branch id follows;
  * `Part of MIP-123` links the task and NEVER closes it. A statement that this is the "last part
    of" or "final part of" a task ("Second and last part of MIP-123.") says the opposite, so it is
    not read as this, or as any keyword; inside any other sentence the words are still `Part of`.

The text is GitHub's and attacker-controlled, so this module only extracts display-id strings. It
touches no database: `github_views` looks them up inside the registrar's teams (the tenant boundary),
so an id the repo's teams cannot see matches nothing.

Rules, kept small on purpose:
  * a keyword must be followed by an id (an optional colon in between); a list of ids joined by `,`,
    `and` or `&` all take the keyword ("Closes MIP-1, MIP-2 and MIP-3");
  * an id written as a markdown link, `[MIP-1](url)` or `[#MIP-1](url)`, reads as the bare id;
  * case does not matter, and the display id is returned upper-case;
  * code (fenced or inline) and HTML comments are ignored, so a PR template's
    `<!-- Closes MIP-n -->` hint and a quoted example do nothing;
  * an id named with both phrases is `part_of`: the safe reading, the task is not closed early;
  * bounded: only the first `MAX_TEXT_CHARS` of the body are read and at most `MAX_IDS` ids kept.
"""

from __future__ import annotations

import re

CLOSES = "closes"
PART_OF = "part_of"

MAX_TEXT_CHARS = 65_536
MAX_IDS = 20

_ID = r"[A-Za-z][A-Za-z0-9]{0,15}-[0-9]{1,10}"
# "last"/"final" is matched as an optional prefix of "part of": a lookbehind cannot take `\s+`.
_KEYWORD = (
    r"(?P<kw>clos(?:e[sd]?)|fix(?:e[sd])?|resolv(?:e[sd]?)|(?:(?P<last>last|final)\s+)?part\s+of)"
)
_REF_RE = re.compile(
    rf"(?<![A-Za-z0-9]){_KEYWORD}\s*:?\s+(?P<ids>{_ID}(?:\s*(?:,|&|\band\b)\s*{_ID})*)(?![A-Za-z0-9-])",
    re.IGNORECASE,
)
_ID_RE = re.compile(_ID)
_FENCE_RE = re.compile(r"(```|~~~).*?(\1|\Z)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
# "Last part of" is dropped only when it is plainly a statement of its own, because a word on either
# side can turn it round ("not really the last part of", "the last part of MIP-1 follows"). Anything
# else stays `Part of`: a task left open is the cheaper mistake.
_AND = r"(?:(?:second|third|fourth|fifth)\s+and\s+)?"
_STATEMENT_START_RE = re.compile(
    r"(?:(?:\A|\n[ \t\r]*\n|[.!]\s)\s*"
    r"(?:(?:this|that|it)(?:\s+(?:pr|pull\s+request))?(?:\s+is|['’]s)\s+)?(?:the\s+)?"
    rf"|[(,—]\s*){_AND}\Z",
    re.IGNORECASE,
)
# The first character after the ids that is not a blank decides whether the statement ends there.
_NOT_BLANK_RE = re.compile(r"[^ \t]")
_STATEMENT_START_WINDOW = 80
# A link whose whole label is an id (MIP-3014). The url may hold no space or bracket, so a match
# attempt stops at the next `(` and the scan stays linear on any text.
_LINKED_ID_RE = re.compile(rf"\[#?({_ID})\]\([^()\s]*\)")


def _strip_html_comments(text: str) -> str:
    """Replace each `<!-- ... -->` with a space; an unterminated `<!--` is left as it is.

    A linear scan with `str.find`, not a lazy regex: a body of many `<!--` and no `-->` made the regex
    quadratic (CodeQL py/polynomial-redos)."""
    out: list[str] = []
    pos = 0
    while True:
        start = text.find("<!--", pos)
        if start < 0:
            break
        end = text.find("-->", start + 4)
        if end < 0:
            break
        out.append(text[pos:start])
        out.append(" ")
        pos = end + 3
    out.append(text[pos:])
    return "".join(out)


def _strip_ignored(text: str) -> str:
    text = _strip_html_comments(text)
    text = _FENCE_RE.sub(" ", text)
    return _INLINE_CODE_RE.sub(" ", text)


def _says_it_is_the_last(text: str, match: re.Match) -> bool:
    window = max(0, match.start() - _STATEMENT_START_WINDOW)
    if not _STATEMENT_START_RE.search(text, window, match.start()):
        return False
    after = _NOT_BLANK_RE.search(text, match.end())
    return after is None or after.group() in "\r\n.!;)"


def parse_pr_references(title: str | None, body: str | None) -> dict[str, str]:
    """`{DISPLAY_ID: "closes" | "part_of"}` for every task the PR's title and description name."""
    text = _strip_ignored(f"{(title or '')[:1000]}\n\n{(body or '')[:MAX_TEXT_CHARS]}")
    # After the code is gone, so a quoted example stays ignored.
    text = _LINKED_ID_RE.sub(r"\1", text)
    found: dict[str, str] = {}
    for match in _REF_RE.finditer(text):
        if match.group("last") and _says_it_is_the_last(text, match):
            continue
        rule = PART_OF if match.group("kw").lower().endswith("of") else CLOSES
        for display_id in _ID_RE.findall(match.group("ids")):
            key = display_id.upper()
            if found.get(key) == PART_OF:
                continue
            if key not in found and len(found) >= MAX_IDS:
                continue
            found[key] = rule if rule == PART_OF else found.get(key, CLOSES)
    return found
