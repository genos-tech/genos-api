"""Sign in with Apple for the Genos phone app (MIP-3489) and, to existing accounts only, for a
browser (MIP-3967: `web_verify`, behind `APPLE_WEB_SIGNIN_ENABLED`; the routes are those of Google
and GitHub).

The app shows Apple's own sheet and sends what Apple gave it here: an identity token, a one-time
authorization code and, the first time only, the person's name. What keeps it safe, and which
function holds it:

* the app first asks for a nonce, which Apple writes into the identity token. A nonce works once
  (`new_nonce`, `verify`), so a token cannot be presented a second time;
* the identity token is checked in full: Apple's signature, the issuer, our app as the audience,
  the expiry and the nonce (`claims_of`);
* the code is exchanged with Apple, and the answer must name the same person (`verify`). The token
  Apple gives back is kept, encrypted, so that deleting the Genos account can end it
  (`revoke_for_deletion`). What is still to be ended is a row until Apple has taken it
  (`retry_revocations`, from the `schedule-tick` cron);
* who may sign in, and when an account may be made, is the rule of Google and GitHub
  (`OAuthCallbackView._find_login`): never joined by the address, and none is made for a person
  Apple gives no address for;
* a permission that no account came from is ended at Apple (`end_unused_grant`), so that Apple
  gives the name and the address again the next time;
* a new person agrees to the terms first. Between the two requests their sign-in waits in the
  cache, encrypted, under a random one-time token (`hold_signup`, `take_signup`).

The views are in `views/common/app_apple_views.py`. Behind `APPLE_APP_SIGNIN_ENABLED`, off by
default; it also needs the app's session (`APP_SESSION_ENABLED`) and a Sign in with Apple key.
The environment is read on every call, so a change needs no restart.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import Callable, Optional

import jwt
import requests
from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from origin.models.common.apple_revocation_models import AppleRevocation
from origin.models.common.user_models import ConnectedAccount
from origin.services import app_sessions, crypto, passkey_challenges
from origin.services.throttles import CACHE_ERRORS, throttle_cache

log = logging.getLogger(__name__)

PROVIDER = "apple"
ISSUER = "https://appleid.apple.com"
AUTHORIZE_URL = "https://appleid.apple.com/auth/authorize"
KEYS_URL = "https://appleid.apple.com/auth/keys"
TOKEN_URL = "https://appleid.apple.com/auth/token"
REVOKE_URL = "https://appleid.apple.com/auth/revoke"

# The Services ID that stands for the website at Apple, grouped there with the app, so Apple
# names a person by the same id in both.
WEB_CLIENT_ID = "dev.genosai.web"

TIMEOUT_SECONDS = 5
# How long Apple's client secret is good for. It is made for one call.
CLIENT_SECRET_SECONDS = 300
# A clock a few seconds off must not refuse a token that was just made.
LEEWAY_SECONDS = 10
# How long a new person has to agree to the terms.
SIGNUP_SECONDS = 600
REVOKE_ATTEMPTS = 3
REVOKE_PAUSE_SECONDS = 2
# The wait before the next try of a revocation, by how many there were; the last one repeats.
REVOKE_WAITS = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=6),
    timedelta(days=1),
)
# How many one cron run sends: with Apple not answering, each costs a timeout, and the run has
# the members' schedules to do in the same five minutes.
REVOKE_BATCH = 5
# One that still waits after this long is an error a person should see.
REVOKE_OVERDUE = timedelta(days=1)
# How long Apple's public keys are trusted before they are fetched again.
KEYS_SECONDS = 3600

_NONCE_PURPOSE = "app_apple"
_SIGNUP_PREFIX = "apple:signup:"
_HELD_PREFIX = "apple:held:"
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
    # When Apple vouched for them (epoch seconds): the time of this sign-in.
    vouched_at: int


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


def web_is_enabled() -> bool:
    """Sign in with Apple in a browser (MIP-3967): its own switch, the same key."""
    switch = os.environ.get("APPLE_WEB_SIGNIN_ENABLED", "").strip().lower()
    return switch in _TRUE and is_configured()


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


class _AppleKeys(jwt.PyJWKClient):
    """Apple's public keys. Whatever goes wrong with fetching or reading them is Apple's trouble
    (`AppleUnavailable`), never taken for a bad token of the person's."""

    def fetch_data(self):
        try:
            data = super().fetch_data()
            jwt.PyJWKSet.from_dict(data)
        except Exception as exc:  # noqa: BLE001 - no answer, not JSON, not a key set
            log.warning("[apple-signin] keys outcome=unusable error=%s", type(exc).__name__)
            raise AppleUnavailable from exc
        return data


