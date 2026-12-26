"""OAuth flow endpoints.

Two flows, generalized over provider:

  GET /api/v2/oauth/{provider}/initiate/?intent=login|connect&next=<path>
    → 302 to the provider's consent screen.

  GET /api/v2/oauth/{provider}/callback/?code=...&state=...
    → exchange code, fetch profile, create/sign-in user (intent=login) OR
      attach the ConnectedAccount to the current user (intent=connect),
      then 302 to the frontend bounce page.

Plus three connection-management endpoints:

  GET    /api/v2/integrations/me/            — list current user's ConnectedAccounts
  DELETE /api/v2/integrations/account/{id}/  — disconnect one specific account
  DELETE /api/v2/integrations/{provider}/    — legacy by-provider disconnect

A user may hold several accounts for a multi-account provider (Google),
so "disconnect" has to name *which* one — hence the by-id route. Either
route refuses to delete the row the user signs in with.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass, fields, replace
from datetime import timedelta
from typing import Optional
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.http import HttpResponseRedirect
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import permissions, status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from origin.models.common.app_signin_models import AppSignInKind
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.user_models import MULTI_ACCOUNT_PROVIDERS, ConnectedAccount
from origin.services import (
    app_signin,
    apple_signin,
    crypto,
    first_month_trial,
    github_app,
    github_app_link,
    mfa,
    recent_auth,
    signin_notice,
    signup_consent,
    start_here_note,
)
from origin.services.oauth import revoke
from origin.services.oauth.base import FlowIntent, OAuthProvider, ProviderProfile, TokenResponse
from origin.services.oauth.registry import get_provider, supported_provider_names
from origin.services.security_events import record_security_event
from origin.services.session_tokens import SessionRefreshToken
from origin.services.throttles import AuthThrottle
from origin.views.common.object_body import ObjectBodyMixin

from .auth_views import OAuthCallbackThrottle, _set_refresh_cookie

logger = logging.getLogger(__name__)
User = get_user_model()


# State token has a short TTL — the user has at most this long between
# clicking "Sign in with Google" and finishing consent.
STATE_TOKEN_MAX_AGE_SECONDS = 600
STATE_SALT = "oauth-state"


def _redirect_uri(provider_name: str) -> str:
    """Build the callback URL that must match what's registered in the
    provider's OAuth app config."""
    return f"{settings.BACKEND_BASE_URL}/api/v2/oauth/{provider_name}/callback/"


def _frontend_success_url(*, next_path: str) -> str:
    """Frontend bounce page. The fragment names only where to go next: no credential
    travels in a URL anyone could forge (MIP-2219). The bounce page gets its access token by
    refreshing with the httpOnly refresh cookie the callback sets on this same response.

    Default fallback is `/jointeam` — new OAuth users have no team yet
    and any `/workspace/*` destination would immediately fire team-
    scoped requests with an empty `teamId`, blowing up the backend.
    """
    next_safe = _safe_next(next_path, "/jointeam")
    fragment = urlencode({"next": next_safe})
    return f"{settings.FRONTEND_BASE_URL}/oauth/success#{fragment}"


def _refusal_params(reason: str, primary: Optional[str], also: tuple[str, ...]) -> dict:
    """What a refusal page is told. `primary` keeps its one value, so a web build that does not
    read `also` still names a way that works. Empty values are left out."""
    if primary == "apple" and not apple_signin.web_is_enabled():
        primary = None  # the web has no Apple button to send the person to
    params = {"error": reason, "primary": primary, "also": ",".join(also)}
    return {name: value for name, value in params.items() if value}


def _frontend_failure_url(
    *, reason: str, primary: Optional[str] = None, also: tuple[str, ...] = ()
) -> str:
    params = _refusal_params(reason, primary, also)
    return f"{settings.FRONTEND_BASE_URL}/oauth/success?{urlencode(params)}"


def app_page_url(
    *, reason: Optional[str] = None, primary: Optional[str] = None, also: tuple[str, ...] = ()
) -> str:
    """The browser page of a sign-in that was started in a Genos app (MIP-3495): it asks the
    person, or with a `reason` says why it stopped. It carries no credential and no address."""
    query = urlencode(_refusal_params(reason, primary, also))
    return f"{settings.FRONTEND_BASE_URL}/oauth/app{'?' + query if query else ''}"


@dataclass(frozen=True)
class _NewAccount:
    """A provider identity with no account yet that may have one: what was agreed to."""

    accepted_at: object
    terms_version: str


# Apple gave no address for a person with no account yet.
NO_ADDRESS_REASON = "email_missing"


def _new_identity(provider_name: str, profile: ProviderProfile) -> tuple[str, str]:
    """The address and the name a new account gets."""
    email = profile.email or f"{provider_name}_{profile.provider_user_id}@noemail.local"
    name = profile.display_name or email.split("@")[0]
    return email, name[: User._meta.get_field("username").max_length]


@dataclass(frozen=True)
class SignInRefusal:
    """Why a provider identity may not sign in; `primary` names the method that would work, and
    `also` the other providers that would (`_other_ways_in`)."""

    reason: str
    primary: Optional[str] = None
    also: tuple[str, ...] = ()


def _sign_state(
    *,
    intent: FlowIntent,
    user_id: Optional[str],
    next_path: str,
    terms_accepted: bool = False,
    provider: Optional[str] = None,
    team_id: Optional[str] = None,
    bind: Optional[str] = None,
) -> str:
    payload = {
        "intent": intent,
        "user_id": user_id,
        "next": next_path,
        "nonce": secrets.token_urlsafe(16),
    }
    if provider:
        # Binds the state to the provider it was minted for (checked at the callback for the
        # GitHub App, MIP-2087): a state made for one provider's screen is no good on another's.
        payload["provider"] = provider
    if team_id:
        # The Genos team a GitHub App installation is linked into: decided here, by the person's
        # authenticated request, and carried in the signed state, never taken from the callback URL.
        payload["team_id"] = team_id
    if bind:
        # SHA-256 of the random value held in the starting browser's cookie (`_new_bind`): the
        # state alone is not proof the browser coming back is the one that started the flow.
        payload["bind"] = bind
    if terms_accepted:
        # The signup screen's checkbox, carried through the provider round trip
        # inside the signed state so the callback can trust it (a query
        # parameter on the callback is the provider's, not the person's). The
        # moment and the version are fixed here, when the person agreed.
        payload["terms_accepted_at"] = timezone.now().isoformat()
        payload["terms_version"] = signup_consent.TERMS_VERSION
    return signing.dumps(payload, salt=STATE_SALT)


def _verify_state(state: str) -> dict:
    return signing.loads(state, salt=STATE_SALT, max_age=STATE_TOKEN_MAX_AGE_SECONDS)


