"""Sign in through the normal browser and return to a Genos app with a one-time code (MIP-3495).

OAuth for native apps (RFC 8252) with PKCE (RFC 7636), where Genos is the server and its own
phone and desktop apps are the clients. The flow, in one breath: the app opens the browser with a
hash of a secret only it holds; the person signs in at Google or GitHub; a Genos page asks "send
this account to this app?"; the browser goes to the app's fixed address with a code; the app swaps
code + secret for a session.

What keeps it safe, and which function holds it:

* a code goes only to an address on the list below, exactly as written (`parse_app_request`);
* it is random, stored as a hash, lives `CODE_SECONDS` and is deleted by the first request that
  presents it, right or wrong (`claim`);
* it is worth nothing without the secret of the app that started (`claim`, PKCE S256 only);
* it is made only when the person pressed Continue, in the browser that went through the provider,
  for the request that was on the screen (`issue_code`);
* it is delivered only by that browser, to an app on that same device. There is no polling and no
  code to read out or type, so a link sent to someone else brings nothing back to the sender.

The views are in `views/common/app_signin_views.py`; the provider's callback is shared with the
web flow (`views/common/oauth_views.py`). Behind `APP_BROWSER_SIGNIN_ENABLED`, off by default.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Optional
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone

from origin.models.common.app_signin_models import AppSignInGrant

# From the app opening the browser to the provider sending it back.
STATE_SECONDS = 600
# How long the page may wait for Continue or Cancel. Under the ten minutes a provider's own code
# lives, which a connect still has to exchange after this.
PENDING_SECONDS = 300
CODE_SECONDS = 60

# Salts of their own: a web state is not valid here, and one of these is not valid there.
_STATE_SALT = "oauth-app-state"
_TICKET_SALT = "oauth-app-connect-ticket"

# The browser's proof that it is the one that started. Its own name, so an app flow and a web flow
# in one browser do not overwrite each other. The path covers the provider callback and the page's
# two calls.
BIND_COOKIE = "app_signin_bind"
BIND_COOKIE_PATH = "/api/v2/oauth/"

# How an app gets its session (`views/common/app_signin_views.SESSION_MAKERS`).
SESSION_WEB_COOKIE = "web_cookie"
SESSION_APP = "app_session"


@dataclass(frozen=True)
class NativeApp:
    client_id: str
    # Complete addresses, compared as a whole. The scheme is our domain reversed (RFC 8252 7.1).
    redirect_uris: tuple[str, ...]
    session: str


# Every app that may start this flow. A public client: the id proves nothing, it only selects.
NATIVE_APPS: dict[str, NativeApp] = {
    app.client_id: app
    for app in (
        # Shows genosai.dev, so it uses the normal web session.
        NativeApp("desktop", ("dev.genosai.desktop:/oauth",), SESSION_WEB_COOKIE),
        # Its session is MIP-3484. Until that registers a maker, a phone sign-in is refused at
        # the start.
        NativeApp("phone", ("dev.genosai.app:/oauth",), SESSION_APP),
    )
}

# BASE64URL(SHA256(verifier)) without padding is always 43 characters.
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_APP_STATE = re.compile(r"[A-Za-z0-9._~-]{16,256}")


def is_enabled() -> bool:
    return bool(getattr(settings, "APP_BROWSER_SIGNIN_ENABLED", False))


class AppRequestError(Exception):
    """What the app sent cannot start a sign-in. `reason` is a fixed word."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class AppRequest:
    client_id: str
    redirect_uri: str
    code_challenge: str
    app_state: str


