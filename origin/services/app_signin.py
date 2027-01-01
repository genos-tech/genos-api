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
* a person with no account yet gets one only when they press Continue (`issue_code`);
* a connect's start link opens one browser flow, once (`spend_ticket`);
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
import json
import logging
import re
import secrets
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Callable, Optional
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing
from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone

from origin.models.common.app_signin_models import AppSignInGrant, AppSignInUsedTicket

logger = logging.getLogger(__name__)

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

# The return over https of the Mac app (MIP-4061) and the phone app (MIP-4112). Apple's sign-in
# window hands this address only to an app that the site's link file names for it. The same address
# is in genos-frontend and in the apps.
HTTPS_RETURN_URI = "https://genosai.dev/oauth/app/return"
DESKTOP = "desktop"

# How an app gets its session (`views/common/app_signin_views.SESSION_MAKERS`).
SESSION_WEB_COOKIE = "web_cookie"
SESSION_APP = "app_session"

# The phone app's `client_id`.
PHONE = "phone"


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
        NativeApp(DESKTOP, ("dev.genosai.desktop:/oauth",), SESSION_WEB_COOKIE),
        # Keeps a renewal token of its own (`services/app_sessions.py`). While that is switched
        # off, a phone sign-in is refused at the start.
        NativeApp(PHONE, ("dev.genosai.app:/oauth",), SESSION_APP),
    )
}

# BASE64URL(SHA256(verifier)) without padding is always 43 characters.
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_APP_STATE = re.compile(r"[A-Za-z0-9._~-]{16,256}")
# What `new_secret` makes: the code and the browser's cookie. Anything else is refused before it
# is hashed, because not every string a caller can send can be encoded.
_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")


def is_enabled() -> bool:
    return bool(getattr(settings, "APP_BROWSER_SIGNIN_ENABLED", False))


# The switch of each app's https return, in `settings`.
_HTTPS_RETURN_SWITCH = {DESKTOP: "APP_SIGNIN_MAC_RETURN", PHONE: "APP_SIGNIN_PHONE_RETURN"}


def https_return(client_id: str) -> str:
    """ "on" or "required" (see the two settings), else "" for off."""
    value = getattr(settings, _HTTPS_RETURN_SWITCH[client_id], "")
    return value if value in ("on", "required") else ""


def offered_return(client_id: str) -> Optional[str]:
    """The https return an app may use now, or None."""
    return HTTPS_RETURN_URI if https_return(client_id) else None


def _allowed_addresses(app: NativeApp) -> tuple[str, ...]:
    offered = offered_return(app.client_id)
    return (*app.redirect_uris, offered) if offered else app.redirect_uris


def is_old_return(app: "AppRequest", user_agent: str) -> bool:
    """A browser about to be sent back to an app's own address form where the https return is
    required. For the desktop app that is a browser on a Mac, judged from the browser that runs the
    sign-in: Windows and Linux keep the old form. For the phone app it is every browser, because
    another app on a phone or a Mac could ask for the old form in its name."""
    return (
        https_return(app.client_id) == "required"
        and app.redirect_uri != HTTPS_RETURN_URI
        and (app.client_id == PHONE or "Macintosh" in user_agent)
    )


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
    if text("redirect_uri") not in _allowed_addresses(app):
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
    payload = {"app": asdict(app), "nonce": secrets.token_urlsafe(16), **values}
    return signing.dumps(payload, salt=_TICKET_SALT)


def read_ticket(ticket) -> Optional[dict]:
    try:
        return signing.loads(ticket, salt=_TICKET_SALT, max_age=STATE_SECONDS)
    except signing.BadSignature:  # includes SignatureExpired
        return None


def spend_ticket(ticket: dict) -> bool:
    """Record that a start link has been used. False when it already was, or when that cannot be
    recorded: then nothing is started.

    A link stands for one press of the button in the app, so it opens one browser flow. The
    database's primary key decides, which holds with any number of server processes; a cache may
    be flushed while a link is still young enough to be read.
    """
    now = timezone.now()
    try:
        with transaction.atomic():
            AppSignInUsedTicket.objects.filter(expires_at__lt=now).delete()
            AppSignInUsedTicket.objects.create(
                ticket_hash=sha256_hex(ticket["nonce"]),
                expires_at=now + timedelta(seconds=STATE_SECONDS),
            )
    except IntegrityError:
        return False  # used already
    except DatabaseError as exc:
        # The class only: the text of a database error can quote the row.
        logger.error("app sign-in start link could not be recorded: %s", type(exc).__name__)
        return False
    return True


# ---- the browser's cookie --------------------------------------------------------------------


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def bind_cookie(request) -> str:
    value = request.COOKIES.get(BIND_COOKIE) or ""
    return value if _SECRET.fullmatch(value) else ""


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


def create_grant(
    *, kind: str, user, state_payload: dict, provider_code="", params=None, new_account=None
):
    """The provider confirmed the person; the page may now ask them. `user` is None for a person
    with no account yet: then `new_account` holds what Continue needs to make it."""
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
        new_account=json.dumps(new_account) if new_account else "",
        user_stamp=user_stamp(user) if user else "",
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


def shown_account(grant: AppSignInGrant) -> dict:
    """The name and address the page shows for a request."""
    if grant.user_id:
        return {"name": grant.user.username, "email": grant.user.email}
    new = json.loads(grant.new_account)
    return {"name": new["name"], "email": new["address"]}


def issue_code(
    grant: AppSignInGrant, bind: str, *, make_account: Optional[Callable] = None
) -> Optional[str]:
    """Continue was pressed: the address that takes the code to the app. None when somebody was
    faster (a second click, another tab). The row is locked while it is decided, so there is never
    a second code.

    A request with no account yet gets it here, from `make_account(grant)`, in the same
    transaction as the code. It answers None when the rules no longer allow one; the request is
    then over.
    """
    code = new_secret()
    with transaction.atomic():
        row = _undecided(bind).select_for_update().filter(pk=grant.pk).first()
        if row is None:
            return None
        made = {}
        if row.user_id is None:
            user = make_account(row)
            if user is None:
                row.delete()
                return None
            made = {"user": user, "user_stamp": user_stamp(user), "new_account": ""}
        AppSignInGrant.objects.filter(pk=row.pk).update(
            code_hash=sha256_hex(code),
            expires_at=timezone.now() + timedelta(seconds=CODE_SECONDS),
            **made,
        )
    return _app_url(row, code=code)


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
    if not code:
        raise CodeRefused("code_missing")
    if not _SECRET.fullmatch(code):
        raise CodeRefused("code_malformed")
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