# Every flow binds its state to the browser that started it (the GitHub App in MIP-2087, Google and
# the GitHub OAuth App connects in MIP-2170, the sign-in in MIP-2188). Without this, a signed state
# is a bearer ticket: an attacker who starts a connect can hand the provider URL (with their state)
# to someone else, and when that person authorizes, the callback stores THEIR token under the
# attacker's account; one who starts a sign-in can hand over the callback link and sign the victim's
# browser in to the ATTACKER's account. The random value lives in an HttpOnly cookie scoped to the
# provider's routes (one cookie per provider, shared by that provider's login and connect, which
# overwrite each other if started in one browser within ten minutes: press the button again); the
# state carries only its hash, so the callback does nothing unless the same browser comes back.
# Accepted residual (MIP-2188): the cookie has no `__Host-` prefix, because that prefix demands
# `Path=/` and this one is scoped to the flow's routes; planting it needs control of a sibling
# subdomain, and a planted value only lets that party bind a flow they started themselves.
GITHUB_APP_BIND_COOKIE = "github_app_bind"
GITHUB_APP_BIND_PATH = "/api/v2/oauth/github_app/"


def _bind_cookie_name(provider_name: str) -> str:
    return f"{provider_name}_bind"


def _bind_cookie_path(provider_name: str) -> str:
    return f"/api/v2/oauth/{provider_name}/"


def _new_bind() -> str:
    return secrets.token_urlsafe(24)


def _bind_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _bind_matches(request: Request, state_payload: dict, provider_name: str = "github_app") -> bool:
    cookie = request.COOKIES.get(_bind_cookie_name(provider_name))
    expected = state_payload.get("bind")
    if not cookie or not isinstance(expected, str):
        return False
    return hmac.compare_digest(_bind_hash(cookie), expected)


def _set_bind_cookie(response, provider_name: str, bind: str) -> None:
    """Same attributes as the refresh cookie (the client's XHR must send credentials for the
    browser to keep it); HttpOnly, scoped to this flow's routes, gone with the state."""
    response.set_cookie(
        _bind_cookie_name(provider_name),
        bind,
        max_age=STATE_TOKEN_MAX_AGE_SECONDS,
        httponly=True,
        secure=settings.AUTH_COOKIE_SECURE,
        samesite=settings.AUTH_COOKIE_SAMESITE,
        path=_bind_cookie_path(provider_name),
    )


def _clear_bind_cookie(response, provider_name: str = "github_app") -> None:
    """One use: the cookie is dropped as soon as the callback has looked at it."""
    response.delete_cookie(
        _bind_cookie_name(provider_name),
        path=_bind_cookie_path(provider_name),
        samesite=settings.AUTH_COOKIE_SAMESITE,
    )


def _provider_allows_additional_account(user, provider_name: str) -> bool:
    """True if `user` may attach one more account for this provider.

    Multi-account providers (Google) are always allowed. Everything else
    is capped at one, matching the conditional unique constraint on
    `ConnectedAccount` — checked here so hitting the cap redirects to a
    readable failure page instead of raising IntegrityError mid-callback.
    """
    if provider_name in MULTI_ACCOUNT_PROVIDERS:
        return True
    return not ConnectedAccount.objects.filter(user=user, provider=provider_name).exists()


def _client_configured(provider_name: str) -> bool:
    if provider_name == "google":
        return bool(settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_CLIENT_SECRET)
    if provider_name == "github":
        return bool(settings.GITHUB_OAUTH_CLIENT_ID and settings.GITHUB_OAUTH_CLIENT_SECRET)
    if provider_name == "github_app":
        return bool(
            settings.GITHUB_APP_CLIENT_ID
            and settings.GITHUB_APP_CLIENT_SECRET
            and settings.GITHUB_APP_SLUG
        )
    if provider_name == "apple":
        return apple_signin.is_configured()
    return False


def _flow_open(provider_name: str) -> bool:
    """Whether a provider's initiate / callback may run now. The GitHub App's flow is behind
    `GITHUB_APP_ENABLED` (off by default, MIP-2086), Apple's behind `APPLE_WEB_SIGNIN_ENABLED`
    (MIP-3967): off, their routes answer as if they did not exist."""
    if provider_name == "github_app":
        return github_app.is_enabled()
    if provider_name == "apple":
        return apple_signin.web_is_enabled()
    return True


def _safe_next(next_path, default: str) -> str:
    """A same-site path for the post-connect redirect: starts with one `/`, no `//`, no
    backslash (a browser reads `/\\host` as `//host`). Anything else is the default."""
    if (
        isinstance(next_path, str)
        and next_path.startswith("/")
        and not next_path.startswith("//")
        and "\\" not in next_path
        and next_path.isprintable()
    ):
        return next_path
    return default


def github_app_destination(*, user, team, state: str, install: bool, install_account_id) -> str:
    """The GitHub page a connect of the App opens: install, or authorize when there is already an
    installation to link."""
    account_id = None
    if install:
        account_id = github_app_link.parse_account_id(install_account_id)
        authorize = github_app_link.installed_but_not_linked(
            user=user, team=team, account_id=account_id
        )
    else:
        authorize = github_app_link.team_has_active_installation(team)
    if authorize:
        return get_provider("github_app").authorize_url(
            state=state, intent="connect", redirect_uri=_redirect_uri("github_app")
        )
    return github_app_link.install_url(state=state, account_id=account_id)