def parse_app_request(data) -> AppRequest:
    """Check what an app sent to start (query string or JSON body)."""

    def text(name: str) -> str:
        value = data.get(name)
        return value if isinstance(value, str) else ""

    app = NATIVE_APPS.get(text("client_id"))
    if app is None:
        raise AppRequestError("unknown_app")
    if text("redirect_uri") not in app.redirect_uris:
        raise AppRequestError("redirect_uri_not_allowed")
    # "plain" would put the secret itself in the browser's address bar.
    if text("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(text("code_challenge")):
        raise AppRequestError("code_challenge_required")
    if not _APP_STATE.fullmatch(text("state")):
        raise AppRequestError("state_required")
    return AppRequest(app.client_id, text("redirect_uri"), text("code_challenge"), text("state"))


# ---- signed values that travel through the browser -------------------------------------------


def sign_state(app: AppRequest, **values) -> str:
    payload = {"app": asdict(app), "nonce": secrets.token_urlsafe(16), **values}
    return signing.dumps(payload, salt=_STATE_SALT)


def read_state(state) -> Optional[dict]:
    """The payload of an app flow's state, or None when it is not one (a web state, a forgery).
    An app state that is too old comes back as `{"expired": True}`."""
    if not isinstance(state, str) or not state:
        return None
    try:
        return signing.loads(state, salt=_STATE_SALT, max_age=STATE_SECONDS)
    except signing.SignatureExpired:
        return {"expired": True}
    except signing.BadSignature:
        return None


def sign_ticket(app: AppRequest, **values) -> str:
    """A connect starts with the app's access token, which a browser cannot carry. The ticket takes
    who started, and what, to the browser's first request."""
    return signing.dumps({"app": asdict(app), **values}, salt=_TICKET_SALT)


def read_ticket(ticket) -> Optional[dict]:
    try:
        return signing.loads(ticket, salt=_TICKET_SALT, max_age=STATE_SECONDS)
    except signing.BadSignature:  # includes SignatureExpired
        return None


# ---- the browser's cookie --------------------------------------------------------------------


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def bind_cookie(request) -> str:
    return request.COOKIES.get(BIND_COOKIE) or ""


def bind_matches(request, state_payload: dict) -> bool:
    cookie = bind_cookie(request)
    expected = state_payload.get("bind")
    if not cookie or not isinstance(expected, str):
        return False
    return hmac.compare_digest(sha256_hex(cookie), expected)


def set_bind_cookie(response, value: str) -> None:
    response.set_cookie(
        BIND_COOKIE,
        value,
        max_age=STATE_SECONDS + PENDING_SECONDS,
        httponly=True,
        secure=settings.AUTH_COOKIE_SECURE,
        samesite=settings.AUTH_COOKIE_SAMESITE,
        path=BIND_COOKIE_PATH,
    )


def clear_bind_cookie(response) -> None:
    response.delete_cookie(
        BIND_COOKIE, path=BIND_COOKIE_PATH, samesite=settings.AUTH_COOKIE_SAMESITE
    )


# ---- the row -----------------------------------------------------------------------------------


def user_stamp(user) -> str:
    """Changes when the person's sessions end: a password change or reset, "sign out everywhere".
    A code made before that must not open a session after it."""
    return sha256_hex(f"{user.token_version}:{user.get_session_auth_hash()}")


def create_grant(*, kind: str, user, state_payload: dict, provider_code="", params=None):
    """The provider confirmed the person; the page may now ask them."""
    now = timezone.now()
    app = state_payload["app"]
    # Whatever nobody came back for goes with the next sign-in; `prune_housekeeping` has the rest.
    AppSignInGrant.objects.filter(expires_at__lt=now).delete()
    # Two callbacks of one sign-in at the same moment: one question is left.
    AppSignInGrant.objects.filter(bind_hash=state_payload["bind"]).delete()
    return AppSignInGrant.objects.create(
        kind=kind,
        user=user,
        provider=state_payload["provider"],
        client_id=app["client_id"],
        redirect_uri=app["redirect_uri"],
        code_challenge=app["code_challenge"],
        app_state=app["app_state"],
        bind_hash=state_payload["bind"],
        provider_code=provider_code,
        params=params or {},
        user_stamp=user_stamp(user),
        ts_authenticated_at=now,
        expires_at=now + timedelta(seconds=PENDING_SECONDS),
    )


def _undecided(bind: str):
    return AppSignInGrant.objects.filter(
        bind_hash=sha256_hex(bind), code_hash__isnull=True, expires_at__gt=timezone.now()
    )


def pending_grant(bind: str) -> Optional[AppSignInGrant]:
    """What this browser is being asked, if anything."""
    if not bind:
        return None
    return _undecided(bind).select_related("user").first()


def issue_code(grant: AppSignInGrant, bind: str) -> Optional[str]:
    """Continue was pressed: the address that takes the code to the app. None when somebody was
    faster (a second click, another tab). One UPDATE decides, so there is never a second code."""
    code = new_secret()
    changed = (
        _undecided(bind)
        .filter(pk=grant.pk)
        .update(
            code_hash=sha256_hex(code),
            expires_at=timezone.now() + timedelta(seconds=CODE_SECONDS),
        )
    )
    return _app_url(grant, code=code) if changed else None


def decline(grant: AppSignInGrant, bind: str) -> Optional[str]:
    """Cancel was pressed: the address that tells the app. No code was ever made."""
    deleted, _ = _undecided(bind).filter(pk=grant.pk).delete()
    return _app_url(grant, error="access_denied") if deleted else None


def _app_url(grant: AppSignInGrant, **params) -> str:
    return f"{grant.redirect_uri}?{urlencode({**params, 'state': grant.app_state})}"


class CodeRefused(Exception):
    """The code does not open anything. `reason` is for the log and the audit trail; the caller is
    only told that it did not work. `grant` is set when the code itself was real."""

    def __init__(self, reason: str, grant: Optional[AppSignInGrant] = None):
        super().__init__(reason)
        self.reason = reason
        self.grant = grant


def challenge_of(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def claim(data, *, kind: str) -> AppSignInGrant:
    """Take the row a code belongs to, once. Raises `CodeRefused`.

    The row is locked and deleted in one transaction before anything about it is judged, so two
    requests with one code cannot both win, and a wrong secret costs the code.
    """

    def text(name: str) -> str:
        value = data.get(name)
        return value if isinstance(value, str) else ""

    code = text("code")
    if not code or len(code) > 128:
        raise CodeRefused("code_missing")
    with transaction.atomic():
        grant = (
            AppSignInGrant.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(code_hash=sha256_hex(code))
            .first()
        )
        if grant is None:
            raise CodeRefused("code_unknown")
        AppSignInGrant.objects.filter(pk=grant.pk).delete()

    if grant.expires_at <= timezone.now():
        raise CodeRefused("code_expired", grant)
    if grant.kind != kind:
        raise CodeRefused("code_wrong_kind", grant)
    if text("client_id") != grant.client_id or text("redirect_uri") != grant.redirect_uri:
        raise CodeRefused("code_wrong_app", grant)
    verifier = text("code_verifier")
    if not _VERIFIER.fullmatch(verifier) or not hmac.compare_digest(
        challenge_of(verifier), grant.code_challenge
    ):
        raise CodeRefused("code_wrong_verifier", grant)
    if not hmac.compare_digest(user_stamp(grant.user), grant.user_stamp):
        raise CodeRefused("sessions_ended", grant)
    return grant
