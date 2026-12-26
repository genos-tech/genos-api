"""Single-use WebAuthn challenges (MIP-2980, plan section 4).

A challenge is 32 random bytes held in Redis for five minutes under a random id, together with
the *purpose* it was issued for and, where known, the user. `consume` reads and deletes it in one
step, so a replayed assertion finds nothing; a challenge issued for registration cannot be spent
on a sign-in (wrong purpose), nor for another person (wrong user).

**Fail closed.** This reads and writes the `throttle` cache alias, which raises when Redis is
unreachable (the `default` alias swallows errors and would read as "no challenge" on read and
"stored" on write). Any cache error becomes `ChallengeStoreUnavailable`, and the caller refuses.
"""

from __future__ import annotations

import base64
import json
import secrets
from dataclasses import dataclass

from origin.services.throttles import CACHE_ERRORS, throttle_cache

TTL_SECONDS = 300
CHALLENGE_BYTES = 32
PURPOSES = frozenset(
    # The two of the phone app are its own (MIP-3484): a challenge made for a web page cannot be
    # spent on the app's routes, nor the other way round. `app_apple` is the nonce of the app's
    # Sign in with Apple (MIP-3489).
    {"register", "signin", "second_step", "reauth", "app_signin", "app_second_step", "app_apple"}
)
_PREFIX = "webauthn:chal:"
_ID_BYTES = 24


class ChallengeStoreUnavailable(Exception):
    """The cache could not be read or written: refuse the request."""


@dataclass(frozen=True)
class Challenge:
    challenge_id: str
    challenge: bytes
    purpose: str
    user_id: str | None


def _key(challenge_id: str) -> str:
    return _PREFIX + challenge_id


def issue(purpose: str, user_id=None) -> Challenge:
    if purpose not in PURPOSES:
        raise ValueError(f"unknown challenge purpose {purpose!r}")
    challenge_id = secrets.token_urlsafe(_ID_BYTES)
    challenge = secrets.token_bytes(CHALLENGE_BYTES)
    value = json.dumps(
        {
            "challenge": base64.b64encode(challenge).decode("ascii"),
            "purpose": purpose,
            "user_id": str(user_id) if user_id is not None else None,
        }
    )
    try:
        stored = throttle_cache(breaker=False).add(_key(challenge_id), value, TTL_SECONDS)
    except CACHE_ERRORS as exc:
        raise ChallengeStoreUnavailable from exc
    if (
        not stored
    ):  # a 192-bit id collided, or the store refused: never hand out a challenge we cannot spend
        raise ChallengeStoreUnavailable
    return Challenge(
        challenge_id, challenge, purpose, str(user_id) if user_id is not None else None
    )


def consume(challenge_id, purpose: str, user_id=None) -> bytes | None:
    """Spend the challenge: returns its bytes, or None when it is unknown, expired, already used,
    for another purpose or for another user. The entry is deleted whatever the answer (a
    challenge presented with the wrong purpose is burnt), and only the request whose delete
    removed it wins, so two requests cannot both spend it."""
    if not isinstance(challenge_id, str) or not challenge_id or len(challenge_id) > 128:
        return None
    key = _key(challenge_id)
    try:
        cache = throttle_cache(breaker=False)
        raw = cache.get(key)
        if raw is None:
            return None
        won = cache.delete(key)
    except CACHE_ERRORS as exc:
        raise ChallengeStoreUnavailable from exc
    if not won:
        return None
    try:
        data = json.loads(raw)
        challenge = base64.b64decode(data["challenge"])
    except (ValueError, KeyError, TypeError):
        return None
    if data.get("purpose") != purpose:
        return None
    expected_user = data.get("user_id")
    if expected_user is not None and (user_id is None or str(user_id) != expected_user):
        return None
    if expected_user is None and user_id is not None:
        # An anonymous challenge (sign-in) is not bound to anyone: the caller passes no user.
        return None
    return challenge