class OAuthInitiateView(ObjectBodyMixin, APIView):
    """Build the consent URL and dispatch the browser to the provider.

    Two methods on the same URL because they have different auth
    requirements:

      GET  — `intent=login` only. Unauthenticated top-level navigation
             (the user isn't signed in yet). Returns a 302 directly to
             the provider's consent screen so the browser can follow it
             without involving JS.

      POST — `intent=connect` only. Requires a valid Bearer token (the
             user IS signed in and wants to attach a new provider for
             API access). Returns `{"url": ...}` JSON; the frontend
             then sets `window.location.href` to that URL. This split
             exists because `window.location.href = ...` can't carry
             the Authorization header, so the connect flow has to go
             through an authenticated XHR first.
    """

    permission_classes = [permissions.AllowAny]
    _COMMON_VALIDATIONS = ("provider_name", "client_configured")

    def _validate_common(self, provider_name: str):
        if provider_name not in supported_provider_names() or not _flow_open(provider_name):
            return Response(
                {"detail": f"Unknown provider: {provider_name}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not _client_configured(provider_name):
            return Response(
                {"detail": f"{provider_name} OAuth is not configured on this server."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return None

    def get(self, request: Request, provider_name: str):
        err = self._validate_common(provider_name)
        if err is not None:
            return err

        # GET path is for login only — it returns a 302 with no auth.
        # `intent=connect` over GET would silently leak the lack of
        # Authorization header (browsers can't attach one on top-level
        # navigations), so reject it explicitly with a hint to use POST.
        intent = request.GET.get("intent", "login")
        if provider_name == "github_app":
            # Repository access only, never a sign-in: the OAuth App keeps that (MIP-2057).
            return Response(
                {"detail": "github_app cannot be used to sign in."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if intent != "login":
            return Response(
                {
                    "detail": (
                        "Use POST for intent=connect (a Bearer-authenticated "
                        "XHR), then redirect to the returned URL."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        next_path = _safe_next(request.GET.get("next"), "/jointeam")

        provider: OAuthProvider = get_provider(provider_name)
        # Login CSRF (MIP-2188, RFC 6749 section 10.12): there is no signed-in person to carry the
        # binding, so the cookie set on this top-level redirect is the only proof that the browser
        # finishing the flow is the one that started it. Otherwise an attacker could approve their
        # own sign-in, stop at the redirect, and hand the callback link to a victim.
        bind = _new_bind()
        state = _sign_state(
            intent="login",
            user_id=None,
            next_path=next_path,
            terms_accepted=signup_consent.is_accepted(request.GET.get("accepted_terms")),
            bind=_bind_hash(bind),
        )
        url = provider.authorize_url(
            state=state, intent="login", redirect_uri=_redirect_uri(provider_name)
        )
        response = HttpResponseRedirect(url)
        _set_bind_cookie(response, provider_name, bind)
        return response

    def post(self, request: Request, provider_name: str):
        # With the GitHub App on, the existing "Connect GitHub" button (which posts to `github`)
        # starts the App's install / authorize flow instead of the `repo`-scope OAuth one: the
        # client does not change, only the URL it is handed (MIP-2057 section 3).
        if provider_name == "github" and github_app.is_enabled():
            provider_name = "github_app"

        err = self._validate_common(provider_name)
        if err is not None:
            return err

        if not request.user or not request.user.is_authenticated:
            return Response(
                {"detail": "Must be signed in to connect a provider."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        intent = request.data.get("intent", "connect")
        if intent != "connect":
            return Response(
                {"detail": "POST only supports intent=connect."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        next_path = request.data.get("next", "/workspace/integrations")

        if provider_name == "github_app":
            return self._github_app_url(request, next_path)
        provider: OAuthProvider = get_provider(provider_name)
        if not provider.connects:
            return Response(
                {"detail": f"{provider_name} is only for signing in."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        bind = _new_bind()
        state = _sign_state(
            intent="connect",
            user_id=str(request.user.id),
            next_path=_safe_next(next_path, "/workspace/integrations"),
            bind=_bind_hash(bind),
        )
        url = provider.authorize_url(
            state=state, intent="connect", redirect_uri=_redirect_uri(provider_name)
        )
        response = Response({"url": url})
        _set_bind_cookie(response, provider_name, bind)
        return response

    @staticmethod
    def _github_app_url(request: Request, next_path) -> Response:
        """The install page when the team has no installation yet, else the authorize page.

        `install: true` asks for one more account (MIP-3419): the install page even though the team
        has an installation, opened on `install_account_id` when given. The state is signed as for
        any connect: without it the callback cannot tell the team and links nothing.

        The team is checked here (a member who may manage it) so a person who could not link the
        result is not sent through GitHub for nothing; the callback checks again.
        """
        try:
            team = github_app_link.resolve_link_team(request.user, request.data.get("team_id"))
        except github_app_link.LinkError as exc:
            return Response({"detail": exc.reason}, status=exc.status)
        bind = _new_bind()
        state = _sign_state(
            intent="connect",
            user_id=str(request.user.id),
            next_path=_safe_next(next_path, "/workspace/integrations"),
            provider="github_app",
            team_id=str(team.team_id),
            bind=_bind_hash(bind),
        )
        url = github_app_destination(
            user=request.user,
            team=team,
            state=state,
            install=request.data.get("install") is True,
            install_account_id=request.data.get("install_account_id"),
        )
        response = Response({"url": url})
        _set_bind_cookie(response, "github_app", bind)
        return response


class SignInProvidersThrottle(AuthThrottle):
    """The sign-in page asks once when it opens."""

    rate = "120/min"
    scope = "signin_providers"


class SignInProvidersView(APIView):
    """Which of the buttons that can be switched off the sign-in page may show. Says nothing about
    anyone: the answer is the same for every caller, and no token is read."""

    authentication_classes: list = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [SignInProvidersThrottle]

    def get(self, request: Request):
        return Response({"apple": apple_signin.web_is_enabled()})


class OAuthCallbackView(APIView):
    """Exchange code, look up or create user/connection, redirect."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [OAuthCallbackThrottle]

    def get(self, request: Request, provider_name: str):
        if provider_name not in supported_provider_names() or not _flow_open(provider_name):
            return HttpResponseRedirect(_frontend_failure_url(reason="unknown_provider"))

        if app_signin.is_enabled():
            # Started in a Genos app (MIP-3495). Such a state is signed with its own salt, so a web
            # state never comes in here and one of these never passes the web checks below.
            app_state = app_signin.read_state(request.GET.get("state"))
            if app_state is not None:
                return self._app_callback(request, provider_name, app_state)

        error = request.GET.get("error")
        if error:
            # User clicked "deny" on Google/GitHub's consent screen, or
            # the provider returned an error. Surface a clean failure.
            return HttpResponseRedirect(_frontend_failure_url(reason="consent_denied"))

        code = request.GET.get("code")
        state = request.GET.get("state")
        if provider_name == "github_app" and code and not state:
            # GitHub does not promise `state` survives the install flow, and this callback is a
            # plain browser redirect with no Genos token: without a state there is no proof of
            # who is connecting or for which team, so nothing is linked and nothing is stored.
            # The second press of Connect GitHub takes the authorize path, which carries one.
            return HttpResponseRedirect(_frontend_failure_url(reason="github_app_state_missing"))
        if not code or not state:
            return HttpResponseRedirect(_frontend_failure_url(reason="bad_callback"))

        try:
            state_payload = _verify_state(state)
        except signing.BadSignature:
            return HttpResponseRedirect(_frontend_failure_url(reason="invalid_state"))

        if provider_name == "github_app":
            response = self._handle_github_app(request, code=code, state_payload=state_payload)
            _clear_bind_cookie(response)
            return response
        if state_payload.get("provider") not in (None, provider_name):
            # A state minted for another provider (e.g. the GitHub App's) is not valid here.
            return HttpResponseRedirect(_frontend_failure_url(reason="invalid_state"))

        intent: FlowIntent = state_payload["intent"]
        if intent not in ("login", "connect") or (
            intent == "connect" and not get_provider(provider_name).connects
        ):
            return HttpResponseRedirect(_frontend_failure_url(reason="invalid_state"))
        if intent == "connect":
            response = self._connect_callback(request, provider_name, code, state_payload)
        else:
            response = self._login_callback(request, provider_name, code, state_payload)
        _clear_bind_cookie(response, provider_name)
        return response

    def _connect_callback(
        self, request: Request, provider_name: str, code: str, state_payload: dict
    ) -> HttpResponseRedirect:
        if not _bind_matches(request, state_payload, provider_name):
            # The browser coming back is not the one that started this connect (or its cookie is
            # gone): the state may have been handed over by someone else. Nothing is exchanged or
            # stored; the person presses Connect again.
            return HttpResponseRedirect(_frontend_failure_url(reason="invalid_state"))
        exchanged = self._exchange(provider_name, code)
        if exchanged is None:
            return HttpResponseRedirect(_frontend_failure_url(reason="provider_error"))
        token_response, profile = exchanged
        return self._handle_connect(
            provider_name=provider_name,
            profile=profile,
            token_response=token_response,
            initiating_user_id=state_payload.get("user_id"),
            next_path=state_payload.get("next"),
        )

    def _login_callback(
        self, request: Request, provider_name: str, code: str, state_payload: dict
    ) -> HttpResponseRedirect:
        if not _bind_matches(request, state_payload, provider_name):
            # Not the browser that started this sign-in (or its cookie is gone, or the state is an
            # older one without a binding): no code is exchanged and no session is minted.
            return HttpResponseRedirect(_frontend_failure_url(reason="invalid_state"))
        next_path = _safe_next(state_payload.get("next"), "/jointeam")
        exchanged = self._exchange(provider_name, code, state=request.GET.get("state"))
        if exchanged is None:
            return HttpResponseRedirect(_frontend_failure_url(reason="provider_error"))
        token_response, profile = exchanged

        response = self._handle_login(
            request=request,
            provider_name=provider_name,
            profile=profile,
            token_response=token_response,
            next_path=next_path,
            terms_accepted_at=state_payload.get("terms_accepted_at"),
            terms_version=state_payload.get("terms_version"),
        )
        get_provider(provider_name).end_unused_grant(profile=profile, tokens=token_response)
        return response

    # ---- started in a Genos app (MIP-3495) ---------------------------

    def _app_callback(
        self, request: Request, provider_name: str, state_payload: dict
    ) -> HttpResponseRedirect:
        """The provider sent the browser back in a flow that an app started.

        This response never sets or clears the web session: the browser may be signed in as
        someone else. It leaves one row waiting for the person's answer on the page it opens; the
        app's code is made there, not here.
        """
        failure = self._app_callback_failure(request, provider_name, state_payload)
        # The browser's cookie stays on a failure too: it can belong to a newer sign-in (this is
        # an old tab), and it is worth nothing without a state signed for it.
        if failure:
            return HttpResponseRedirect(
                app_page_url(reason=failure.reason, primary=failure.primary, also=failure.also)
            )
        return HttpResponseRedirect(app_page_url())

    def _app_callback_failure(
        self, request: Request, provider_name: str, state_payload: dict
    ) -> Optional[SignInRefusal]:
        # The same two checks as the web flow: this provider's state, and the starting browser.
        if (
            state_payload.get("expired")
            or state_payload.get("provider") != provider_name
            or not app_signin.bind_matches(request, state_payload)
        ):
            return SignInRefusal("invalid_state")

        def already_asking() -> bool:
            # This callback was opened before (a reload): the question is on the page, and the
            # provider's code is spent.
            return app_signin.pending_grant(app_signin.bind_cookie(request)) is not None

        if already_asking():
            return None
        if request.GET.get("error"):
            return SignInRefusal("consent_denied")
        code = request.GET.get("code")
        if not code:
            return SignInRefusal("bad_callback")

        if state_payload.get("intent") == "connect":
            user = User.objects.filter(id=state_payload.get("user_id"), is_active=True).first()
            if user is None:
                return SignInRefusal("not_authenticated")
            params = {"team_id": state_payload.get("team_id")}
            installation_id = request.GET.get("installation_id")
            if installation_id is not None:
                # Only a number is kept; anything else stays "not one", which is refused later.
                hint = github_app_link.parse_installation_hint(installation_id)
                params["installation_id"] = "invalid" if hint is None else str(hint)
            # The provider's code is kept, not exchanged: whose account this is about to be
            # attached to is only proven when the app that started comes back as that person
            # (`finish_app_connect`). Until then nothing of the person in this browser is read.
            app_signin.create_grant(
                kind=AppSignInKind.CONNECT,
                user=user,
                state_payload=state_payload,
                provider_code=code,
                params=params,
            )
            return None

        exchanged = self._exchange(provider_name, code, state=request.GET.get("state"))
        if exchanged is None:
            # Unless the first of two requests at the same moment got through meanwhile.
            return None if already_asking() else SignInRefusal("provider_error")
        token_response, profile = exchanged
        terms = {
            "terms_accepted_at": state_payload.get("terms_accepted_at"),
            "terms_version": state_payload.get("terms_version"),
        }
        provider = get_provider(provider_name)
        with transaction.atomic():
            found = self._find_login(
                provider_name=provider_name,
                profile=profile,
                may_create=provider.creates_accounts,
                **terms,
            )
            if not isinstance(found, SignInRefusal):
                new_account = None
                if isinstance(found, _NewAccount):
                    # No account before the person says Continue (`create_app_account`).
                    email, name = _new_identity(provider_name, profile)
                    new_account = {
                        **asdict(profile),
                        **asdict(token_response),
                        **terms,
                        "address": email,
                        "name": name,
                    }
                app_signin.create_grant(
                    kind=AppSignInKind.LOGIN,
                    user=None if new_account else found,
                    state_payload=state_payload,
                    new_account=new_account,
                )
        if isinstance(found, SignInRefusal):
            provider.end_unused_grant(profile=profile, tokens=token_response)
            return found
        return None

    def create_app_account(self, grant):
        """Continue was pressed by a person with no account yet: make it, or None when it may no
        longer be made. The rules are asked again, because time has passed. Call it inside a
        transaction."""
        new = json.loads(grant.new_account)

        def pick(cls):
            return cls(**{field.name: new[field.name] for field in fields(cls)})

        profile, token_response = pick(ProviderProfile), pick(TokenResponse)
        found = self._find_login(
            provider_name=grant.provider,
            profile=profile,
            terms_accepted_at=new["terms_accepted_at"],
            terms_version=new["terms_version"],
            may_create=get_provider(grant.provider).creates_accounts,
        )
        if isinstance(found, SignInRefusal):
            return None
        if not isinstance(found, _NewAccount):
            # Made meanwhile. It is the answer the page asked about only if it is that address.
            return found if found.email.lower() == new["address"].lower() else None
        if token_response.expires_in_seconds is not None:
            # The provider's clock for its token started when it confirmed the person.
            waited = int((timezone.now() - grant.ts_authenticated_at).total_seconds())
            token_response = replace(
                token_response,
                expires_in_seconds=max(token_response.expires_in_seconds - waited, 0),
            )
        return self._create_account(
            provider_name=grant.provider,
            profile=profile,
            token_response=token_response,
            new=found,
        )

    def finish_app_connect(self, *, user, provider_name: str, code: str, params: dict):
        """Attach the provider account, now that `user` proved to be the one who started it in the
        app and finished it in the browser. Returns None, else the failure reason."""
        if provider_name == "github_app":
            return self._link_github_app(
                user=user,
                code=code,
                team_id=params.get("team_id"),
                installation_hint=params.get("installation_id"),
            )
        exchanged = self._exchange(provider_name, code)
        if exchanged is None:
            return "provider_error"
        token_response, profile = exchanged
        with transaction.atomic():
            return self._connect_account(
                user=user,
                provider_name=provider_name,
                profile=profile,
                token_response=token_response,
            )

    # ---- helpers ----------------------------------------------------

    @staticmethod
    def _exchange(
        provider_name: str, code: str, *, state: str = ""
    ) -> Optional[tuple[TokenResponse, ProviderProfile]]:
        """The provider's tokens and profile for `code`; None when the provider failed. A sign-in
        passes the `state` the code came back with."""
        provider: OAuthProvider = get_provider(provider_name)
        try:
            token_response, profile = provider.sign_in(
                code=code, redirect_uri=_redirect_uri(provider_name), state=state
            )
        except Exception as exc:  # noqa: BLE001 — network / provider failures vary
            logger.exception(
                "OAuth %s callback failed during exchange/profile: %s", provider_name, exc
            )
            return None
        return token_response, profile

    @transaction.atomic
    def _handle_login(
        self,
        *,
        request,
        provider_name: str,
        profile: ProviderProfile,
        token_response: TokenResponse,
        next_path: str,
        terms_accepted_at: Optional[str] = None,
        terms_version: Optional[str] = None,
    ) -> HttpResponseRedirect:
        user = self._login_user(
            provider_name=provider_name,
            profile=profile,
            token_response=token_response,
            terms_accepted_at=terms_accepted_at,
            terms_version=terms_version,
        )
        if isinstance(user, SignInRefusal):
            return HttpResponseRedirect(
                _frontend_failure_url(reason=user.reason, primary=user.primary, also=user.also)
            )
        _access_jwt, refresh_jwt = self._issue_jwt(user)
        record_security_event(
            SecurityAction.SIGNIN_SUCCEEDED,
            actor=user,
            metadata={"method": provider_name},
        )
        response = self._redirect_with_session(refresh_jwt=refresh_jwt, next_path=next_path)
        signin_notice.after_signin(request, response, user)
        return response

    def _login_user(
        self,
        *,
        provider_name: str,
        profile: ProviderProfile,
        token_response: TokenResponse,
        terms_accepted_at: Optional[str] = None,
        terms_version: Optional[str] = None,
    ):
        """Who this provider identity signs in: an existing account, a new one, or a
        `SignInRefusal`. Mints no session. Call it inside a transaction."""
        found = self._find_login(
            provider_name=provider_name,
            profile=profile,
            terms_accepted_at=terms_accepted_at,
            terms_version=terms_version,
            may_create=get_provider(provider_name).creates_accounts,
        )
        if isinstance(found, _NewAccount):
            return self._create_account(
                provider_name=provider_name,
                profile=profile,
                token_response=token_response,
                new=found,
            )
        return found

    def _find_login(
        self,
        *,
        provider_name: str,
        profile: ProviderProfile,
        terms_accepted_at: Optional[str],
        terms_version: Optional[str],
        may_create: bool = True,
    ):
        """The rules of a sign-in, for the web and for the apps: the account this provider
        identity signs in, a `SignInRefusal`, or `_NewAccount` when one may be made (never
        without `may_create`). Writes nothing but the record of a refusal. Call it inside a
        transaction."""
        existing = (
            ConnectedAccount.objects.select_for_update()
            .filter(provider=provider_name, provider_user_id=profile.provider_user_id)
            .first()
        )

        if existing:
            # This lookup is keyed only on the provider identity, so
            # without a gate ANY account the user attached for API access
            # would authenticate a login. `primary` names the method that
            # will work, so the failure page can say more than "not this
            # one".
            # An address the provider did not verify is a claim, not an
            # identity: it must not stand in for the account's own address.
            if not _can_sign_in_with(existing, provider_email=_verified_email(profile)):
                _record_oauth_signin_failed(
                    provider_name, profile, "not_a_login_account", existing.user
                )
                return SignInRefusal("not_a_login_account", existing.user.primary_auth_provider)
            user = existing.user
            # Deactivated accounts must not sign in. The password path
            # gets this free (`authenticate()` → `user_can_authenticate`),
            # but OAuth mints via `RefreshToken.for_user` and never calls
            # `authenticate()`, so without this check a deactivated or
            # DELETED user completes the whole flow and receives tokens —
            # tokens SimpleJWT then rejects on first use, i.e. a signed-in
            # session that 401s on everything. Refuse at the door instead.
            if not user.is_active:
                _record_oauth_signin_failed(provider_name, profile, "account_inactive", user)
                return SignInRefusal("account_inactive")
            # A person who turned on two-factor for their password sign-in must not be
            # able to walk round it by connecting a provider that carries their own address
            # (MIP-2239): the provider's check is not the one they chose. Refused at the
            # door, with the way back in named; an account that only ever signs in with a
            # provider cannot have two-factor on, so none of those is affected.
            if mfa.is_enabled(user):
                _record_oauth_signin_failed(provider_name, profile, "mfa_password_only", user)
                return SignInRefusal("mfa_password_only")
            # Deliberately NOT storing this round trip's token. A login
            # grant carries openid/email/profile and nothing else, and we
            # never read it again — we mint our own JWT. Writing it over
            # what the row already holds would downgrade a Calendar-scoped
            # token to a useless one and reset its expiry, breaking the
            # user's calendar until the next refresh, as the price of
            # signing in.
            return existing.user

        # First time this provider identity has signed in. An address the
        # provider did not verify may belong to someone else: refuse before
        # anything else, so the answer does not depend on whether an account
        # holds that address.
        if profile.email and not profile.email_verified:
            _record_oauth_signin_failed(provider_name, profile, "email_not_verified", None)
            return SignInRefusal("email_not_verified")

        # If our CustomUser table already has a row with the same email,
        # block — the user has another account they should sign
        # into instead.
        if profile.email and User.objects.with_email(profile.email).exists():
            other = User.objects.with_email(profile.email).first()
            _record_oauth_signin_failed(provider_name, profile, "email_in_use", other)
            return SignInRefusal(
                "email_in_use",
                other.primary_auth_provider,
                _other_ways_in(other, refused_provider=provider_name),
            )

        if not may_create:
            _record_oauth_signin_failed(provider_name, profile, "no_account", None)
            return SignInRefusal("no_account")

        # Without an address the account could get no mail, and nothing would tell whether the
        # person has another one (MIP-4042).
        if get_provider(provider_name).needs_address and not profile.email:
            _record_oauth_signin_failed(provider_name, profile, NO_ADDRESS_REASON, None)
            return SignInRefusal(NO_ADDRESS_REASON)

        # Creating an account is signing up: it needs the consent the
        # person gave on the signup screen before the redirect. Sign-in of
        # an existing account (the branch above) never asks. Refused
        # before any row is written; the login page's own button carries
        # no consent, so a brand-new person is sent to the signup screen.
        accepted_at = parse_datetime(terms_accepted_at) if terms_accepted_at else None
        if accepted_at is None or not terms_version:
            _record_oauth_signin_failed(provider_name, profile, "terms_not_accepted", None)
            return SignInRefusal(signup_consent.TERMS_REQUIRED_OAUTH_REASON)
        return _NewAccount(accepted_at=accepted_at, terms_version=terms_version)

    def _create_account(
        self,
        *,
        provider_name: str,
        profile: ProviderProfile,
        token_response: TokenResponse,
        new: _NewAccount,
    ):
        email, display_name = _new_identity(provider_name, profile)
        user = User(
            email=email,
            username=display_name,
            primary_auth_provider=provider_name,
            # The provider vouched for the email (`email_verified`, checked
            # above, or none was given), so the user does not re-prove ownership.
            is_email_verified=True,
            **signup_consent.acceptance_fields(new.accepted_at, new.terms_version),
        )
        user.set_unusable_password()
        user.save()
        account = ConnectedAccount(
            user=user,
            provider=provider_name,
            provider_user_id=profile.provider_user_id,
            provider_email=profile.email,
            scopes=token_response.granted_scopes,
            # This row is what the user signs in with, so it can
            # never be disconnected. Recorded as a flag rather than
            # inferred from `provider == primary_auth_provider`,
            # which stops being a valid test once the user connects
            # a second account for the same provider.
            is_login_identity=True,
        )
        self._save_tokens(account, token_response, save=False)
        account.save()
        # The one "Start here" note every new account gets (MIP-1555): only
        # this first-time branch, never a sign-in. Never raises, and runs in
        # its own savepoint so it cannot poison this transaction.
        start_here_note.create_for(user, request=getattr(self, "request", None))
        # The first month of Core (MIP-1737): the provider proved the address. A no-op
        # while the offer is off; never raises, inside its own savepoint.
        first_month_trial.start_for_new_account(user)
        return user

    @transaction.atomic
    def _handle_connect(
        self,
        *,
        provider_name: str,
        profile: ProviderProfile,
        token_response: TokenResponse,
        initiating_user_id: Optional[str],
        next_path: str,
    ) -> HttpResponseRedirect:
        if not initiating_user_id:
            return HttpResponseRedirect(_frontend_failure_url(reason="not_authenticated"))
        try:
            user = User.objects.get(id=initiating_user_id)
        except User.DoesNotExist:
            return HttpResponseRedirect(_frontend_failure_url(reason="not_authenticated"))

        failure = self._connect_account(
            user=user,
            provider_name=provider_name,
            profile=profile,
            token_response=token_response,
        )
        if failure:
            return HttpResponseRedirect(_frontend_failure_url(reason=failure))

        # User is already signed in; no new JWT needed. Just bounce them back to wherever they
        # came from (typically the integrations page). Same-site only, re-checked here because the
        # state may predate the check at initiate.
        next_path = _safe_next(next_path, "/workspace/integrations")
        return HttpResponseRedirect(f"{settings.FRONTEND_BASE_URL}{next_path}")

    def _connect_account(
        self,
        *,
        user,
        provider_name: str,
        profile: ProviderProfile,
        token_response: TokenResponse,
    ) -> Optional[str]:
        """Attach (or refresh) `user`'s ConnectedAccount for this provider identity.

        Returns None on success, else the failure-page reason. Writes only on success, so a caller
        that does more in the same transaction can bail out before anything is stored.
        """
        # Keyed on the *provider identity*, not on (user, provider) —
        # which is what makes connecting a second Google account work:
        # a different Google identity simply doesn't match here and
        # falls through to the insert branch. Re-running connect with an
        # account the user already holds still lands on the update
        # branch and just refreshes its tokens/scopes.
        existing = (
            ConnectedAccount.objects.select_for_update()
            .filter(provider=provider_name, provider_user_id=profile.provider_user_id)
            .first()
        )
        if existing and existing.user_id != user.id:
            return "already_connected_to_other_user"

        if existing is not None and existing.user_id == user.id:
            pass
        elif not _provider_allows_additional_account(user, provider_name):
            # Single-account provider (GitHub) that the user has already
            # connected under a different identity. Without this check
            # the insert would trip the DB constraint and surface as a
            # 500 on the callback; this turns it into a clean redirect.
            return "provider_already_connected"

        if existing is None:
            existing = ConnectedAccount(
                user=user,
                provider=provider_name,
                provider_user_id=profile.provider_user_id,
                provider_email=profile.email,
                scopes=token_response.granted_scopes,
            )
            self._save_tokens(existing, token_response, save=False)
            existing.save()
            record_security_event(
                SecurityAction.OAUTH_CONNECTED,
                actor=user,
                target_type="connected_account",
                target_id=existing.pk,
                target_label=f"{provider_name}: {profile.email or profile.provider_user_id}",
                metadata={"provider": provider_name, "scopes": existing.scopes},
            )
        else:
            existing.provider_email = profile.email or existing.provider_email
            existing.scopes = token_response.granted_scopes or existing.scopes
            self._save_tokens(existing, token_response)
        return None

    def _handle_github_app(
        self, request: Request, *, code: str, state_payload: dict
    ) -> HttpResponseRedirect:
        """The GitHub App's install / authorize callback (MIP-2087, design MIP-2057 section 3).

        Order matters: everything that talks to GitHub happens first, then ONE transaction stores
        the connection and the links, so a failure at any step leaves nothing behind.

          1. the signed state names the person and the team and was minted for this provider;
          2. the code is exchanged for the person's user token;
          3. `installation_id` in the URL is only a hint: what is linked is what GitHub lists for
             that token at `/user/installations` (a spoofed id is refused, nothing is stored);
          4. the person must still be allowed to link into the team (a role can change);
          5. the `github_app` ConnectedAccount, the installation rows and the team link are stored.
        """
        if (
            state_payload.get("intent") != "connect"
            or state_payload.get("provider") != "github_app"
            or not state_payload.get("user_id")
        ):
            return HttpResponseRedirect(_frontend_failure_url(reason="invalid_state"))
        if not _bind_matches(request, state_payload):
            # The browser coming back is not the one that started this connect (or its cookie is
            # gone): the state may have been handed over by someone else. Nothing is exchanged,
            # linked or stored; the person presses Connect GitHub again.
            return HttpResponseRedirect(_frontend_failure_url(reason="github_app_state_missing"))
        user = User.objects.filter(id=state_payload["user_id"], is_active=True).first()
        if user is None:
            return HttpResponseRedirect(_frontend_failure_url(reason="not_authenticated"))
        failure = self._link_github_app(
            user=user,
            code=code,
            team_id=state_payload.get("team_id"),
            installation_hint=request.GET.get("installation_id"),
        )
        if failure:
            return HttpResponseRedirect(_frontend_failure_url(reason=failure))
        next_path = _safe_next(state_payload.get("next"), "/workspace/integrations")
        return HttpResponseRedirect(f"{settings.FRONTEND_BASE_URL}{next_path}")

    def _link_github_app(
        self, *, user, code: str, team_id, installation_hint: Optional[str]
    ) -> Optional[str]:
        """Steps 2 to 5 of the callback above, for a person already proven to be the one who
        started. Returns None, else the failure-page reason."""
        provider: OAuthProvider = get_provider("github_app")
        try:
            token_response = provider.exchange_code(
                code=code, redirect_uri=_redirect_uri("github_app")
            )
            profile = provider.fetch_profile(access_token=token_response.access_token)
        except Exception as exc:  # noqa: BLE001 — network / provider failures vary
            # The class only: a library message can quote the request.
            logger.error("OAuth github_app callback failed: %s", type(exc).__name__)
            return "provider_error"

        # The role is checked again here, after the round trip: it can change in between.
        try:
            team = github_app_link.resolve_link_team(user, team_id)
        except github_app_link.LinkError:
            return "team_not_allowed"

        try:
            installations = github_app_link.confirmed_installations(
                token_response.access_token,
                hinted_installation_id=github_app_link.parse_installation_hint(installation_hint),
                hint_present=installation_hint is not None,
                user=user,
                team=team,
                github_user_id=profile.provider_user_id,
            )
        except github_app_link.LinkError as exc:
            return exc.reason
        except Exception as exc:  # noqa: BLE001
            logger.error("OAuth github_app callback failed: %s", type(exc).__name__)
            return "provider_error"

        with transaction.atomic():
            failure = self._connect_account(
                user=user,
                provider_name="github_app",
                profile=profile,
                token_response=token_response,
            )
            if failure:
                return failure
            rows = github_app_link.link_installations(
                team=team, user=user, installations=installations
            )
            for row in rows:
                # The audit trail for who let which GitHub account's repositories reach which team.
                record_security_event(
                    SecurityAction.OAUTH_CONNECTED,
                    actor=user,
                    target_type="github_app_installation",
                    target_id=str(row.installation_id),
                    target_label=f"github_app installation of {row.account_login}"[:254],
                    metadata={"provider": "github_app", "team_id": str(team.team_id)},
                )
        return None

    def _save_tokens(
        self, account: ConnectedAccount, tokens: TokenResponse, *, save: bool = True
    ) -> None:
        account.access_token_encrypted = crypto.encrypt(tokens.access_token)
        if tokens.refresh_token:
            account.refresh_token_encrypted = crypto.encrypt(tokens.refresh_token)
        if tokens.expires_in_seconds is not None:
            account.access_token_expires_at = timezone.now() + timedelta(
                seconds=tokens.expires_in_seconds
            )
        else:
            # Non-expiring (e.g. GitHub OAuth App) — clear any stale
            # expiry from a prior provider rotation.
            account.access_token_expires_at = None
        if save:
            account.save(
                update_fields=[
                    "access_token_encrypted",
                    "refresh_token_encrypted",
                    "access_token_expires_at",
                    "provider_email",
                    "scopes",
                    "ts_updated_at",
                ]
            )

    @staticmethod
    def _issue_jwt(user) -> tuple[str, str]:
        refresh = SessionRefreshToken.for_user(user)
        # When the provider sign-in happened. Refresh rotation copies it unchanged, so it stays
        # the time of the real sign-in; adding a passkey to a password-less account asks for it
        # to be recent (`recent_auth.passkey_refusal`).
        refresh[recent_auth.AUTH_TIME_CLAIM] = int(time.time())
        return str(refresh.access_token), str(refresh)

    @staticmethod
    def _redirect_with_session(*, refresh_jwt: str, next_path: str) -> HttpResponseRedirect:
        url = _frontend_success_url(next_path=next_path)
        response = HttpResponseRedirect(url)
        _set_refresh_cookie(response, refresh_jwt)
        return response


# ---- connection management -----------------------------------------


class IntegrationsListView(APIView):
    """Return the signed-in user's ConnectedAccounts (without tokens)."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request: Request):
        # Ordered by (provider, then the model's own deterministic
        # ordering) so a user's Google accounts always come back in a
        # stable sequence — the frontend renders them as a picker and a
        # list that reshuffles between loads is unusable.
        accounts = ConnectedAccount.objects.filter(user=request.user).order_by(
            "provider", "-is_login_identity", "ts_created_at", "id"
        )
        payload = {
            "primary_auth_provider": request.user.primary_auth_provider,
            "connections": [
                {
                    # `id` is what every per-account operation keys
                    # on (calendar reads/writes, disconnect). Without
                    # it a client holding two Google accounts has no
                    # way to address either one.
                    "id": str(a.id),
                    "provider": a.provider,
                    "provider_email": a.provider_email,
                    "label": a.label,
                    "scopes": a.scopes,
                    "connected_at": a.ts_created_at,
                    # Read from the flag, not from a provider-string
                    # comparison: with two Google rows the old
                    # comparison marked both as primary and made
                    # both undeletable.
                    "is_primary": a.is_login_identity,
                }
                for a in accounts
            ],
        }
        # The GitHub App block (MIP-2090) exists only while the switch is on: off, the answer is
        # byte for byte what it was, and a client that finds no block treats the App as off.
        # `?team_id=` is the team the card describes (the active one); a person in several teams
        # who names none gets an empty block, never a guess.
        if github_app.is_enabled():
            payload["github_app"] = github_app_link.connections_block(
                request.user, request.query_params.get("team_id")
            )
        return Response(payload)


class IntegrationsDisconnectView(ObjectBodyMixin, APIView):
    """Delete a ConnectedAccount by provider.

    Legacy route, kept so older clients keep working. It refuses when
    the user holds more than one account for the provider: this endpoint
    can't express *which* one to drop, and deleting all of them because
    the caller couldn't say otherwise would be a silent data-loss bug.
    Those callers get pointed at the by-id route below.
    """

    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request: Request, provider_name: str):
        if provider_name not in supported_provider_names():
            return Response(
                {"detail": f"Unknown provider: {provider_name}"},
                status=status.HTTP_404_NOT_FOUND,
            )
        accounts = list(ConnectedAccount.objects.filter(user=request.user, provider=provider_name))
        if not accounts:
            return Response({"detail": "Not connected."}, status=status.HTTP_404_NOT_FOUND)
        if len(accounts) > 1:
            return Response(
                {
                    "detail": "multiple_accounts_connected",
                    "message": (
                        "Several accounts are connected for this provider. "
                        "Disconnect a specific one by id instead."
                    ),
                },
                status=status.HTTP_409_CONFLICT,
            )
        return _disconnect_account(accounts[0])


class IntegrationsDisconnectAccountView(ObjectBodyMixin, APIView):
    """DELETE /api/v2/integrations/account/<account_id>/ — drop one
    specific connected account. This is the route the UI uses; it's the
    only one that can express "disconnect my personal Google, keep my
    work Google"."""

    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request: Request, account_id: str):
        # Scoped to the requesting user: an account id belonging to
        # somebody else must look identical to one that doesn't exist.
        account = ConnectedAccount.objects.filter(user=request.user, id=account_id).first()
        if account is None:
            return Response({"detail": "Not connected."}, status=status.HTTP_404_NOT_FOUND)
        return _disconnect_account(account)


def _record_oauth_signin_failed(provider_name: str, profile, reason: str, user) -> None:
    record_security_event(
        SecurityAction.SIGNIN_FAILED,
        actor_label=profile.email or f"{provider_name}:{profile.provider_user_id}",
        target_type="user" if user is not None else "",
        target_id=user.pk if user is not None else "",
        metadata={"method": provider_name, "reason": reason},
    )


def _verified_email(profile) -> Optional[str]:
    """The profile's address only when the provider verified it."""
    return profile.email if profile.email_verified else None


def _can_sign_in_with(account: ConnectedAccount, *, provider_email: Optional[str] = None) -> bool:
    """Whether this row may authenticate a LOGIN.

    True for the row the user established as their sign-in route (their
    signup row), and for a row whose provider identity is the account's
    own email address. Anything else — a second Google account added to
    see its calendar — is a pure API connection, not a credential.

    `_is_last_signin_route` is the fallback for the same reason it guards
    deletion: if `is_login_identity` were ever wrong, a provider-signup
    user has an unusable password and would be locked out with no way
    back in. It only widens the gate for a user whose *only* row for that
    provider is their signup row, so a second, calendar-only account
    still can't slip through.
    """
    if account.is_login_identity or _is_last_signin_route(account):
        return True

    # Connecting an account for its calendar deliberately does not make
    # it a way to sign in: that is what stops a colleague's Google
    # account, attached to see one more calendar, from unlocking the
    # Genos account it was attached to.
    #
    # An identity that IS the account's own email address is the one
    # exception, because it grants nothing new. Whoever completed this
    # flow controls that mailbox, and controlling it is already enough to
    # take the account over through password reset. Refusing only strands
    # the ordinary case — someone who signed up with a password, later
    # connected the matching Google account, and now wants to sign in
    # with it.
    #
    # Compared against the address the provider returned on THIS round
    # trip, never the stored `provider_email`, so a row left behind by an
    # address the user has since given up cannot stand in for a live
    # identity. Callers passing nothing fail closed.
    own_email = (account.user.email or "").strip().lower()
    return bool(own_email) and (provider_email or "").strip().lower() == own_email


# The order `also` is written in.
_SIGN_IN_PROVIDERS = ("google", "github")


def _other_ways_in(user, *, refused_provider: str) -> tuple[str, ...]:
    """The providers that sign `user` in besides the way the account was made. Only to word a
    refusal for a person whose provider has verified the account's address: it decides nothing
    about who may sign in.

    The stored address stands in for the one the provider would return next time, which is good
    enough to word a hint and never to let someone in (`_can_sign_in_with`). The refused provider
    is left out: what it just returned is newer than any row. A suspended account and one with
    two-factor on are not signed in by a provider, so nothing is added for them.
    """
    if not user.is_active or mfa.is_enabled(user):
        return ()
    skip = {refused_provider, user.primary_auth_provider}
    ways = {
        account.provider
        for account in user.connected_accounts.all()
        if account.provider not in skip
        and _can_sign_in_with(account, provider_email=account.provider_email)
    }
    return tuple(name for name in _SIGN_IN_PROVIDERS if name in ways)


def _is_last_signin_route(account: ConnectedAccount) -> bool:
    """True if deleting this row would leave the user unable to sign in.

    Belt-and-braces alongside the `is_login_identity` flag. That flag is
    populated by a data migration; had the backfill ever failed to match,
    an OAuth-signup user's row would look ordinary — and therefore
    deletable — while being the only credential they have, since signup
    calls `set_unusable_password()`. The result is an unrecoverable
    lockout, which is worth deriving the same fact a second, independent
    way to prevent.
    """
    if account.provider != account.user.primary_auth_provider:
        return False
    return (
        not ConnectedAccount.objects.filter(user=account.user, provider=account.provider)
        .exclude(pk=account.pk)
        .exists()
    )


def _disconnect_account(account: ConnectedAccount) -> Response:
    """Shared delete + login-identity guard for both disconnect routes."""
    if account.is_login_identity or _is_last_signin_route(account):
        return Response(
            {
                "detail": (
                    "Cannot disconnect the account you signed up with. Delete the account instead."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    target_id = account.pk
    # MIP-1790: read the token before the row goes, revoke it at the provider once the delete is
    # done. Both are no-ops unless OAUTH_REVOKE_ON_DISCONNECT is on, and neither can raise.
    grants = revoke.capture([account])
    account.delete()
    revoke.revoke_after_commit(grants)
    record_security_event(
        SecurityAction.OAUTH_DISCONNECTED,
        actor=account.user,
        target_type="connected_account",
        target_id=target_id,
        target_label=f"{account.provider}: {account.provider_email or account.provider_user_id}",
        metadata={"provider": account.provider},
    )
    return Response(status=status.HTTP_204_NO_CONTENT)
