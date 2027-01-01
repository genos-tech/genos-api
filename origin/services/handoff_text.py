"""The hand-off in a task comment, found by fixed rules (MIP-4215). No database, no model.

People and AI apps write the five points of a hand-off (why it waits, who acts, what they do, when,
what happens next) in a few shapes: labelled list items, numbered bold labels inside a paragraph,
headings, in English or Japanese. A label may carry a qualifier ("Who, now:", "When (proposed):"),
and the one who acts may be the label itself ("**Master session:** ..."). A label counts only where
it reads as a label: at the start of a line, in bold, or alone in a heading. The word "who" in a
sentence is never one. Nothing is inferred: a point nobody labelled is missing.

A comment that opens with "Hand-off" as a title (bold, a heading, dated or alone on its line) is a
hand-off whatever its labels: its writer said so, and it replaces the older ones.

No pattern may put two runs of spaces side by side: a comment full of spaces would then take
minutes to read.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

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
        "why it stays open",
        "why it is still open",
        "why it stays pending",
        "why it is still pending",
        "why it is pending",
        "why pending",
        "why blocked",
        "理由",
        "待っている理由",
        "待ち理由",
        "なぜ待つか",
    ),
    ("who",): ("who", "who acts", "who must act", "who does it", "owner", "誰が", "担当", "担当者"),
    ("who", "what"): ("who and what", "who does what", "誰が何を"),
    ("what",): (
        "what",
        "what to do",
        "what exactly",
        "what exactly they do",
        "what they do",
        "what you do",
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
        "next date",
        "check",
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
        "then",
        "closes it",
        "closes when",
        "what closes it",
        "it closes when",
        "done when",
        "次",
        "次に",
        "次のステップ",
        "この後",
    ),
}
_SLOTS_OF = {word: slots for slots, words in _LABELS.items() for word in words}
_WORDS = "|".join(re.escape(w) for w in sorted(_SLOTS_OF, key=len, reverse=True))

_CHECK_WORDS = (
    "check",
    "check again",
    "check on",
    "next check",
    "next date",
    "次の確認",
    "確認日",
    "再確認",
)
# "Check: the totals match" is an instruction: these label a date only when one follows.
_DATE_ONLY_WORDS = ("check",)
_NUMBER = r"(?:\d{1,2}[.)][ \t]*)?"
_BULLET = r"(?:[-*+•][ \t]+)?"
_LINE = r"^[ \t]*(?:>[ \t]*)?" + _BULLET + r"(?:#{1,6}[ \t]*)?" + _NUMBER
# "Who, now:", "When (proposed):", "Who, at the release: Ken."
_PAREN = r"[ \t]*\([^()\n]{1,60}\)"
_QUALIFIER = rf"(?P<qual>{_PAREN}|,[ \t]{{0,3}}[^:\n*.() \t](?:[^:\n*.()]{{0,58}}[^:\n*.() \t])?)?"
# On a line that is not bold, "Next, I ran the suite: ..." is a sentence.
_PLAIN_QUALIFIER = rf"(?P<qual>{_PAREN}|,[ \t]{{0,3}}(?:for now|now|first|today|then|later))?"
# What closes a bold label: "**Who:**", "**Who**:", or a bold run that goes on ("**Who: Sam.**").
_BOLD_END = r"[ \t]*(?:[:.?。][ \t]*\*\*[ \t]*:?|\*\*[ \t]*:|:(?=[ \t]))"
_PATTERNS = (
    # **Who:**  **2. Who.**  **When**:
    re.compile(
        rf"(?:(?<=\n)[ \t]*{_BULLET}{_NUMBER}|^{_BULLET}{_NUMBER})?"
        rf"\*\*[ \t]*{_NUMBER}(?P<word>{_WORDS}){_QUALIFIER}{_BOLD_END}",
        re.IGNORECASE,
    ),
    # - Who: ...
    re.compile(
        rf"{_LINE}(?P<word>{_WORDS}){_PLAIN_QUALIFIER}[ \t]*:(?!//)",
        re.IGNORECASE | re.MULTILINE,
    ),
    # ## Why it waits
    re.compile(
        rf"^[ \t]*#{{1,6}}[ \t]*{_NUMBER}(?:\*\*)?(?P<word>{_WORDS})(?:\*\*)?(?:[ \t]*[.?])?[ \t]*$",
        re.IGNORECASE | re.MULTILINE,
    ),
    # **Why it stays open**, alone on its line
    re.compile(
        rf"^[ \t]*\*\*[ \t]*{_NUMBER}(?P<word>{_WORDS})(?:[ \t]*[.?])?[ \t]*\*\*[ \t]*$",
        re.IGNORECASE | re.MULTILINE,
    ),
)


@lru_cache(maxsize=16)
def _actor_pattern(names: tuple[str, ...]) -> re.Pattern:
    """A label that is the one who acts: "**Master session:** merge it", "**@Sam:** try it", or a
    member's name. Only in bold, at the start of a line or list item."""
    people = {n for n in names if len(n) > 1 and n.lower() not in _SLOTS_OF}
    # A mention reads as "@" and the name, which may be two words.
    named = [rf"@?{re.escape(n)}" for n in sorted(people, key=len, reverse=True)]
    actors = "|".join([r"master session", *named, r"@[\w.\-]{1,40}"])
    return re.compile(
        rf"^[ \t]*{_BULLET}{_NUMBER}\*\*[ \t]*{_NUMBER}"
        rf"(?P<word>(?:then[ \t,]+)?(?:the[ \t]+)?(?:{actors})(?:さん|さま|様|氏)?(?!\w)){_QUALIFIER}"
        r"[ \t]*(?::[ \t]*\*\*|\*\*[ \t]*:|:(?=[ \t]))",
        re.IGNORECASE | re.MULTILINE,
    )


