"""Which of an HTML page's text a person cannot see, as far as its own markup says (MIP-2694).

An HTML note's readable text is what agents read and search indexes, so text hidden on the page is a
place to plant instructions. `HiddenText` follows the parser's tags and says whether the text at
this point is hidden by an element's OWN markup:

* inline `style`: `display:none`, `content-visibility:hidden`, `visibility:hidden|collapse`,
  `font-size:0`, `opacity:0`;
* the `hidden` attribute (not `until-found`);
* inside SVG, the `display`, `visibility`, `font-size` and `opacity` attributes.

This is NOT a boundary. A rule in a <style> block or set by a script, off-screen or clipped boxes,
text in the background's colour, tiny non-zero sizes, the `font` shorthand, `calc()` and CSS escapes
are not seen: catching them needs a browser. The page itself is never changed.
"""

from __future__ import annotations

import re
from collections import Counter

# "0", "0px", ".0em", "0%". No nested quantifiers: linear.
_ZERO_RE = re.compile(r"[+-]?(?:0+(?:\.0*)?|\.0+)(?:[a-z]+|%)?")
# A size that does not depend on the parent's, so it shows again inside `font-size:0`.
_ABSOLUTE_SIZE_RE = re.compile(
    r"\+?(?:\d+(?:\.\d*)?|\.\d+)(?:px|pt|pc|rem|cm|mm|in|q|vw|vh|vmin|vmax)"
    r"|(?:xx?-)?(?:small|large)|xxx-large|medium"
)
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
     "source", "track", "wbr"}
)  # fmt: skip
_CLOSES_P = frozenset(
    {"address", "article", "aside", "blockquote", "details", "div", "dl", "fieldset", "figcaption",
     "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "main", "menu",
     "nav", "ol", "p", "pre", "section", "table", "ul"}
)  # fmt: skip
# new tag -> the open tags it ends without an end tag (HTML's optional end tags).
_IMPLIED_END = {
    "li": frozenset({"li", "p"}),
    "dt": frozenset({"dt", "dd", "p"}),
    "dd": frozenset({"dt", "dd", "p"}),
    "tr": frozenset({"tr", "td", "th", "p"}),
    "td": frozenset({"td", "th", "p"}),
    "th": frozenset({"td", "th", "p"}),
    "tbody": frozenset({"thead", "tbody", "tr", "td", "th", "p"}),
    "tfoot": frozenset({"thead", "tbody", "tr", "td", "th", "p"}),
    "option": frozenset({"option"}),
}
_NOTHING_HIDDEN = (False, False, False)


def _declarations(style: str) -> dict[str, str]:
    """`property -> value` of an inline style, as CSS picks them: the last one wins unless an
    earlier one is `!important`."""
    # Comments out first, with `find` (a regex is quadratic on many unclosed "/*").
    kept: list[str] = []
    position = 0
    while True:
        start = style.find("/*", position)
        if start < 0:
            kept.append(style[position:])
            break
        kept.append(style[position:start])
        end = style.find("*/", start + 2)
        if end < 0:
            break
        position = end + 2
    found: dict[str, str] = {}
    important: set[str] = set()
    for declaration in " ".join(kept).lower().split(";"):
        name, colon, value = declaration.partition(":")
        name = name.strip()
        if not colon:
            continue
        value, bang, flag = value.partition("!")
        is_important = bool(bang) and flag.strip() == "important"
        if name in important and not is_important:
            continue
        if is_important:
            important.add(name)
        found[name] = value.strip()
    return found


class HiddenText:
    """The open elements and what each one hides. Linear in the page, however it is nested."""

    def __init__(self) -> None:
        # (tag, (gone for good, visibility hidden, font size zero))
        self._open: list[tuple[str, tuple[bool, bool, bool]]] = []
        self._names: Counter[str] = Counter()

    @property
    def hidden(self) -> bool:
        return bool(self._open) and any(self._open[-1][1])

    def _pop(self) -> str:
        tag = self._open.pop()[0]
        self._names[tag] -= 1
        return tag

    def start(self, tag: str, attrs: dict[str, str]) -> bool:
        """An element opens. Returns whether it (and so what it says about itself) is hidden."""
        implied = _IMPLIED_END.get(tag)
        while self._open and (
            (implied and self._open[-1][0] in implied)
            or (tag in _CLOSES_P and self._open[-1][0] == "p")
        ):
            self._pop()
        if tag == "body":
            self.end("head")
        gone, invisible, zero_size = self._open[-1][1] if self._open else _NOTHING_HIDDEN
        # A page that fades its whole document in by script must keep its text.
        if tag not in ("html", "body"):
            svg = tag == "svg" or self._names["svg"] > 0
            style = {}
            if svg:
                for name in ("display", "visibility", "font-size", "opacity"):
                    if name in attrs:
                        style[name] = attrs[name].strip().lower()
            style.update(_declarations(attrs.get("style", "")))
            display = style.get("display", "")
            if (
                display == "none"
                or style.get("content-visibility") == "hidden"
                or _ZERO_RE.fullmatch(style.get("opacity", ""))
                or ("hidden" in attrs and attrs["hidden"].lower() != "until-found" and not display)
            ):
                gone = True
            visibility = style.get("visibility")
            if visibility in ("hidden", "collapse"):
                invisible = True
            elif visibility == "visible":
                invisible = False
            size = style.get("font-size", "")
            if _ZERO_RE.fullmatch(size):
                zero_size = True
            elif _ABSOLUTE_SIZE_RE.fullmatch(size):
                zero_size = False
        if tag not in _VOID:
            self._open.append((tag, (gone, invisible, zero_size)))
            self._names[tag] += 1
        return gone or invisible or zero_size

    def self_closed(self, tag: str) -> None:
        """`<tag .../>` closes itself only in SVG; elsewhere a browser leaves it open."""
        if tag not in _VOID and self._names["svg"] > 0:
            self.end(tag)

    def end(self, tag: str) -> None:
        """An end tag closes its element and whatever was left open inside it; a stray one, nothing."""
        if self._names[tag] > 0:
            while self._pop() != tag:
                pass
