"""The "Decision:" notes a new or newly read task may go against (MIP-4242).

A session builds what an older decision settled the other way, because nothing shows it that
decision. This names up to `MAX_NAMED` decision notes whose title (or recorded reason) shares
words with the task, as a hint and never a refusal. Word overlap only, as the other suggestions
(`task_organize_suggestions`): no model, no network, nothing billed. Only notes the caller may open
(`note_decisions.listed_notes`), and not one a newer decision has replaced whole.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any

from origin.services import note_decisions
from origin.services.task_organize_suggestions import BODY_CHARS, MIN_SHARED_UNITS, _tokens, _units

MAX_NAMED = 3
_TITLE_CHARS = 90
#: A shared word "tells" something when at most this share of the decisions has it (2 at least).
_RARE_SHARE = 0.1
#: Words of the notes themselves, not of their subject.
_NOISE = frozenset("decision decisions decided ken genos".split())
_SPLIT = re.compile(r"[-_/.]+")
_NUMBER = re.compile(r"\d+")

MESSAGE = (
    "Earlier decisions that may bear on this: read them (`get_note`) before you build against one."
)


def _words(text: str) -> set[str]:
    """`_tokens`, with compounds split, numbers dropped and a plural or verb "s" taken off, so
    "projects" meets "project" and "refuses" meets "refuse"."""
    out = set()
    for word in _tokens(_SPLIT.sub(" ", text or "")):
        if _NUMBER.fullmatch(word) or word in _NOISE:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        out.add(word)
    return out


def related(*, team_id, user_id, items: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
    """`[{note_type, note_id, title}]`, best first, for tasks given as `(title, body_text)`."""
    notes = note_decisions.listed_notes(team_id, user_id)
    if not notes:
        return []
    facts = note_decisions.decision_facts(notes)
    gone = {
        older
        for older, (_newer, in_part) in note_decisions.replacements(notes, facts).items()
        if not in_part
    }
    docs = {
        key: _words(
            f"{note_decisions.short_title(note['title'])} {facts.get(key, {}).get('why', '')}"
        )
        for key, note in notes.items()
        if key not in gone
    }
    seen_in: Counter[str] = Counter()
    for words in docs.values():
        seen_in.update(words)
    n = len(docs)
    rare = max(2, n * _RARE_SHARE)

    def weight(words: Iterable[str]) -> float:
        return sum(math.log(1 + (n + 1) / (seen_in[w] + 1)) for w in words)

    best: dict[tuple[int, int], float] = {}
    for title, body in items:
        title_words = _words(title)
        body_words = _words((body or "")[:BODY_CHARS]) - title_words
        for key, words in docs.items():
            shared = words & title_words
            # The titles must meet; the body only ranks what already did.
            if _units(shared) < MIN_SHARED_UNITS or not any(seen_in[w] <= rare for w in shared):
                continue
            score = (2 * weight(shared) + weight(words & body_words)) / math.sqrt(len(words))
            best[key] = max(score, best.get(key, 0.0))
    ranked = sorted(best, key=lambda key: (-best[key], -key[1]))[:MAX_NAMED]
    return [
        {
            "note_type": note_decisions.FAMILIES[note_type],
            "note_id": note_id,
            "title": (notes[(note_type, note_id)]["title"] or "")[:_TITLE_CHARS],
        }
        for note_type, note_id in ranked
    ]


def suggestion(*, team_id, user_id, items: Sequence[tuple[str, str]]) -> dict[str, Any] | None:
    """The `decisions` entry of a write's `suggestions`, or None."""
    found = related(team_id=team_id, user_id=user_id, items=items)
    return {"kind": "decisions", "message": MESSAGE, "candidates": found} if found else None