def _new_keys() -> _AppleKeys:
    # No `cache_keys`: it remembers each key for as long as the process lives, also one that
    # Apple has withdrawn.
    return _AppleKeys(KEYS_URL, lifespan=KEYS_SECONDS, timeout=TIMEOUT_SECONDS)


_keys = _new_keys()


def _signing_key(token: str):
    try:
        return _keys.get_signing_key_from_jwt(token).key
    except jwt.PyJWTError as exc:
        raise TokenRefused("key_unknown") from exc


def claims_of(token, *, audiences: Optional[tuple[str, ...]] = None) -> dict:
    """The claims of an identity token that Apple signed for one of `audiences` (by default the
    phone app) and that has not expired."""
    if not isinstance(token, str) or not token or len(token) > 8192:
        raise TokenRefused("token_missing")
    key = _signing_key(token)
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=list(client_ids() if audiences is None else audiences),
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


def _exchange(code, client_id: str, *, redirect_uri: Optional[str] = None) -> dict:
    """The authorization code for Apple's tokens. A code works once, for five minutes."""
    if not isinstance(code, str) or not code or len(code) > 2048:
        raise TokenRefused("code_missing")
    # A code from a browser was made for a return address, and Apple wants it named again.
    returned_to = {"redirect_uri": redirect_uri} if redirect_uri else {}
    try:
        response = requests.post(
            TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": _client_secret(client_id),
                "code": code,
                "grant_type": "authorization_code",
                **returned_to,
            },
            timeout=TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        answer = response.json()
    except (requests.RequestException, ValueError, jwt.PyJWTError) as exc:
        log.warning("[apple-signin] token outcome=unreachable error=%s", type(exc).__name__)
        raise AppleUnavailable from exc
    if not isinstance(answer, dict):
        answer = {}
    if response.status_code == 200:
        wanted = ("id_token", "access_token", "refresh_token")
        if all(isinstance(answer.get(name), str) and answer[name] for name in wanted):
            return answer
        log.error("[apple-signin] token outcome=incomplete")
        raise AppleUnavailable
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
    try:
        exchanged = claims_of(tokens["id_token"])
    except TokenRefused as exc:
        # Apple's own answer does not check out: not something the person did.
        log.error("[apple-signin] token outcome=unreadable reason=%s", exc.reason)
        raise AppleUnavailable from exc
    # The code must be the same person's as the token.
    if exchanged["sub"] != claims["sub"]:
        raise TokenRefused("code_of_another_person")
    email = claims.get("email")
    expires_in = tokens.get("expires_in")
    return AppleIdentity(
        sub=claims["sub"],
        client_id=client_id,
        email=email if isinstance(email, str) and email else None,
        email_verified=is_true(claims.get("email_verified")),
        name=_clean_name(name),
        access_token=tokens["access_token"],
        refresh_token=tokens["refresh_token"],
        expires_in=expires_in if isinstance(expires_in, int) else None,
        vouched_at=int(time.time()),
    )


# ---- in a browser (MIP-3967) --------------------------------------------------------------------


def web_nonce(state: str) -> str:
    """What Apple writes into the identity token of one attempt. Apple has no PKCE; this is what
    ties the code that comes back to the state it came back with."""
    return _nonce_text(hashlib.sha256(state.encode()).digest())


