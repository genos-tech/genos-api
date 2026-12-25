"""The session of the Genos phone app (MIP-3484).

An app has no use for the web's refresh cookie, so it gets a renewal token of its own kind and
keeps it in the device's key store. The access token next to it is the same as the web's.

The renewal token is a random string that names its session and is signed. It is not a JWT, so no
code that reads the web's tokens can read it, and a web token does not have its shape. The server
stores a hash. Which function holds which rule:

* every renewal makes a new token, and one that was replaced ends the session when it comes back
  (`renew`);
* a phone loses answers, so a token is replaced only when there is proof that the app got the next
  one: it renewed with it, or used the access token that came with it (`_now_holds`). Until then
  the old token works, and so does each new one made from it. The first new one proven is the one
  that counts. The others are dropped (`_drop`): one of them ends the session too, under a name of
  its own in the security log, because an app that renewed twice at once can cause it;
* the security log also says when the access token of a dropped renewal is used (`note_delivered`);
* the session ends with the account's other sessions: a new password, a raised token version, an
  account that is closed (`_still_open`);
* a person can see their signed-in phones and sign them out (`signed_in`, `sign_out`);
* it ends when unused for `IDLE`, and `LONGEST` after the sign-in in any case;
* "this session is over" (`SessionOver`) is an answer of its own. The app signs the person out on
  that one only, so nothing else may be reported as it.

The app's views are in `views/common/app_session_views.py`, those of the Settings page in
`views/common/signed_in_phones_views.py`. Behind `APP_SESSION_ENABLED`, off by default.
Only signing out works without it.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from django.conf import settings
from django.core import signing
from django.db import Error as DatabaseError
from django.db import transaction
from django.utils import timezone
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import AccessToken

from origin.models.common.app_session_models import AppSession
from origin.services import huddles, security_events, throttles
from origin.services.realtime_push import push_user_disconnect
from origin.services.recent_auth import AUTH_TIME_CLAIM
from origin.services.session_auth import (
    APP_GENERATION_CLAIM,
    FAMILY_CLAIM,
    VERSION_CLAIM,
    session_is_current,
)

logger = logging.getLogger(__name__)

# Longer than the web's 7 days: a phone can be signed out in Settings (`sign_out`), MIP-3538.
IDLE = timedelta(days=30)
LONGEST = timedelta(days=180)
# A copy of a request can arrive after the token in it was replaced. Within this time it is turned
# away without ending the session.
LATE_COPY = timedelta(seconds=60)
# New tokens kept for one that is not replaced yet. An app whose answers get lost holds one of the
# last ones, if any.
MAX_SUCCESSORS = 5
# Dropped tokens a session remembers, the newest ones.
MAX_DROPPED = 20

_SALT = "genos.app-session.v1"
# session id . 256 random bits : signature
_SHAPE = re.compile(r"([0-9a-f]{32})\.[A-Za-z0-9_-]{43}:[A-Za-z0-9_-]{43}")


def is_enabled() -> bool:
    return bool(getattr(settings, "APP_SESSION_ENABLED", False))


@dataclass(frozen=True)
class Tokens:
    access: str
    expires_in: int
    renewal_token: str


class SessionOver(Exception):
    """The session has ended or never was. `reason` is for the log. `person` is whose session this
    token ended, when it was one that no longer counts: `REUSED` or `CROSSED`."""

    REUSED = "reused"  # it was replaced
    CROSSED = "crossed"  # it was dropped: another one made from the same token arrived first

    def __init__(self, reason: str, *, person=None):
        super().__init__(reason)
        self.reason = reason
        self.person = person


class TryAgain(Exception):
    """This request changes nothing, and the session goes on."""


# ---- the renewal token -------------------------------------------------------------------------


def _signer() -> signing.Signer:
    return signing.Signer(salt=_SALT)


def _new_token(session_id: uuid.UUID) -> str:
    return _signer().sign(f"{session_id.hex}.{secrets.token_urlsafe(32)}")


def _session_id(token) -> Optional[uuid.UUID]:
    """The session a token names, or None when it does not look like one of ours."""
    match = _SHAPE.fullmatch(token) if isinstance(token, str) else None
    return uuid.UUID(match.group(1)) if match else None


def _made_here(token: str) -> bool:
    try:
        _signer().unsign(token)
    except signing.BadSignature:
        return False
    return True


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _is(token: str, stored_hash: str) -> bool:
    return hmac.compare_digest(_hash(token), stored_hash)


# ---- the session -------------------------------------------------------------------------------


def _same_password(session: AppSession) -> bool:
    """Whether the password is the one of the sign-in, also after a change of the server's key."""
    user = session.user
    known = (user.get_session_auth_hash(), *user.get_session_auth_fallback_hash())
    return any(hmac.compare_digest(session.password_stamp, stamp) for stamp in known)