# The first words of a comment that calls itself a hand-off. Plain words must be dated or stand
# alone on their line: "Hand-off: the PR merged" and "Hand-off (above) still stands" are remarks.
_HANDOFF = (
    r"(?:(?:new|newer|updated|final|full|corrected)[ \t]+)?"
    r"(?:hand[- ]?(?:off|over)|引き継ぎ|引継ぎ)(?:[ \t]+(?:update|comment|note))?"
    r"(?:[ \t]+(?:for|to)[ \t]+@?[\w.\-]{1,40}(?:[ \t]+[\w\-]{1,40})?)?"
)
_TITLE = re.compile(
    rf"\s*(?:(?:#{{1,6}}[ \t]*(?:\*\*[ \t]*)?|\*\*[ \t]*){_HANDOFF}"
    r"[ \t]*(?=[,:(.。—–\d]|-[ \t]|\*\*|\n|$)"
    rf"|{_HANDOFF}[ \t]*(?:[,(:—–-][ \t]*)?(?=20\d\d-)"
    rf"|{_HANDOFF}[ \t]*(?:[.:。][ \t]*)?(?=\n|$))",
    re.IGNORECASE,
)
# "... Who: Ken. When: Friday." only in a comment that already has a real label.
_INLINE = re.compile(rf"(?<=[.。!?] )(?P<word>{_WORDS})[ \t]*:(?!//)", re.IGNORECASE)
# Any other bold or heading label ends the value before it ("**Checked:**", "**Deployed**:").
_OTHER_LABEL = re.compile(
    r"^[ \t]*(?:(?:[-*+]|\d{1,2}[.)])[ \t]+)?\*\*(?:[^*\n]{1,60}[:.]\*\*|[^*\n]{1,60}\*\*[ \t]*:)"
    r"|^[ \t]*\*\*[^*\n]{1,60}\*\*[ \t]*$"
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


def is_titled(text: str) -> bool:
    """Whether `text` (already `plain`) calls itself a hand-off in its first words."""
    return bool(_TITLE.match(_STATUS_PREFIX.sub("", text or ""))) and not is_status_comment(text)


def parse(text: str, names: Iterable[str] = ()) -> dict[str, str]:
    """`{point: words}` for the points `text` (already `plain`) labels, or {} when it is not a
    hand-off: "who" and one of why, when and next, or three points with "next" among them (a bug
    report's what, when and why are not one). A name as the label asks for more, "when" or two of
    the others: "**Sam:** approved it. **Next:** I merge." is a report. A comment that calls itself a hand-off gives whatever
    it labels. `names` are people who may be a label themselves. Quoted lines and code are left
    out. A "who and what" label, and a person as the label, fill `who`, and `what` with "" (said
    in `who`)."""
    titled = is_titled(text)
    text = _NOT_SAID.sub("", _STATUS_PREFIX.sub("", text))
    # `(start, end, point word or None for an actor, words to put before the value)`
    found: list[tuple[int, int, str | None, str]] = []
    for pattern in _PATTERNS:
        for m in pattern.finditer(text):
            qual = (m.groupdict().get("qual") or "").strip(" \t,()")
            found.append((m.start(), m.end(), m.group("word").lower(), qual and f"({qual})"))
    for m in _actor_pattern(tuple(names)).finditer(text):
        qual = (m.group("qual") or "").rstrip()
        found.append((m.start(), m.end(), None, f"{m.group('word')}{qual}:"))
    if not found:
        return {}
    found += [(m.start(), m.end(), m.group("word").lower(), "") for m in _INLINE.finditer(text)]
    labels: list[tuple[int, int, str | None, str]] = []
    for label in sorted(found, key=lambda f: (f[0], -f[1])):
        if not labels or label[0] >= labels[-1][1]:
            labels.append(label)
    ends = sorted([m.start() for m in _OTHER_LABEL.finditer(text)] + [label[0] for label in labels])

    slots: dict[str, str] = {}
    who_labelled = False
    for start, end, word, lead in labels:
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
        if not value or (word in _DATE_ONLY_WORDS and not _DATE.search(value, 0, 40)):
            continue
        if word in _CHECK_WORDS:
            value = f"{word} {value}"
        if lead:
            value = f"{lead} {value}"
        first, *also = _SLOTS_OF[word] if word else ("who", "what")
        who_labelled = who_labelled or (word is not None and first == "who")
        slots[first] = f"{slots[first]}; {value}" if slots.get(first) else value
        for slot in also:
            slots.setdefault(slot, "")
    others = slots.keys() - {"who", "what"}
    if "who" in slots and not who_labelled:
        enough = "when" in others or len(others) >= 2
    else:
        enough = ("who" in slots and bool(others)) or ("next" in slots and len(slots) >= 3)
    return slots if titled or enough else {}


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
_STARTS_WITH_DATE = re.compile(r"(?:(?:by|on) )?20\d\d-\d{1,2}-\d{1,2}(?!\d)", re.IGNORECASE)
_CHECK_BEFORE = re.compile(
    r"(?:(?<!last )check(?: again)?(?: on| by)?|next (?:check|date)|次の確認|確認日|再確認)[\s:]*$",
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


def check_date(slots: dict[str, str], text: str = "") -> CheckDate | None:
    """The date the hand-off says to look again: under "when", the latest one called a check date
    (an older one is often quoted after it), else the latest; with no date there, a check date named
    under another point than "why" (which tells what happened), or "next" that starts with a date.
    `text` is read for a named date when no point is labelled."""
    dates = _dates(slots.get("when", ""))
    if named := [d for d, is_check in dates if is_check]:
        return CheckDate(max(named), True)
    if dates:
        return CheckDate(max(d for d, _c in dates), False)
    said = " | ".join(v for slot, v in slots.items() if slot != "why") if slots else one_line(text)
    if named := named_check_dates(said):
        return CheckDate(max(named), True)
    if (start := _STARTS_WITH_DATE.match(slots.get("next", ""))) and (
        found := _dates(start.group())
    ):
        return CheckDate(found[0][0], True)
    return None


def named_check_dates(text: str) -> list[date]:
    """The dates `text` calls a date to check again."""
    return [d for d, is_check in _dates(text) if is_check]
