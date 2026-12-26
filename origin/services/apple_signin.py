"""Sign in with Apple for the Genos phone app (MIP-3489).

The app shows Apple's own sheet and sends what Apple gave it here: an identity token, a one-time
authorization code and, the first time only, the person's name. What keeps it safe, and which
function holds it:

* the app first asks for a nonce, which Apple writes into the identity token. A nonce works once
  (`new_nonce`, `verify`), so a token cannot be presented a second time;
* the identity token is checked in full: Apple's signature, the issuer, our app as the audience,
  the expiry and the nonce (`claims_of`);
* the code is exchanged with Apple, and the answer must name the same person (`verify`). The token
  Apple gives back is kept, encrypted, so that deleting the Genos account can end it
  (`revoke_for_deletion`);
* who may sign in, and when an account may be made, is the rule of Google and GitHub
  (`OAuthCallbackView._find_login`): never joined by the address;
* a new person agrees to the terms first. Between the two requests their sign-in waits in the
  cache, encrypted, under a random one-time token (`hold_signup`, `take_signup`).

The views are in `views/common/app_apple_views.py`. Behind `APPLE_APP_SIGNIN_ENABLED`, off by
default; it also needs the app's session (`APP_SESSION_ENABLED`) and a Sign in with Apple key.
The environment is read on every call, so a change needs no restart.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from typing import Callable, Optional

import jwt
import requests
from django.conf import settings
from django.db import transaction

from origin.models.common.user_models import ConnectedAccount
from origin.services import app_sessions, crypto, passkey_challenges
from origin.services.throttles import CACHE_ERRORS, throttle_cache

log = logging.getLogger(__name__)

PROVIDER = "apple"
ISSUER = "https://appleid.apple.com"
KEYS_URL = "https://appleid.apple.com/auth/keys"
TOKEN_URL = "https://appleid.apple.com/auth/token"
REVOKE_URL = "https://appleid.apple.com/auth/revoke"

TIMEOUT_SECONDS = 5
# How long Apple's client secret is good for. It is made for one call.
CLIENT_SECRET_SECONDS = 300
# A clock a few seconds off must not refuse a token that was just made.
LEEWAY_SECONDS = 10
# How long a new person has to agree to the terms.
SIGNUP_SECONDS = 600
REVOKE_ATTEMPTS = 3
REVOKE_PAUSE_SECONDS = 2

_NONCE_PURPOSE = "app_apple"
_SIGNUP_PREFIX = "apple:signup:"
_TRUE = frozenset({"1", "true", "yes", "on"})


class TokenRefused(Exception):
    """What the app sent does not prove who they are. `reason` is for the log only."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class AppleUnavailable(Exception):
    """Apple or the cache could not be asked. The person can try again."""


@dataclass(frozen=True)
class AppleIdentity:
    """A person Apple has vouched for, and the grant we got for them."""

    sub: str
    client_id: str
    email: Optional[str]
    email_verified: bool
    name: Optional[str]
    access_token: str
    refresh_token: str
    expires_in: Optional[int]


def _team_id() -> str:
    # The team that signs the app is the one that signs its notifications.
    return getattr(settings, "APNS_TEAM_ID", "")


def _key_id() -> str:
    return os.environ.get("APPLE_SIGNIN_KEY_ID", "").strip()


def _private_key() -> str:
    return os.environ.get("APPLE_SIGNIN_KEY", "").replace("\\n", "\n").strip()


def is_configured() -> bool:
    return bool(_team_id() and _key_id() and _private_key())


def is_enabled() -> bool:
    switch = os.environ.get("APPLE_APP_SIGNIN_ENABLED", "").strip().lower()
    return switch in _TRUE and app_sessions.is_enabled() and is_configured()


def client_ids() -> tuple[str, ...]:
    """The bundle ids of the app: what Apple names as the audience of a token."""
    return tuple(settings.APNS_TOPICS)


# ---- the nonce ----------------------------------------------------------------------------------


def _nonce_text(challenge: bytes) -> str:
    return base64.urlsafe_b64encode(challenge).rstrip(b"=").decode()


def new_nonce() -> tuple[str, str]:
    """`(challenge_id, nonce)`. The app gives the nonce to Apple's sheet."""
    try:
        made = passkey_challenges.issue(_NONCE_PURPOSE)
    except passkey_challenges.ChallengeStoreUnavailable as exc:
        raise AppleUnavailable from exc
    return made.challenge_id, _nonce_text(made.challenge)