def _expiry(now: datetime, created: datetime) -> datetime:
    return min(now + IDLE, created + LONGEST)


def _still_open(session: AppSession, now: datetime) -> bool:
    user = session.user
    claims = {VERSION_CLAIM: session.token_version, FAMILY_CLAIM: session.id.hex}
    return (
        session.expires_at > now
        and user.is_active
        and not user.is_deleted
        and _same_password(session)
        and session_is_current(user, claims)
    )


def _tokens(session: AppSession, renewal_token: str) -> Tokens:
    access = AccessToken.for_user(session.user)
    access[FAMILY_CLAIM] = session.id.hex
    access[VERSION_CLAIM] = session.token_version
    access[APP_GENERATION_CLAIM] = session.generation
    if session.ts_authenticated_at:
        # The moment of the sign-in, however often the session was renewed since.
        access[AUTH_TIME_CLAIM] = int(session.ts_authenticated_at.timestamp())
    lifetime = int(api_settings.ACCESS_TOKEN_LIFETIME.total_seconds())
    return Tokens(str(access), lifetime, renewal_token)


def start(user, *, client_id: str, authenticated_at: Optional[datetime] = None) -> Tokens:
    """Open a session for a person who has just finished signing in."""
    now = timezone.now()
    session_id = uuid.uuid4()
    token = _new_token(session_id)
    session = AppSession.objects.create(
        id=session_id,
        user=user,
        client_id=client_id,
        token_version=user.token_version,
        password_stamp=user.get_session_auth_hash(),
        ts_authenticated_at=authenticated_at,
        held_hash=_hash(token),
        ts_created_at=now,
        ts_renewed_at=now,
        expires_at=_expiry(now, now),
    )
    return _tokens(session, token)


def renew(token) -> Tokens:
    """Swap a renewal token for a new one and a new access token. Raises `SessionOver` or
    `TryAgain`."""
    session_id = _session_id(token)
    if session_id is None:
        raise SessionOver("malformed")
    # An exception inside the block would undo the delete, so the block only decides.
    with transaction.atomic():
        # The lock puts two renewals of one session one after the other.
        session = (
            AppSession.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(pk=session_id)
            .first()
        )
        outcome = _renew_locked(session, token)
    if isinstance(outcome, SessionOver) and outcome.person is not None:
        _remember_signed_out(session_id.hex)  # two hold it: neither goes on
    if isinstance(outcome, Exception):
        raise outcome
    return outcome


def _generation_of(session: AppSession, token: str) -> Optional[int]:
    """The renewal that made `token`, when it is one that has not been proven to have arrived."""
    return next((made for made, stored in session.successors if _is(token, stored)), None)


def _drop(session: AppSession, successors: list) -> None:
    session.dropped = [*session.dropped, *successors][-MAX_DROPPED:]


def _now_holds(session: AppSession, generation: int, now: datetime) -> None:
    """The app has shown that it got the token of this renewal: the one before is replaced."""
    session.replaced_hash = session.held_hash
    session.ts_replaced_at = now
    session.held_hash = dict(session.successors)[generation]
    _drop(session, [entry for entry in session.successors if entry[0] != generation])
    session.successors = []


def _renew_locked(session: Optional[AppSession], token: str) -> Tokens | Exception:
    if session is None:
        return SessionOver("unknown")
    now = timezone.now()
    is_held = _is(token, session.held_hash)
    arrived = None if is_held else _generation_of(session, token)
    if not is_held and arrived is None and not _made_here(token):
        # The id of a session is no secret. It alone must not be enough to end one.
        return SessionOver("forged")
    if not _still_open(session, now):
        session.delete()
        return SessionOver("ended")
    if arrived is not None:
        _now_holds(session, arrived, now)
    elif not is_held:
        if _is(token, session.replaced_hash) and now - session.ts_replaced_at <= LATE_COPY:
            return TryAgain()
        # Two hold a token of this session, and there is no telling who is who.
        crossed = any(_is(token, stored) for _, stored in session.dropped)
        user = session.user
        session.delete()
        return SessionOver(
            SessionOver.CROSSED if crossed else SessionOver.REUSED,
            person=user,
        )

    new = _new_token(session.id)
    session.generation += 1
    _drop(session, session.successors[: 1 - MAX_SUCCESSORS])
    session.successors = [
        *session.successors[1 - MAX_SUCCESSORS :],
        [session.generation, _hash(new)],
    ]
    session.password_stamp = session.user.get_session_auth_hash()  # with the server's key of today
    session.ts_renewed_at = now
    session.expires_at = _expiry(now, session.ts_created_at)
    session.save()
    return _tokens(session, new)


