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
from dataclasses import dataclass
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


def check_text(*texts: Any, team_id: Any) -> Refusal | None:
    """Why these may not be sent in this team, or None. Each is a string or a BlockNote body.

    `team_id` may be a function that finds the team: it is called only for a listed word."""
    if not enabled():
        return None
    read = [_read(text) for text in texts]
    for _, links in read:
        for link in links:
            if link_list.is_listed(link):
                return _refuse(LINK, link)
    text = "\n".join(text for text, _ in read)
    if listed := words.find(text):
        team_id = team_id() if callable(team_id) else team_id
        rows = TeamAllowedWord.objects.filter(team_id=team_id)
        allowed = {words.fold(word) for word in rows.values_list("word", flat=True)}
        for word in sorted(listed):
            if not listed[word] & allowed:
                return _refuse(WORD, word)
    return None


def check_file(name: str, head: bytes) -> Refusal | None:
    """Why this file may not be uploaded, or None. `head` is its first kilobyte."""
    if enabled() and files.is_dangerous(name, head):
        return _refuse(FILE)
    return None


def check_for_tool(text: Any, team_id: Any) -> None:
    """`check_text` for an AI app's or the assistant's tool: a refusal is a `ToolError`."""
    if refusal := check_text(text, team_id=team_id):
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
_ADDRESS = re.compile(r"https?:[/\\]{2}[^\s<>\"'`]+", re.IGNORECASE)
_ASCII_START = re.compile(r"[\x21-\x7e]+")
# Without a scheme: `name.example/path`, not after a character that makes it part of something else
# (an email address, a path, a longer word).
_BARE_ADDRESS = re.compile(
    r"(?<![A-Za-z0-9_@./\\-])(?:[a-z0-9](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+"
    r"(?:xn--[a-z0-9-]{2,59}|[a-z]{2,24})(?![A-Za-z0-9_@-])(?:[/?][\x21\x23-\x26\x28-\x3b=\x3f-\x5f\x61-\x7e]*)?",
    re.IGNORECASE,
)
_AFTER_ADDRESS = ".,;:!?)]}*_~|"
# `main.rs`, `deploy.sh`: with these endings a bare name is a file unless more says it is a page.
_FILE_NAME = re.compile(r"[\w-]+\.(?:cc|md|mov|pl|ps|py|rs|sh|so|zip)", re.IGNORECASE)
_FILE_BLOCKS = ("audio", "file", "image", "video")


def _read(body: Any) -> tuple[str, set[str]]:
    """The text a person wrote in `body`, one line a block, and every web address in it.

    The names in `@` and `#` chips are left out: they are not the writer's words."""
    lines: list[str] = []
    links: set[str] = set()
    # What is still to read. A stack, not recursion: the nesting is the sender's to choose.
    todo: list[Any] = [body]
    while todo:
        node = todo.pop()
        if isinstance(node, str):
            lines.append(node)
        elif isinstance(node, list):
            if any(isinstance(item, dict) and _is_text(item) for item in node):
                lines.append("".join(_line(node, links, todo)))
            else:
                todo.extend(node)
        elif isinstance(node, dict):
            links.update(_addresses_of(node))
            if isinstance(node.get("text"), str):
                lines.append(node["text"])
            props = node.get("props")
            if isinstance(props, dict):
                links.update(_addresses_of(props))
                if node.get("type") in _FILE_BLOCKS:
                    lines.extend(str(props[k]) for k in ("caption", "name") if props.get(k))
            # `rows` and `cells` are a table's.
            todo.extend(node[k] for k in ("content", "children", "rows", "cells") if node.get(k))
    text = "\n".join(lines)
    for match in _ADDRESS.finditer(text):
        links.add(match.group().rstrip(_AFTER_ADDRESS))
        links.add(_ASCII_START.match(match.group()).group().rstrip(_AFTER_ADDRESS))
    for match in _BARE_ADDRESS.finditer(text):
        address = match.group().rstrip(_AFTER_ADDRESS)
        if not _FILE_NAME.fullmatch(address):
            links.add(address)
    return text, links


def _is_text(item: dict[str, Any]) -> bool:
    return "text" in item or item.get("type") == "link"


def _addresses_of(holder: dict[str, Any]) -> Iterator[str]:
    return (holder[k] for k in ("href", "url") if isinstance(holder.get(k), str) and holder[k])


def _line(items: list[Any], links: set[str], todo: list[Any]) -> Iterator[str]:
    """The text of one line, whole however it is styled or linked. A chip or an emoji in it becomes a
    space, and what it holds is read by itself."""
    stack = list(reversed(items))
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            if isinstance(item.get("text"), str):
                links.update(_addresses_of(item))
                yield item["text"]
            elif item.get("type") == "link":
                links.update(_addresses_of(item))
                inner = item.get("content")
                stack.extend(reversed(inner) if isinstance(inner, list) else [inner])
            else:
                todo.append(item)
                yield " "
