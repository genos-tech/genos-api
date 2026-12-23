"""Whether a sent message says what its draft said (MIP-3520).

"The same" is what the person reads: the words line by line, list marks, where each link goes and
who is mentioned. Block ids, colours, text styles, blank lines and runs of spaces are not compared,
so what the editor adds or rearranges on the way through is not a change.

A block or inline node a draft cannot hold (an image, a table, an item chip) matches nothing.
"""

from __future__ import annotations

import re
import unicodedata
from itertools import groupby
from typing import Any

_BLOCKS = frozenset({"paragraph", "bulletListItem", "numberedListItem", "checkListItem"})
_SPACES = re.compile(r"[^\S\n]+")


class _Unknown(Exception):
    pass


def same_words(draft_body: Any, sent_body: Any) -> bool:
    """True when both bodies read the same. False whenever either cannot be read."""
    try:
        return _lines(draft_body, 0) == _lines(sent_body, 0)
    except (_Unknown, AttributeError, TypeError, KeyError, RecursionError):
        return False


def _lines(blocks: Any, depth: int) -> list[tuple]:
    if not isinstance(blocks, list):
        raise _Unknown
    out: list[tuple] = []
    for block in blocks:
        kind = block["type"]
        if kind not in _BLOCKS:
            raise _Unknown
        props = block.get("props") or {}
        mark = None
        if kind != "paragraph":
            mark = (kind, bool(props.get("checked")), props.get("start"))
        for segments in _split(block.get("content")):
            out.append((depth, mark, segments))
            mark = None
        if mark is not None:  # an empty list item still shows its mark
            out.append((depth, mark, ()))
        out.extend(_lines(block.get("children") or [], depth + 1))
    return out


def _split(content: Any) -> list[tuple]:
    """A block's inline content as its non-empty lines, each a tuple of text, links and people."""
    if content is None:
        content = []
    elif isinstance(content, str):
        content = [{"type": "text", "text": content}]
    lines: list[list] = [[]]

    def text(value: str) -> None:
        for i, part in enumerate(value.split("\n")):
            if i:
                lines.append([])
            if part:
                lines[-1].append(part)

    for node in content:
        kind = node["type"]
        if kind == "text":
            text(node["text"])
        elif kind == "link":
            href, label = node["href"], _label(node.get("content"))
            if _is_the_address(href, label):
                text(label)
            else:
                lines[-1].append(("link", href, _clean(label)))
        elif kind == "mention":
            props = node["props"]
            lines[-1].append(("mention", str(props["userId"]), str(props.get("userName"))))
        else:
            raise _Unknown
    return [line for line in (_trim(line) for line in lines) if line]


def _label(content: Any) -> str:
    if isinstance(content, str):
        return content
    if any(part["type"] != "text" for part in content or []):
        raise _Unknown
    return "".join(part["text"] for part in content or [])


def _is_the_address(href: str, label: str) -> bool:
    """A link that only makes its own words clickable, as the editor does to a typed address."""
    return href in (label, f"mailto:{label}", f"http://{label}", f"https://{label}")


def _clean(text: str) -> str:
    return _SPACES.sub(" ", unicodedata.normalize("NFC", text))


def _trim(line: list) -> tuple:
    """The line with its runs of text joined (once, however many there are) and its ends cut."""
    parts: list = []
    for is_text, run in groupby(line, key=lambda p: isinstance(p, str)):
        parts.extend([_clean("".join(run))] if is_text else run)
    if parts and isinstance(parts[0], str):
        parts[0] = parts[0].lstrip()
    if parts and isinstance(parts[-1], str):
        parts[-1] = parts[-1].rstrip()
    return tuple(p for p in parts if p != "")