def _spend_nonce(challenge_id) -> str:
    try:
        challenge = passkey_challenges.consume(challenge_id, _NONCE_PURPOSE)
    except passkey_challenges.ChallengeStoreUnavailable as exc:
        raise AppleUnavailable from exc
    if challenge is None:
        raise TokenRefused("nonce_unknown")
    return _nonce_text(challenge)


# ---- Apple's token ------------------------------------------------------------------------------

# Apple's public keys, kept for an hour. An unknown key id fetches them again.
_keys = jwt.PyJWKClient(KEYS_URL, cache_keys=True, lifespan=3600, timeout=TIMEOUT_SECONDS)


def _signing_key(token: str):
    try:
        return _keys.get_signing_key_from_jwt(token).key
    except jwt.PyJWKClientConnectionError as exc:
        raise AppleUnavailable from exc
    except jwt.PyJWTError as exc:
        raise TokenRefused("key_unknown") from exc


def claims_of(token) -> dict:
    """The claims of an identity token that Apple signed for our app and that has not expired."""
    if not isinstance(token, str) or not token or len(token) > 8192:
        raise TokenRefused("token_missing")
    key = _signing_key(token)
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=list(client_ids()),
            issuer=ISSUER,
            leeway=LEEWAY_SECONDS,
            options={"require": ["iss", "aud", "exp", "iat", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise TokenRefused(f"token_{type(exc).__name__}") from exc
    # One audience, as a string: it says which app to answer Apple as.
    if not isinstance(claims["aud"], str) or not isinstance(claims["sub"], str):
        raise TokenRefused("token_shape")
    if not claims["sub"] or len(claims["sub"]) > 255:
        raise TokenRefused("token_shape")
    return claims


def _is_true(value) -> bool:
    # Apple sends these as a boolean or as the string "true".
    return value is True or value == "true"


def _client_secret(client_id: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": _team_id(),
            "iat": now,
            "exp": now + CLIENT_SECRET_SECONDS,
            "aud": ISSUER,
            "sub": client_id,
        },
        _private_key(),
        algorithm="ES256",
        headers={"kid": _key_id()},
    )


def _exchange(code, client_id: str) -> dict:
    """The authorization code for Apple's tokens. A code works once, for five minutes."""
    if not isinstance(code, str) or not code or len(code) > 2048:
        raise TokenRefused("code_missing")
    try:
        response = requests.post(
            TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": _client_secret(client_id),
                "code": code,
                "grant_type": "authorization_code",
            },
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        answer = response.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("[apple-signin] token outcome=unreachable error=%s", type(exc).__name__)
        raise AppleUnavailable from exc
    if not isinstance(answer, dict):
        answer = {}
    if response.status_code == 200:
        return answer
    error = answer.get("error")
    if error == "invalid_grant":
        raise TokenRefused("code_refused")
    # `invalid_client` and the like: our key or our ids are wrong, not the person.
    log.error(
        "[apple-signin] token outcome=refused status=%s error=%s",
        response.status_code,
        error if isinstance(error, str) and len(error) < 40 else "unknown",
    )
    raise AppleUnavailable


def _clean_name(name) -> Optional[str]:
    if not isinstance(name, str):
        return None
    text = " ".join(name.split())
    return "".join(ch for ch in text if ch.isprintable())[:150].strip() or None


def verify(*, challenge_id, identity_token, authorization_code, name=None) -> AppleIdentity:
    """Who this is, proven. Raises `TokenRefused` or `AppleUnavailable`; writes nothing.

    The name comes from the app, not from the token: Apple gives it to the app, the first time
    only. It is a display name and decides nothing."""
    nonce = _spend_nonce(challenge_id)
    claims = claims_of(identity_token)
    claimed = claims.get("nonce")
    if not isinstance(claimed, str) or not hmac.compare_digest(claimed.encode(), nonce.encode()):
        raise TokenRefused("nonce_mismatch")
    client_id = claims["aud"]
    tokens = _exchange(authorization_code, client_id)
    # The code must be the same person's as the token.
    if claims_of(tokens.get("id_token"))["sub"] != claims["sub"]:
        raise TokenRefused("code_of_another_person")
    access, refresh = tokens.get("access_token"), tokens.get("refresh_token")
    if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh):
        log.error("[apple-signin] token outcome=incomplete")
        raise AppleUnavailable
    email = claims.get("email")
    expires_in = tokens.get("expires_in")
    return AppleIdentity(
        sub=claims["sub"],
        client_id=client_id,
        email=email if isinstance(email, str) and email else None,
        email_verified=_is_true(claims.get("email_verified")),
        name=_clean_name(name),
        access_token=access,
        refresh_token=refresh,
        expires_in=expires_in if isinstance(expires_in, int) else None,
    )