def web_verify(*, code, redirect_uri: str, state: str) -> tuple[dict, dict]:
    """`(claims, tokens)` for a code Apple sent to the browser: who it is, proven. Raises
    `TokenRefused` or `AppleUnavailable`; writes nothing."""
    tokens = _exchange(code, WEB_CLIENT_ID, redirect_uri=redirect_uri)
    claims = claims_of(tokens["id_token"], audiences=(WEB_CLIENT_ID,))
    claimed = claims.get("nonce")
    if not isinstance(claimed, str) or not hmac.compare_digest(
        claimed.encode(), web_nonce(state).encode()
    ):
        raise TokenRefused("nonce_mismatch")
    return claims, tokens


def is_true(value) -> bool:
    """Apple sends its yes as a boolean or as the string "true"."""
    return value is True or value == "true"


# ---- a new person, between the two requests -----------------------------------------------------


def hold_signup(identity: AppleIdentity) -> str:
    """Keep a proven sign-in while the person reads the terms. Answers the token that takes it."""
    token = secrets.token_urlsafe(32)
    value = crypto.encrypt(json.dumps(asdict(identity)))
    try:
        cache = throttle_cache(breaker=False)
        stored = cache.add(_SIGNUP_PREFIX + token, value, SIGNUP_SECONDS)
        # Found again by the person, for `with_held_answer` and `end_unused_grant`.
        cache.set(_held_key(identity.sub), value, SIGNUP_SECONDS)
    except CACHE_ERRORS as exc:
        raise AppleUnavailable from exc
    if not stored:
        raise AppleUnavailable
    return token


def _held_key(sub: str) -> str:
    return _HELD_PREFIX + hashlib.sha256(sub.encode()).hexdigest()


def with_held_answer(identity: AppleIdentity) -> AppleIdentity:
    """The sign-in, with the name and the address Apple gave a moment ago to a person who left the
    terms and pressed again: Apple gives the name, and maybe the address, the first time only."""
    if identity.email and identity.name:
        return identity
    try:
        value = throttle_cache(breaker=False).get(_held_key(identity.sub))
    except CACHE_ERRORS as exc:
        raise AppleUnavailable from exc
    if value is None:
        return identity
    held = AppleIdentity(**json.loads(crypto.decrypt(value)))
    if not identity.email:
        identity = replace(identity, email=held.email, email_verified=held.email_verified)
    return replace(identity, name=identity.name or held.name)


def take_signup(token) -> AppleIdentity:
    """The held sign-in, once."""
    if not isinstance(token, str) or not token or len(token) > 128:
        raise TokenRefused("signup_unknown")
    try:
        cache = throttle_cache(breaker=False)
        value = cache.get(_SIGNUP_PREFIX + token)
        # Only the request whose delete removed it goes on.
        won = value is not None and cache.delete(_SIGNUP_PREFIX + token)
        if not won:
            raise TokenRefused("signup_unknown")
        identity = AppleIdentity(**json.loads(crypto.decrypt(value)))
        cache.delete(_held_key(identity.sub))
    except CACHE_ERRORS as exc:
        raise AppleUnavailable from exc
    return identity


# ---- the end of a grant -------------------------------------------------------------------------

# The app a row's token was made for is kept with its scopes: Apple wants the same one back.
CLIENT_SCOPE = "client:"


def scopes_for(identity: AppleIdentity) -> list[str]:
    return ["name", "email", CLIENT_SCOPE + identity.client_id]


def revoke_for_deletion(user) -> None:
    """Call inside the deletion, before the person's `ConnectedAccount` rows are deleted: writes
    down each Sign in with Apple grant to end at Apple (App Review 5.1.1(v), Apple's TN3194). The
    note commits with the deletion, so a restart or Apple being down loses nothing.

    Not behind `OAUTH_REVOKE_ON_DISCONNECT` or the sign-in switch: Apple requires it for every
    account that was made with Apple."""
    waiting = []
    for row in ConnectedAccount.objects.filter(user=user, provider=PROVIDER):
        if not row.refresh_token_encrypted:
            log.error("[apple-signin] revoke outcome=no_token")
            continue
        client_id = next(
            (s[len(CLIENT_SCOPE) :] for s in row.scopes if s.startswith(CLIENT_SCOPE)),
            (client_ids() or ("",))[0],
        )
        waiting.append(
            AppleRevocation(
                refresh_token_encrypted=row.refresh_token_encrypted,
                client_id=client_id,
                ts_next_attempt_at=timezone.now(),
            )
        )
    if not waiting:
        return
    ids = [row.pk for row in AppleRevocation.objects.bulk_create(waiting)]
    # The first try at once; `retry_revocations` has what this one does not finish.
    transaction.on_commit(lambda: _spawn(lambda: _send_first(ids)), robust=True)


