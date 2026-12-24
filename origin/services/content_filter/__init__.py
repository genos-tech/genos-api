"""The check of a text before it is sent: known scam links, dangerous files, listed words (MIP-3630).

It runs in this process. Nothing is asked of another company, and nothing about a refused text is
kept, only how often each of the three refused something (`count_refusal`).

Behind `REPORT_AND_BLOCK_ENABLED`: while it is off, every function here answers "fine" before it
reads anything. A text with no listed word costs no query; one with a listed word costs one, for
the words its team allows.

Which texts: a chat message, a task comment, and a comment in a note or a task's text, when a person
or an app acting for them writes or edits it. Each of those writers has one call to this module, and
`tests/test_content_filter_paths.py` lists them. Not checked, on purpose:

* the text of a task or a note, which several people type into at once and which is saved as they go;
* what the server writes by itself: task cards, reports, notes about a pull request;
* imports from Slack and Jira, by a team's owner or a project's managers: a past conversation is
  taken over whole or not at all.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from django.core.cache import cache

from origin.models.common.content_report_models import TeamAllowedWord
from origin.services.content_filter import files, link_list, words
from origin.services.report_and_block import enabled

LINK, FILE, WORD = "link", "file", "word"
KINDS = (LINK, FILE, WORD)
REFUSED_STATUS = 422

_SENTENCES = {
    LINK: (
        "Not sent: this text has a link to a page on a list of known scam pages. "
        "Remove the link and try again."
    ),
    FILE: "Not sent: this kind of file can start a program on the computer of whoever opens it.",
    WORD: (
        "Not sent: this text has a word that is not allowed here. Change it and try again. "
        "The team's owner and editors can allow a word."
    ),
}


@dataclass(frozen=True)
class Refusal:
    """Why a text was not taken. `found` is the word or link, for the writer alone: it goes into the
    answer and nowhere else, so no log line or sentence may carry it."""

    kind: str
    found: str = ""

    @property
    def sentence(self) -> str:
        return _SENTENCES[self.kind]

    @property
    def payload(self) -> dict[str, str]:
        out = {"error": self.sentence, "code": f"filter_{self.kind}"}
        return {**out, "found": self.found} if self.found else out


def check_text(body: Any, preview: Any = None, *, team_id: Any) -> Refusal | None:
    """Why this may not be sent in this team, or None. `body` is a string or a BlockNote body, or a
    function that makes one; `preview` is the plain text an app sends beside its body.

    `team_id` may be a function that finds the team: it is called only for a listed word."""
    if not enabled():
        return None
    read = _read(body() if callable(body) else body)
    text = read.text
    if isinstance(preview, str) and (more := _only_in(preview, read.pieces)):
        text = f"{text}\n{more}"
    for link in read.links | _addresses_in(text):
        if link_list.is_listed(link):
            return _refuse(LINK, link)
    # The name of a file in a message is the sender's to change, and the name it is saved under.
    if any(files.has_program_ending(name) for name in read.file_names):
        return _refuse(FILE)
    if listed := words.find(text):
        team_id = team_id() if callable(team_id) else team_id
        rows = TeamAllowedWord.objects.filter(team_id=team_id)
        allowed = {words.fold(word) for word in rows.values_list("word", flat=True)}
        for word in sorted(listed):
            if not listed[word] & allowed:
                return _refuse(WORD, word)
    return None


def check_file(name: str, file) -> Refusal | None:
    """Why this file may not be uploaded, or None. `file` is at its start, before and after."""
    if enabled() and (files.has_program_ending(name) or files.is_windows_program(file)):
        return _refuse(FILE)
    return None


def check_for_tool(body: Any, team_id: Any) -> None:
    """`check_text` for an AI app's or the assistant's tool: a refusal is a `ToolError`."""
    if refusal := check_text(body, team_id=team_id):
        from origin.search_engine.agent.tools.base import ToolError  # noqa: PLC0415 (import cycle)

        raise ToolError(refusal.sentence)


# ── the only thing kept: how often ───────────────────────────────────────────────────────────────

COUNT_DAYS = 30


def _count_key(kind: str, day: int) -> str:
    return f"content_filter_refused:{kind}:{day}"


def _refuse(kind: str, found: str = "") -> Refusal:
    key = _count_key(kind, int(time.time() // 86400))
    try:
        if not cache.add(key, 1, (COUNT_DAYS + 1) * 86400):
            cache.incr(key)
    except Exception:  # noqa: BLE001 - a count is no reason to fail a request
        pass
    return Refusal(kind, found)


def refused_count(kind: str, day: int | None = None) -> int:
    """How many texts or files this kind refused on that day since 1970 (default: today), in UTC."""
    day = int(time.time() // 86400) if day is None else day
    return int(cache.get(_count_key(kind, day)) or 0)


# ── reading a text ───────────────────────────────────────────────────────────────────────────────

# A web address in plain text. With its scheme it goes up to a space, and is also read up to the
# first character that is not plain ASCII, because Japanese and Chinese put no space after it.
_ADDRESS = re.compile(r"https?:[^\s<>\"'`]+", re.IGNORECASE)
_ASCII_START = re.compile(r"[\x21-\x7e]+")
# Without a scheme: `name.example/path`, not after a character that makes it part of something else
# (an email address, a path, a longer word).
_PATH = r"(?:[/?][\x21\x23-\x26\x28-\x3b=\x3f-\x5f\x61-\x7e]*)?"
_BARE_ADDRESS = re.compile(
    r"(?<![A-Za-z0-9@./\\-])(?:[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+"
    r"(?:xn--[a-z0-9-]{2,59}|[a-z]{2,24})(?![A-Za-z0-9@-])" + _PATH,
    re.IGNORECASE,
)
# The same in other scripts. Read beside the one above: in Japanese a word can touch an address.
_BARE_ADDRESS_ANY_SCRIPT = re.compile(
    r"(?<![\w@./\\-])(?:[^\W_](?:[\w-]{0,61}[^\W_])?\.)+[^\W\d_]{2,24}(?![\w@-])" + _PATH
)
_AFTER_ADDRESS = ".,;:!?)]}*_~|"
# `main.rs`, `deploy.sh`: with these endings a bare name is a file unless more says it is a page.
_FILE_NAME = re.compile(r"[\w-]+\.(?:cc|md|mov|pl|ps|py|rs|sh|so|zip)", re.IGNORECASE)
_FILE_BLOCKS = ("audio", "file", "image", "video")


def _addresses_in(text: str) -> set[str]:
    links: set[str] = set()
    for match in _ADDRESS.finditer(text):
        links.add(match.group().rstrip(_AFTER_ADDRESS))
        links.add(_ASCII_START.match(match.group()).group().rstrip(_AFTER_ADDRESS))
    bare = [_BARE_ADDRESS] if text.isascii() else [_BARE_ADDRESS, _BARE_ADDRESS_ANY_SCRIPT]
    for pattern in bare:
        for match in pattern.finditer(text):
            address = match.group().rstrip(_AFTER_ADDRESS)
            if not _FILE_NAME.fullmatch(address):
                links.add(address)
    return links


@dataclass
class _Reading:
    """What a person wrote in a body."""

    lines: list[str] = field(default_factory=list)
    links: set[str] = field(default_factory=set)  # where links and files point to
    file_names: list[str] = field(default_factory=list)
    # The runs of text and the names in chips, in order: what an app makes its preview from.
    pieces: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _read(body: Any) -> _Reading:
    """The text of `body`, one line a block, and where its links point to.

    The names in `@` and `#` chips are not in the text: they are not the writer's words."""
    read = _Reading()
    # What is still to read. A stack, not recursion: the nesting is the sender's to choose.
    todo: list[Any] = [body]
    while todo:
        node = todo.pop()
        if isinstance(node, str):
            read.lines.append(node)
            read.pieces.append(node)
        elif isinstance(node, list):
            if any(isinstance(item, dict) and _is_text(item) for item in node):
                read.lines.append("".join(_line(node, read)))
            else:
                todo.extend(reversed(node))
        elif isinstance(node, dict):
            read.links.update(_addresses_of(node))
            props = node.get("props")
            if isinstance(props, dict):
                read.links.update(_addresses_of(props))
                if node.get("type") in _FILE_BLOCKS:
                    read.lines.extend(str(props[k]) for k in ("caption", "name") if props.get(k))
                    read.file_names.append(str(props.get("name") or ""))
                else:
                    read.pieces.extend(_names_in(props))
            # `rows` and `cells` are a table's. The last one is read first.
            todo.extend(node[k] for k in ("cells", "rows", "children", "content") if node.get(k))
    return read