def end(token):
    """Sign out. Any token the session ever had will do: the app may hold one whose replacement was
    lost. Answers the person, or None when there was nothing to end."""
    session_id = _session_id(token)
    if session_id is None:
        return None
    with transaction.atomic():
        session = (
            AppSession.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(pk=session_id)
            .first()
        )
        if session is None or not (_is(token, session.held_hash) or _made_here(token)):
            return None
        session.delete()
    _remember_signed_out(session_id.hex)
    return session.user


# ---- for the person, in Settings ---------------------------------------------------------------


def signed_in(user) -> list[AppSession]:
    """The phones this person is signed in on, the last used first."""
    now = timezone.now()
    return [s for s in _of(user).order_by("-ts_renewed_at") if _still_open(s, now)]


def sign_out(user, session_id: Optional[uuid.UUID] = None) -> int:
    """End one session of this person, or all of them. Answers how many were still open."""
    with transaction.atomic():
        rows = _of(user).select_for_update(of=("self",))
        if session_id is not None:
            rows = rows.filter(pk=session_id)
        sessions, now = list(rows), timezone.now()
        AppSession.objects.filter(pk__in=[s.pk for s in sessions]).delete()
    for session in sessions:
        _remember_signed_out(session.id.hex)
    if sessions:
        # Closes every open socket of this person. Sockets looks at the token only when it opens: the
        # web and the other phones come back by themselves, a phone signed out here does not.
        push_user_disconnect(user.pk)
        # And takes them out of calls, as ending other sessions does (MIP-3531).
        huddles.after_sessions_ended(user.pk)
    return sum(_still_open(session, now) for session in sessions)


def _of(user):
    return AppSession.objects.filter(user=user).select_related("user")


def _signed_out_key(family: str) -> str:
    return f"app_session_out:{family}"


def _remember_signed_out(family: str) -> None:
    """The renewal token is worth nothing without the row, but an access token lives on. For as long
    as one can, every request that carries one is asked about (`was_signed_out`)."""
    lifetime = int(api_settings.ACCESS_TOKEN_LIFETIME.total_seconds())
    try:
        throttles.throttle_cache(breaker=False).set(_signed_out_key(family), 1, lifetime)
    except throttles.CACHE_ERRORS:
        logger.warning("app session: signed out, and the access token runs until it expires")


def was_signed_out(access_token) -> bool:
    """Whether this app signed out, was signed out in Settings, or two held its session. Without the cache it is no, and the app finds
    out when it renews. Only asked for the tokens of an app."""
    try:
        return bool(throttles.throttle_cache().get(_signed_out_key(access_token.get(FAMILY_CLAIM))))
    except throttles.CACHE_ERRORS as exc:
        if not isinstance(exc, throttles.CacheDown):
            throttles._trip_breaker()
        return False


# ---- proof that the app has the new token ------------------------------------------------------

# What this process has written down already, so a request costs a look in a set and not a query.
_noted: set[tuple[str, int]] = set()
_NOTED_MAX = 10_000


def note_delivered(access_token, user) -> None:
    """An access token of an app was used, so the renewal token of the same answer arrived too.
    Called for every request that carries one (`session_auth`); looks once for each renewal.

    The request does not depend on it: it never raises for the database and never waits for a row.
    What could not be done now is left for the next request."""
    family = access_token.get(FAMILY_CLAIM)
    generation = access_token.get(APP_GENERATION_CLAIM)
    key = (family, generation)
    if key in _noted:
        return
    try:
        session = AppSession.objects.filter(pk=family).first()
        if session is not None and generation in dict(session.successors):
            session = _write_down_arrival(family, generation)
            if session is None:
                return
    except DatabaseError:
        logger.exception("app session: could not note that a token arrived")
        return
    if session is not None and generation in dict(session.dropped):
        security_events.note_dropped_app_token(user, family, generation)
    if len(_noted) >= _NOTED_MAX:
        _noted.clear()
    _noted.add(key)


def _write_down_arrival(session_id: str, generation: int) -> Optional[AppSession]:
    """The session with this renewal noted, or None when somebody else has the row locked."""
    with transaction.atomic():
        session = (
            AppSession.objects.select_for_update(skip_locked=True).filter(pk=session_id).first()
        )
        # It may have been noted between the look and the lock.
        if session is not None and generation in dict(session.successors):
            _now_holds(session, generation, timezone.now())
            session.save(
                update_fields=[
                    "held_hash",
                    "successors",
                    "dropped",
                    "replaced_hash",
                    "ts_replaced_at",
                ]
            )
    return session