def _spawn(fn: Callable[[], None]) -> None:
    """Off the request thread: a deletion does not wait for Apple. Replaced in tests."""

    def run() -> None:
        try:
            fn()
        finally:
            connection.close()  # this thread's own

    threading.Thread(target=run, daemon=True, name="apple-revoke").start()


def _claim(row: AppleRevocation, *, now: datetime) -> bool:
    """Take this one for a try. False when another run took it first."""
    wait = REVOKE_WAITS[min(row.attempts, len(REVOKE_WAITS) - 1)]
    return bool(
        AppleRevocation.objects.filter(
            pk=row.pk, attempts=row.attempts, ts_next_attempt_at__lte=now
        ).update(attempts=row.attempts + 1, ts_next_attempt_at=now + wait)
    )


def _send(row: AppleRevocation, *, attempts: int) -> bool:
    try:
        refresh_token = crypto.decrypt(row.refresh_token_encrypted)
    except Exception as exc:  # noqa: BLE001 - kept: a wrong field key can be put right
        log.error("[apple-signin] revoke outcome=unreadable error=%s", type(exc).__name__)
        return False
    if not revoke(refresh_token, row.client_id, attempts=attempts):
        return False
    AppleRevocation.objects.filter(pk=row.pk).delete()
    return True


def _send_first(ids: list[int]) -> None:
    for row in AppleRevocation.objects.filter(pk__in=ids):
        if _claim(row, now=timezone.now()):
            _send(row, attempts=REVOKE_ATTEMPTS)


def retry_revocations(*, now: Optional[datetime] = None, limit: int = REVOKE_BATCH) -> int:
    """Try each grant that is due, once. Answers how many Apple took. From `schedule_tick`."""
    now = now or timezone.now()
    due = list(
        AppleRevocation.objects.filter(ts_next_attempt_at__lte=now).order_by("ts_next_attempt_at")[
            :limit
        ]
    )
    if not due:
        return 0
    if not is_configured():
        log.error("[apple-signin] revoke outcome=not_configured waiting=%d", len(due))
        return 0
    taken = sum(1 for row in due if _claim(row, now=now) and _send(row, attempts=1))
    overdue = AppleRevocation.objects.filter(ts_created_at__lt=now - REVOKE_OVERDUE).count()
    if overdue:
        log.error("[apple-signin] revoke outcome=overdue count=%d", overdue)
    return taken


def end_unused_grant(*, sub: str, refresh_token: str, client_id: str) -> None:
    """End a permission at Apple unless an account signs in with this Apple Account, or its
    sign-up in the phone app waits for the terms (MIP-4042).

    One try, before the person gets their answer, and no row for a later one: by then they may
    have signed up, and it would end the permission of their account. If it fails, a sign-up
    without an address is refused and lands here again."""
    if ConnectedAccount.objects.filter(provider=PROVIDER, provider_user_id=sub).exists():
        return
    try:
        if throttle_cache(breaker=False).get(_held_key(sub)) is not None:
            return
    except CACHE_ERRORS as exc:
        log.warning("[apple-signin] unused_grant outcome=kept error=%s", type(exc).__name__)
        return
    if not revoke(refresh_token, client_id, attempts=1):
        log.warning("[apple-signin] unused_grant outcome=still_standing")


def revoke(refresh_token: str, client_id: str, *, attempts: int = REVOKE_ATTEMPTS) -> bool:
    """Ask Apple to end one grant. Apple answers 200 also for a token it no longer knows. Never
    raises, and logs no token."""
    if not is_configured():
        log.error("[apple-signin] revoke outcome=not_configured")
        return False
    for attempt in range(attempts):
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
    log.warning("[apple-signin] revoke outcome=gave_up attempts=%d", attempts)
    return False