# ---- a new person, between the two requests -----------------------------------------------------


def hold_signup(identity: AppleIdentity) -> str:
    """Keep a proven sign-in while the person reads the terms. Answers the token that takes it."""
    token = secrets.token_urlsafe(32)
    value = crypto.encrypt(json.dumps(asdict(identity)))
    try:
        stored = throttle_cache(breaker=False).add(_SIGNUP_PREFIX + token, value, SIGNUP_SECONDS)
    except CACHE_ERRORS as exc:
        raise AppleUnavailable from exc
    if not stored:
        raise AppleUnavailable
    return token


def take_signup(token) -> AppleIdentity:
    """The held sign-in, once."""
    if not isinstance(token, str) or not token or len(token) > 128:
        raise TokenRefused("signup_unknown")
    try:
        cache = throttle_cache(breaker=False)
        value = cache.get(_SIGNUP_PREFIX + token)
        # Only the request whose delete removed it goes on.
        won = value is not None and cache.delete(_SIGNUP_PREFIX + token)
    except CACHE_ERRORS as exc:
        raise AppleUnavailable from exc
    if not won:
        raise TokenRefused("signup_unknown")
    return AppleIdentity(**json.loads(crypto.decrypt(value)))


# ---- the end of a grant -------------------------------------------------------------------------

# The app a row's token was made for is kept with its scopes: Apple wants the same one back.
CLIENT_SCOPE = "client:"


def scopes_for(identity: AppleIdentity) -> list[str]:
    return ["name", "email", CLIENT_SCOPE + identity.client_id]


def revoke_for_deletion(user) -> None:
    """Call before the person's `ConnectedAccount` rows are deleted: ends their Sign in with Apple
    at Apple once the deletion commits (App Review 5.1.1(v), Apple's TN3194).

    Not behind `OAUTH_REVOKE_ON_DISCONNECT` or the sign-in switch: Apple requires it for every
    account that was made with Apple. Never raises: the account is deleted either way."""
    grants: list[tuple[str, str]] = []
    for row in ConnectedAccount.objects.filter(user=user, provider=PROVIDER):
        try:
            client_id = next(
                (s[len(CLIENT_SCOPE) :] for s in row.scopes if s.startswith(CLIENT_SCOPE)),
                client_ids()[0],
            )
            grants.append((crypto.decrypt(row.refresh_token_encrypted), client_id))
        except Exception as exc:  # noqa: BLE001 - must not stop the deletion
            log.error("[apple-signin] revoke outcome=unreadable error=%s", type(exc).__name__)
    if not grants:
        return
    transaction.on_commit(lambda: _spawn(lambda: _revoke_all(grants)), robust=True)


def _spawn(fn: Callable[[], None]) -> None:
    """Off the request thread: a deletion does not wait for Apple. Replaced in tests."""
    threading.Thread(target=fn, daemon=True, name="apple-revoke").start()


def _revoke_all(grants: list[tuple[str, str]]) -> None:
    for refresh_token, client_id in grants:
        revoke(refresh_token, client_id)


def revoke(refresh_token: str, client_id: str) -> bool:
    """Ask Apple to end one grant, a few times. Apple answers 200 also for a token it no longer
    knows. Never raises, and logs no token."""
    if not is_configured():
        log.error("[apple-signin] revoke outcome=not_configured")
        return False
    for attempt in range(REVOKE_ATTEMPTS):
        if attempt:
            time.sleep(REVOKE_PAUSE_SECONDS * attempt)
        try:
            response = requests.post(
                REVOKE_URL,
                data={
                    "client_id": client_id,
                    "client_secret": _client_secret(client_id),
                    "token": refresh_token,
                    "token_type_hint": "refresh_token",
                },
                timeout=TIMEOUT_SECONDS,
                allow_redirects=False,
            )
        except Exception as exc:  # noqa: BLE001 - timeout, DNS, a bad key: try again, then log
            log.warning("[apple-signin] revoke outcome=failed error=%s", type(exc).__name__)
            continue
        if response.status_code == 200:
            log.info("[apple-signin] revoke outcome=revoked")
            return True
        log.warning("[apple-signin] revoke outcome=failed status=%s", response.status_code)
    log.error("[apple-signin] revoke outcome=gave_up")
    return False