def _is_text(item: dict[str, Any]) -> bool:
    return isinstance(item.get("text"), str) or item.get("type") == "link"


def _addresses_of(holder: dict[str, Any]) -> Iterator[str]:
    return (holder[k] for k in ("href", "url") if isinstance(holder.get(k), str) and holder[k])


def _names_in(props: dict[str, Any]) -> Iterator[str]:
    """A mention's name, as the preview writes it (`deriveBodyText` in genos-frontend)."""
    return (f"@{props[k]}" for k in ("userName", "groupName") if props.get(k))


def _line(items: list[Any], read: _Reading) -> Iterator[str]:
    """The text of one line, whole however it is styled or linked. A chip or an emoji in it becomes a
    space."""
    stack = [(item, False) for item in reversed(items)]
    while stack:
        item, in_link = stack.pop()
        if isinstance(item, dict):
            read.links.update(_addresses_of(item))
            if item.get("type") == "link":
                inner = item.get("content")
                inner = inner if isinstance(inner, list) else [inner]
                stack.extend((part, True) for part in reversed(inner))
                continue
            if not isinstance(item.get("text"), str):
                props = item.get("props")
                if isinstance(props, dict):
                    read.links.update(_addresses_of(props))
                    read.pieces.extend(_names_in(props))
                yield " "
                continue
            item = item["text"]
        if isinstance(item, str):
            if not in_link:  # a preview leaves the words of a link out
                read.pieces.append(item)
            yield item


def _only_in(preview: str, pieces: list[str]) -> str:
    """What `preview` says that the body does not: usually nothing. The preview puts a space between
    pieces and writes out the names in chips, so as text of its own it would be read wrongly."""
    preview = " ".join(preview.split())
    left, at = [], 0
    for piece in pieces:
        piece = " ".join(piece.split())
        start = preview.find(piece, at) if piece else -1
        if start >= 0:
            left.append(preview[at:start])
            at = start + len(piece)
    left.append(preview[at:])
    return "\n".join(part for part in left if part.strip())
