"""The server's own sentences, for the Genos phone app (MIP-3489).

The App Store does not allow an app to say where or how to buy. The web says "upgrade your plan"
where a limit is reached; a request of the phone app gets the same news without that part. A
request is the phone app's when its access token is one of an app session (the app's screens and
the web pages it shows).

Only sentences the server itself writes go through here: never what a person wrote.
"""

from __future__ import annotations

import re
from contextvars import ContextVar

from rest_framework.exceptions import APIException
from rest_framework_simplejwt.tokens import Token

from origin.services.session_auth import APP_GENERATION_CLAIM

NEUTRAL = "You've reached a limit of your team's plan."

# What may not be said. "buy" alone is an ordinary word, so only the ways the server writes it.
BUYING = re.compile(
    r"\bupgrad\w*|\bbuy more\b|\bbuy credits\b|\bcredit packs?\b|\bsee plans\b", re.I
)
# "…, or upgrade your plan, to keep going": from the "or" to the end of the sentence.
_OR_BUY = re.compile(r"(?:\s*—)?[\s,]*\bor (?:buy|upgrade)\b[^.;!?]*", re.I)
# "Upgrade to turn them on; …", "…, upgrade to Core in Settings, or …": up to what follows.
_UPGRADE_FIRST = re.compile(r"\bupgrade\b[^,;.]*[,;]\s*(?:or\s+)?", re.I)
# What a person wrote is quoted in a sentence: a tag or a note named "Upgrade" is not an offer.
_QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|(?<!\w)\'[^\'\n]*\'(?!\w)')
_SENTENCES = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")

_FIELDS = ("error", "detail", "message")

_APP: ContextVar[bool] = ContextVar("genos_from_phone_app", default=False)


def from_app(request) -> bool:
    try:
        token = getattr(request, "auth", None)
    except APIException:
        return False
    return isinstance(token, Token) and APP_GENERATION_CLAIM in token


def _kept(sentence: str) -> str:
    if not BUYING.search(sentence):
        return sentence
    rest = _UPGRADE_FIRST.sub("", _OR_BUY.sub("", sentence)).strip()
    if BUYING.search(rest) or not rest.strip(" .!?;,—"):
        return ""
    return rest[0].upper() + rest[1:]


def without_buying(text: str) -> str:
    """`text` without the part that says to buy or upgrade."""
    if not BUYING.search(_QUOTED.sub("", text)):
        return text
    kept = [part for part in map(_kept, _SENTENCES.split(text)) if part]
    return " ".join(kept) or NEUTRAL


def neutralize(data) -> None:
    """The sentences of a refusal's body, in place."""
    if not isinstance(data, dict):
        return
    for name in _FIELDS:
        if isinstance(data.get(name), str):
            data[name] = without_buying(data[name])


# ---- where no request is at hand: an answer's own thread ----------------------------------------


def bind(of_app: bool):
    return _APP.set(of_app)


def reset(token) -> None:
    _APP.reset(token)


def for_reader(text: str) -> str:
    """For a sentence a tool hands the model, which may repeat it to the person."""
    return without_buying(text) if _APP.get() else text
