"""The listed words: how text is made comparable, and how a whole word is found in it.

The words and the rule for each script are in `data/words.txt`. Text is checked against all of them,
whatever its language.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from pathlib import Path

WORDS = Path(__file__).parent / "data" / "words.txt"

# Python's `\w` leaves out the vowel signs of Hindi and Arabic, which are part of a word, and takes in
# `_`, which is not.
_LETTER = r"(?:[^\W_]|[\u0300-\u036f\u0610-\u061a\u064b-\u065f\u0670\u0900-\u0963])"
_SAME_SCRIPT = {
    "words": _LETTER,
    "katakana": r"[\u30a1-\u30ff]",
    "kanji": r"[\u3005\u3400-\u4dbf\u4e00-\u9fff]",
    "han": None,
}
# Characters that are not seen (joiners, direction marks), Arabic short vowels and the stretching
# line: a word is the same word with or without them.
_UNSEEN = re.compile(
    r"[\u00ad\u061c\u0640\u064b-\u0652\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)


def fold(text: str) -> str:
    """The form in which text and a listed or allowed word are compared."""
    text = _UNSEEN.sub("", unicodedata.normalize("NFKC", text)).casefold()
    return unicodedata.normalize("NFKC", text)


@lru_cache(maxsize=1)
def _listed() -> tuple[re.Pattern, dict[str, frozenset[str]]]:
    """The pattern that finds any listed word, and for each form the forms of its line."""
    section = ""
    forms: dict[str, list[str]] = {}
    lines: dict[str, frozenset[str]] = {}
    for raw in WORDS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        words = [" ".join(fold(word).split()) for word in line.split(",")]
        for word in words:
            forms.setdefault(section, []).append(word)
            lines[word] = frozenset(words)
    parts = []
    for name, words in forms.items():
        choice = "|".join(
            r"\s+".join(map(re.escape, word.split()))
            for word in sorted(words, key=len, reverse=True)
        )
        around = _SAME_SCRIPT[name]
        parts.append(f"(?<!{around})(?:{choice})(?!{around})" if around else f"(?:{choice})")
    return re.compile("|".join(parts)), lines


def find(text: str) -> dict[str, frozenset[str]]:
    """The listed words in `text`: each as found (folded), with every form that allows it."""
    pattern, lines = _listed()
    found = {" ".join(match.group().split()) for match in pattern.finditer(fold(text))}
    return {word: lines[word] for word in found}
