"""Names inside a notice email that no mail program should turn into a link (MIP-4331, MIP-4338).

An app names itself, and whoever makes a key or a webhook chooses its name or address, so a notice
that prints one writes a web address with its dots as `[.]`.
"""

from __future__ import annotations

import re
import unicodedata

_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
# `www.` starts a link whatever follows, digits too.
_WWW = re.compile(r"\bwww\.\S", re.IGNORECASE)
# `mailto:` and `tel:` words link with no dot at all.
_WRITE_OR_CALL = re.compile(r"(?<![A-Za-z0-9])(mailto|tel):(?=\S)", re.IGNORECASE)


def _looks_like_address(text: str) -> bool:
    """Whether a mail program could read part of `text` as a web address: a scheme, `www.`, four
    numbers joined by dots, or a dot with something before it and two letters after it (any
    script)."""
    # As an address is read: full-width forms as plain ones, invisible characters gone.
    plain = "".join(
        c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf"
    ).replace("\u3002", ".")
    if "://" in plain or _WWW.search(plain) or _IPV4.search(plain):
        return True
    for i in range(1, len(plain) - 2):
        if plain[i] != "." or plain[i - 1] in " .":
            continue
        first, second = (unicodedata.category(c)[0] for c in plain[i + 1 : i + 3])
        # The second may be a vowel sign (a mark), as in some non-English endings.
        if first == "L" and second in "LM":
            return True
    return False


def without_link(name: str) -> str:
    """`name`, or, when part of it would become a link, `name` written so that it does not."""
    name = _WRITE_OR_CALL.sub(r"\1[:]", name)
    if not _looks_like_address(name):
        return name
    # Every character an address reads as a dot, the full-width ones too.
    dotted = "".join(
        "[.]" if unicodedata.normalize("NFKC", c) in (".", "\u3002") else c for c in name
    )
    return dotted.replace("://", "[:]//")
