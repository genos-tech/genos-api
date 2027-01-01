"""The hand-off in a task comment, found by fixed rules (MIP-4215). No database, no model.

People and AI apps write the five points of a hand-off (why it waits, who acts, what they do, when,
what happens next) in a few shapes: labelled list items, numbered bold labels inside a paragraph,
headings, in English or Japanese. A label counts only where it reads as a label: at the start of a
line, in bold, or alone in a heading. The word "who" in a sentence is never one. Nothing is
inferred: a point nobody labelled is missing.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date

SLOTS = ("why", "who", "what", "when", "next")

#: Label words, lower case, by the points they fill.
_LABELS: dict[tuple[str, ...], tuple[str, ...]] = {
    ("why",): (
        "why",
        "why it waits",
        "why it still waits",
        "why this waits",
        "why it is blocked",
        "still waits for",
        "still waiting for",
        "waits for",
        "waiting for",
        "still open",
        "still open here",
        "what is missing",
        "理由",
        "待っている理由",
        "待ち理由",
        "なぜ待つか",
    ),
    ("who",): ("who", "who acts", "who must act", "owner", "誰が", "担当", "担当者"),
    ("who", "what"): ("who and what", "who does what", "誰が何を"),
    ("what",): (
        "what",
        "what to do",
        "what exactly",
        "what exactly they do",
        "what they do",
        "what is needed",
        "still to do",
        "still to do before this closes",
        "何を",
        "やること",
    ),
    ("when",): (
        "when",
        "by when",
        "check again",
        "check on",
        "next check",
        "いつ",
        "いつまで",
        "いつまでに",
        "期限",
        "確認日",
        "次の確認",
        "再確認",
    ),
    ("next",): (
        "next",
        "next step",
        "next steps",
        "what happens next",
        "次",
        "次に",
        "次のステップ",
        "この後",
    ),
}
_SLOTS_OF = {word: slots for slots, words in _LABELS.items() for word in words}
_WORDS = "|".join(re.escape(w) for w in sorted(_SLOTS_OF, key=len, reverse=True))

_CHECK_WORDS = ("check again", "check on", "next check", "次の確認", "確認日", "再確認")
_NUMBER = r"(?:\d{1,2}[.)][ \t]*)?"
_BULLET = r"(?:[-*+•][ \t]+)?"
_LINE = r"^[ \t]*(?:>[ \t]*)?" + _BULLET + r"(?:#{1,6}[ \t]*)?" + _NUMBER
_PATTERNS = (
    # **Who:**  **2. Who.**  **When**:
    re.compile(
        rf"(?:(?<=\n)[ \t]*{_BULLET}{_NUMBER}|^{_BULLET}{_NUMBER})?"
        rf"\*\*[ \t]*{_NUMBER}(?P<word>{_WORDS})[ \t]*(?:[:.?。][ \t]*\*\*[ \t]*:?|\*\*[ \t]*:)",
        re.IGNORECASE,
    ),
    # - Who: ...
    re.compile(rf"{_LINE}(?P<word>{_WORDS})[ \t]*:(?!//)", re.IGNORECASE | re.MULTILINE),
    # ## Why it waits
    re.compile(
        rf"^[ \t]*#{{1,6}}[ \t]*{_NUMBER}(?:\*\*)?(?P<word>{_WORDS})(?:\*\*)?[ \t]*[.?]?[ \t]*$",
        re.IGNORECASE | re.MULTILINE,
    ),
)
# "... Who: Ken. When: Friday." only in a comment that already has a real label.
_INLINE = re.compile(rf"(?<=[.。!?] )(?P<word>{_WORDS})[ \t]*:(?!//)", re.IGNORECASE)
# Any other bold or heading label ends the value before it ("**Checked:**", "**Deployed**:").
_OTHER_LABEL = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?\*\*(?:[^*\n]{1,60}[:.]\*\*|[^*\n]{1,60}\*\*[ \t]*:)"
    r"|^[ \t]*#{1,6}[ \t]+\S",
    re.MULTILINE,
)
_ITEM = re.compile(r"^([ \t]*)(?:[-*+•]|\d{1,2}[.)])[ \t]", re.MULTILINE)
# Somebody else's words and code are not this comment's hand-off.
_NOT_SAID = re.compile(
    r"^[ \t]*```.*?(?:^[ \t]*```[ \t]*$|\Z)|^[ \t]*>[^\n]*", re.MULTILINE | re.DOTALL
)
#: A comment is read this far: nobody's hand-off is longer, and the rules stay fast on any text.
MAX_CHARS = 20_000
_LIST_LINE = re.compile(r"^(?:[-*+•]|\d{1,2}[.)])[ \t]|^[ \t]+")
_LINK = re.compile(r"\[((?:[^\[\]\\]|\\.){0,300})\]\([^()\s]{0,600}\)")
_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>~|])")
_STATUS_PREFIX = re.compile(r"^\s*Status:[ \t]*[\w ]{1,40}?(?:→|->)[ \t]*[\w ]{1,40}?:[ \t]*")
_STATUS_LINE = re.compile(r"^\s*Status:[ \t]*[\w ]{1,40}?(?:→|->)")


def plain(markdown: str) -> str:
    """A comment as the rules read it: full-width forms folded, links reduced to their words."""
    text = unicodedata.normalize("NFKC", (markdown or "")[:MAX_CHARS]).replace("\r\n", "\n")
    text = _LINK.sub(lambda m: m.group(1), text)
    return _ESCAPE.sub(r"\1", text)


def is_status_comment(text: str) -> bool:
    """The comment a status change with a reason posts: "Status: WIP → Pending: ..."."""
    return bool(_STATUS_LINE.match(text or ""))


def status_reason(text: str) -> str:
    return one_line(_STATUS_PREFIX.sub("", text or ""))


def one_line(value: str) -> str:
    value = re.sub(r"\*\*|__|^#{1,6}[ \t]*", "", value, flags=re.MULTILINE)
    return " ".join(value.split())


def _cut_paragraphs(value: str) -> str:
    """A value ends at a blank line once it has said something, unless a list follows."""
    parts = re.split(r"\n[ \t]*\n", value.strip("\n"))
    kept = [parts[0]]
    for part in parts[1:]:
        if kept[-1].strip() and not _LIST_LINE.match(part):
            break
        kept.append(part)
    return "\n".join(kept)


def parse(text: str) -> dict[str, str]:
    """`{point: words}` for the points `text` (already `plain`) labels, or {} when it is not a
    hand-off: "who" and one of why, when and next, or three points with "next" among them (a bug
    report's what, when and why are not one). Quoted lines and code are left out. A "who and what"
    label fills `who`, and `what` with "" (said in `who`)."""
    text = _NOT_SAID.sub("", _STATUS_PREFIX.sub("", text))
    found: list[tuple[int, int, str]] = []
    for pattern in _PATTERNS:
        found += [(m.start(), m.end(), m.group("word").lower()) for m in pattern.finditer(text)]
    if not found:
        return {}
    found += [(m.start(), m.end(), m.group("word").lower()) for m in _INLINE.finditer(text)]
    labels: list[tuple[int, int, str]] = []
    for start, end, word in sorted(found, key=lambda f: (f[0], -f[1])):
        if not labels or start >= labels[-1][1]:
            labels.append((start, end, word))
    ends = sorted([m.start() for m in _OTHER_LABEL.finditer(text)] + [s for s, _e, _w in labels])

    slots: dict[str, str] = {}
    for start, end, word in labels:
        stop = next((s for s in ends if s >= end), len(text))
        # A label on a list line ends at the next item that is not under it.
        if item := _ITEM.match(text, text.rfind("\n", 0, end) + 1):
            stop = next(
                (
                    m.start()
                    for m in _ITEM.finditer(text, end, stop)
                    if len(m.group(1)) <= len(item.group(1))
                ),
                stop,
            )
        value = one_line(_cut_paragraphs(text[end:stop]))
        # A trailing list mark belongs to the next label's line.
        value = re.sub(r"(?:^|\s)(?:[-*+•]|\d{1,2}[.)])$", "", value).strip()
        if not value:
            continue
        if word in _CHECK_WORDS:
            value = f"{word} {value}"
        first, *also = _SLOTS_OF[word]
        slots[first] = f"{slots[first]}; {value}" if slots.get(first) else value
        for slot in also:
            slots.setdefault(slot, "")
    if ("who" in slots and slots.keys() & {"why", "when", "next"}) or (
        "next" in slots and len(slots) >= 3
    ):
        return slots
    return {}


_MONTHS = {
    name: number
    for number, name in enumerate(
        "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1
    )
}
_MONTH = r"(?P<{0}>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DATE = re.compile(
    r"(?<!\d)(?P<y>20\d\d)(?:-|/|年)(?P<m>\d{1,2})(?:-|/|月)(?P<d>\d{1,2})(?!\d)日?"
    rf"|(?<!\d)(?P<d2>\d{{1,2}}) {_MONTH.format('m2')} (?P<y2>20\d\d)"
    rf"|\b{_MONTH.format('m3')} (?P<d3>\d{{1,2}}),? (?P<y3>20\d\d)",
    re.IGNORECASE,
)
_CHECK_BEFORE = re.compile(
    r"(?:(?<!last )check(?: again)?(?: on| by)?|next check|次の確認|確認日|再確認)[\s:]*$",
    re.IGNORECASE,
)
_CHECK_AFTER = re.compile(r"^\s*(?:\([^)]*\)\s*)?(?:に|まで(?:に)?)?\s*(?:再)?確認")
# A date of something that happened, never one to wait for.
_PAST_BEFORE = re.compile(
    r"(?:since|last check(?:ed)?|checked(?: on)?|from|前回)[\s:]*$", re.IGNORECASE
)


def _dates(text: str) -> list[tuple[date, bool]]:
    """`(date, named as the check date)` for each whole date in `text` that looks ahead. A date with
    no year is not judged."""
    found = []
    for m in _DATE.finditer(text):
        year = m["y"] or m["y2"] or m["y3"]
        month = m["m"] or _MONTHS[(m["m2"] or m["m3"]).lower()]
        day = m["d"] or m["d2"] or m["d3"]
        try:
            value = date(int(year), int(month), int(day))
        except ValueError:
            continue
        before = text[max(0, m.start() - 30) : m.start()]
        if _PAST_BEFORE.search(before):
            continue
        is_check = bool(
            _CHECK_BEFORE.search(before) or _CHECK_AFTER.match(text[m.end() : m.end() + 30])
        )
        found.append((value, is_check))
    return found


@dataclass(frozen=True)
class CheckDate:
    on: date
    #: The text called it the date to check again; otherwise it is the latest date under "when".
    named: bool


def check_date(slots: dict[str, str]) -> CheckDate | None:
    """The date the hand-off says to look again: the last one called a check date, else the latest
    date under "when"."""
    dates = _dates(slots.get("when", ""))
    if named := [d for d, is_check in dates if is_check]:
        return CheckDate(named[-1], True)
    return CheckDate(max(d for d, _c in dates), False) if dates else None
