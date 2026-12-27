"""Browser sign-in for the Genos phone and desktop apps (MIP-3495). See `services/app_signin.py`.

  In the browser
    GET  /api/v2/oauth/app/{provider}/start/     open the provider (login: the app's parameters in
                                                 the query; connect: a `ticket`)
    GET  /api/v2/oauth/app/return-address/       which https return each app may use (MIP-4061)
    GET  /api/v2/oauth/app/pending/              what the page `/oauth/app` has to ask
    POST /api/v2/oauth/app/decision/             Continue or Cancel; answers the app's address

  From the app
    POST /api/v2/oauth/app/exchange/             code + secret -> a session
    POST /api/v2/oauth/app/{provider}/connect/   signed in: a link that starts "Connect Google"
    POST /api/v2/oauth/app/connect/finish/       signed in: code + secret -> the account connected

The provider sends the browser to the same callback as on the web (`OAuthCallbackView`). Every
route answers 404 while `APP_BROWSER_SIGNIN_ENABLED` is off.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Optional

from django.conf import settings
from django.db import IntegrityError
from django.http import HttpResponseRedirect
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from origin.models.common.app_signin_models import AppSignInKind
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.user_models import CustomUser
from origin.services import (
    app_sessions,
    app_signin,
    github_app,
    github_app_link,
    mfa,
    recent_auth,
    signin_notice,
    signup_consent,
)
from origin.services.oauth.registry import get_provider, supported_provider_names
from origin.services.security_events import record_security_event
from origin.services.session_tokens import SessionRefreshToken
from origin.services.throttles import AuthThrottle
from origin.views.common.object_body import ObjectBodyMixin
from origin.views.utils.request_validators import as_uuid, body_object

from .app_session_views import app_session_response, sent_by_browser
from .auth_views import _origin_allowed, _set_refresh_cookie
from .oauth_views import (
    OAuthCallbackView,
    _client_configured,
    _flow_open,
    _redirect_uri,
    app_page_url,
    github_app_destination,
)

logger = logging.getLogger(__name__)

LOGIN_PROVIDERS = ("google", "github", "apple")
CONNECT_PROVIDERS = ("google", "github")

# The page's own words for "this link cannot start anything".
BAD_REQUEST_REASON = "app_request_invalid"
# An app that does not use the https return yet, while it is required (MIP-4061, MIP-4112).
UPDATE_REASONS = {app_signin.DESKTOP: "update_mac_app", app_signin.PHONE: "update_phone_app"}


class AppSignInStartThrottle(AuthThrottle):
    """One per press of the button, with room for an office behind one address."""

    rate = "120/hour"
    scope = "app_signin_start"


class AppSignInPageThrottle(AuthThrottle):
    """The page's two calls."""

    rate = "240/hour"
    scope = "app_signin_page"


class AppSignInExchangeThrottle(AuthThrottle):
    """A code is 256 random bits and works once; this keeps guessing off the database."""

    rate = "120/hour"
    scope = "app_signin_exchange"


# ---- how an app gets its session ---------------------------------------------------------------


class WebCookieSession:
    """The desktop app shows genosai.dev, so it gets the web's own session: the same refresh
    cookie, set by the same function."""

    def caller_allowed(self, request: Request) -> bool:
        """Before the code is looked at. This answer sets a cookie, so another website must not be
        able to have a browser post its own code here and sign that browser in as someone else.
        A page always names its Origin on a POST; no Origin is therefore refused too, which is
        stricter than the refresh endpoint."""
        return bool(request.META.get("HTTP_ORIGIN")) and _origin_allowed(request)

    def respond(self, *, user, auth_time: int) -> Response:
        refresh = SessionRefreshToken.for_user(user)
        # When the provider confirmed the person, not when the app came back (`recent_auth`).
        refresh[recent_auth.AUTH_TIME_CLAIM] = auth_time
        response = Response({"access": str(refresh.access_token)})
        _set_refresh_cookie(response, str(refresh))
        return response


class PhoneAppSession:
    """The phone app keeps a renewal token of its own (MIP-3484, `services/app_sessions.py`)."""

    def caller_allowed(self, request: Request) -> bool:
        """This answer holds the renewal token, so it is never given to a web page, ours included."""
        return not sent_by_browser(request)

    def respond(self, *, user, auth_time: int) -> Response:
        return app_session_response(
            user,
            client_id=app_signin.PHONE,
            authenticated_at=datetime.fromtimestamp(auth_time, tz=UTC),
        )


# One entry for each kind of session an app may name in `app_signin.NATIVE_APPS`: an object with
# these two methods.
SESSION_MAKERS = {
    app_signin.SESSION_WEB_COOKIE: WebCookieSession(),
    app_signin.SESSION_APP: PhoneAppSession(),
}


def _session_maker(client_id):
    app = app_signin.NATIVE_APPS.get(client_id) if isinstance(client_id, str) else None
    maker = SESSION_MAKERS.get(app.session) if app else None
    if isinstance(maker, PhoneAppSession) and not app_sessions.is_enabled():
        return None  # so a phone sign-in is refused before the browser opens the provider
    return maker


# ---- shared ------------------------------------------------------------------------------------


class AppSignInView(ObjectBodyMixin, APIView):
    """404 while the switch is off, JSON bodies only (another site's form cannot send one), and
    answers that no cache may keep."""

    parser_classes = [JSONParser]

    def initial(self, request, *args, **kwargs):
        if not app_signin.is_enabled():
            raise NotFound()
        super().initial(request, *args, **kwargs)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


class AnonymousAppSignInView(AppSignInView):
    """Nobody is signed in yet: a bearer token is not read, so an old one cannot get in the way."""

    authentication_classes: list = []
    permission_classes = [permissions.AllowAny]


def _error(code: str, http_status: int = status.HTTP_400_BAD_REQUEST) -> Response:
    return Response({"error": code}, status=http_status)


def _provider_ready(provider_name: str) -> bool:
    return (
        provider_name in supported_provider_names()
        and _flow_open(provider_name)
        and _client_configured(provider_name)
    )


def _refused(request: Request, refusal: app_signin.CodeRefused) -> Response:
    """One answer for every code that does not work, so a caller learns nothing about why. The
    reason goes to the log, and for a real sign-in code to the person's own security log."""
    logger.warning("app sign-in code refused: %s", refusal.reason)
    grant = refusal.grant
    if grant is not None and grant.kind == AppSignInKind.LOGIN:
        _record_login_failed(request, grant, refusal.reason)
    return _error("invalid_grant")


def _record_login_failed(request: Request, grant, reason: str) -> None:
    record_security_event(
        SecurityAction.SIGNIN_FAILED,
        request=request,
        actor_label=grant.user.email,
        target_type="user",
        target_id=grant.user_id,
        metadata={"method": grant.provider, "app": grant.client_id, "reason": reason},
    )


# ---- in the browser ----------------------------------------------------------------------------


def _refuse_old_return(request: Request, app: app_signin.AppRequest) -> None:
    if app_signin.is_old_return(app, request.META.get("HTTP_USER_AGENT", "")):
        raise app_signin.AppRequestError(UPDATE_REASONS[app.client_id])


class AppSignInStartView(AnonymousAppSignInView):
    """The first address the app opens in the browser. Ties the flow to this browser with a cookie
    of its own and goes on to the provider. A request that is not right ends on our own page: an
    address that is not on the list is never redirected to."""

    throttle_classes = [AppSignInStartThrottle]

    def get(self, request: Request, provider_name: str):
        bind = app_signin.new_secret()
        try:
            ticket = request.GET.get("ticket")
            if ticket:
                url = self._connect_url(request, ticket, provider_name, bind)
            else:
                url = self._login_url(request, provider_name, bind)
        except app_signin.AppRequestError as exc:
            logger.warning("app sign-in not started: %s", exc.reason)
            shown = exc.reason in UPDATE_REASONS.values()
            reason = exc.reason if shown else BAD_REQUEST_REASON
            return HttpResponseRedirect(app_page_url(reason=reason))
        except github_app_link.LinkError:
            return HttpResponseRedirect(app_page_url(reason="team_not_allowed"))
        response = HttpResponseRedirect(url)
        app_signin.set_bind_cookie(response, bind)
        return response

    @staticmethod
    def _login_url(request: Request, provider_name: str, bind: str) -> str:
        app = app_signin.parse_app_request(request.GET)
        _refuse_old_return(request, app)
        if _session_maker(app.client_id) is None:
            raise app_signin.AppRequestError("app_not_available")
        if provider_name not in LOGIN_PROVIDERS or not _provider_ready(provider_name):
            raise app_signin.AppRequestError("provider_not_available")
        values = {}
        if signup_consent.is_accepted(request.GET.get("accepted_terms")):
            # As on the web: the moment and the version are fixed when the person agreed.
            values["terms_accepted_at"] = timezone.now().isoformat()
            values["terms_version"] = signup_consent.TERMS_VERSION
        state = app_signin.sign_state(
            app,
            intent="login",
            provider=provider_name,
            bind=app_signin.sha256_hex(bind),
            **values,
        )
        return get_provider(provider_name).authorize_url(
            state=state, intent="login", redirect_uri=_redirect_uri(provider_name)
        )

    @staticmethod
    def _connect_url(request: Request, signed: str, provider_name: str, bind: str) -> str:
        ticket = app_signin.read_ticket(signed)
        if ticket is None or ticket.get("provider") != provider_name:
            raise app_signin.AppRequestError("ticket_invalid")
        user = CustomUser.objects.filter(id=ticket["user_id"], is_active=True).first()
        if user is None or not _provider_ready(provider_name):
            raise app_signin.AppRequestError("ticket_invalid")
        app = app_signin.AppRequest(**ticket["app"])
        _refuse_old_return(request, app)
        team = None
        if provider_name == "github_app":
            team = github_app_link.resolve_link_team(user, ticket.get("team_id"))
        if not app_signin.spend_ticket(ticket):
            raise app_signin.AppRequestError("ticket_used")
        state = app_signin.sign_state(
            app,
            intent="connect",
            provider=provider_name,
            user_id=ticket["user_id"],
            team_id=ticket.get("team_id"),
            bind=app_signin.sha256_hex(bind),
        )
        if provider_name == "github_app":
            return github_app_destination(
                user=user,
                team=team,
                state=state,
                install=ticket.get("install") is True,
                install_account_id=ticket.get("install_account_id"),
            )
        return get_provider(provider_name).authorize_url(
            state=state, intent="connect", redirect_uri=_redirect_uri(provider_name)
        )


class AppSignInPendingView(AnonymousAppSignInView):
    """What `/oauth/app` shows. The cookie names the request, so there is nothing in the page's
    address to guess or to pass on."""

    throttle_classes = [AppSignInPageThrottle]

    def get(self, request: Request):
        if not _origin_allowed(request):
            return _error("origin_not_allowed", status.HTTP_403_FORBIDDEN)
        grant = app_signin.pending_grant(app_signin.bind_cookie(request))
        if grant is None:
            return _error("nothing_pending", status.HTTP_404_NOT_FOUND)
        return Response(
            {
                "id": str(grant.id),
                "kind": grant.kind,
                "app": grant.client_id,
                "provider": _shown_provider(grant.provider),
                # Login: the account the app will get. Connect: the Genos account that will get
                # the provider's account.
                "account": app_signin.shown_account(grant),
            }
        )


class AppSignInDecisionView(AnonymousAppSignInView):
    """Continue or Cancel. `id` is the request that was on the screen, so an answer to one is
    never taken for another that replaced it in this browser."""

    throttle_classes = [AppSignInPageThrottle]

    def post(self, request: Request):
        if not _origin_allowed(request):
            return _error("origin_not_allowed", status.HTTP_403_FORBIDDEN)
        body = body_object(request)
        allow = body.get("allow")
        if not isinstance(allow, bool):
            return _error("allow_required")
        bind = app_signin.bind_cookie(request)
        grant = app_signin.pending_grant(bind)
        shown: Optional[uuid.UUID] = as_uuid(body.get("id"))
        if grant is None or shown != grant.id:
            return _error("nothing_pending", status.HTTP_404_NOT_FOUND)
        if allow:
            callback = OAuthCallbackView()
            callback.request = request
            try:
                url = app_signin.issue_code(grant, bind, make_account=callback.create_app_account)
            except IntegrityError as exc:
                # The same account was being made by another request at this moment. Nothing
                # was written here and the request still waits, so the page offers another try.
                # The class only: the text of the error can quote the address.
                logger.warning("app sign-in account not made: %s", type(exc).__name__)
                return _error("try_again", status.HTTP_409_CONFLICT)
        else:
            url = app_signin.decline(grant, bind)
        if url is None:
            return _error("nothing_pending", status.HTTP_404_NOT_FOUND)
        # A person with no account has no security log, and Cancel keeps nothing of them.
        if not allow and grant.kind == AppSignInKind.LOGIN and grant.user_id:
            _record_login_failed(request, grant, "declined_in_browser")
        response = Response({"url": url})
        app_signin.clear_bind_cookie(response)
        return response


def _shown_provider(provider_name: str) -> str:
    # "Connect GitHub" is one button; which of the two GitHub flows ran is not the person's concern.
    return "github" if provider_name == "github_app" else provider_name


# ---- from the app ------------------------------------------------------------------------------


class AppSignInReturnAddressView(AnonymousAppSignInView):
    """Which https return the Mac app and the phone app may use: null while it is switched off, and
    the app then uses its own address form. The same answer for everyone."""

    throttle_classes = [AppSignInPageThrottle]

    def get(self, request: Request):
        return Response(
            {
                "mac": app_signin.offered_return(app_signin.DESKTOP),
                "phone": app_signin.offered_return(app_signin.PHONE),
            }
        )


class AppSignInExchangeView(AnonymousAppSignInView):
    """Code and secret in, session out."""

    throttle_classes = [AppSignInExchangeThrottle]

    def post(self, request: Request):
        body = body_object(request)
        maker = _session_maker(body.get("client_id"))
        if maker is None:
            return _error("invalid_client")
        if not maker.caller_allowed(request):
            return _error("origin_not_allowed", status.HTTP_403_FORBIDDEN)
        try:
            grant = app_signin.claim(body, kind=AppSignInKind.LOGIN)
        except app_signin.CodeRefused as refusal:
            return _refused(request, refusal)
        user = grant.user
        # Asked again: the account can change between the browser and the app.
        reason = None
        if not user.is_active or user.is_deleted:
            reason = "account_inactive"
        elif mfa.is_enabled(user):
            reason = "mfa_password_only"
        if reason:
            _record_login_failed(request, grant, reason)
            return _error(reason, status.HTTP_403_FORBIDDEN)
        response = maker.respond(user=user, auth_time=int(grant.ts_authenticated_at.timestamp()))
        if isinstance(maker, PhoneAppSession):
            signin_notice.after_app_signin(request, user)
        record_security_event(
            SecurityAction.SIGNIN_SUCCEEDED,
            request=request,
            actor=user,
            metadata={"method": grant.provider, "app": grant.client_id},
        )
        if isinstance(maker, WebCookieSession):
            signin_notice.after_signin(request, response, user)
        return response


class AppConnectStartView(AppSignInView):
    """ "Connect Google" / "Connect GitHub" pressed in an app. Answers the link to open in the
    browser. It names who started; that alone lets nobody finish."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request: Request, provider_name: str):
        if provider_name not in CONNECT_PROVIDERS:
            return _error("provider_not_available", status.HTTP_404_NOT_FOUND)
        # The same choice as the web's button makes (`OAuthInitiateView.post`).
        if provider_name == "github" and github_app.is_enabled():
            provider_name = "github_app"
        if not _provider_ready(provider_name):
            return _error("provider_not_available", status.HTTP_503_SERVICE_UNAVAILABLE)
        body = body_object(request)
        try:
            app = app_signin.parse_app_request(body)
        except app_signin.AppRequestError as exc:
            return _error(exc.reason)
        values = {}
        if provider_name == "github_app":
            try:
                team = github_app_link.resolve_link_team(request.user, body.get("team_id"))
            except github_app_link.LinkError as exc:
                return _error(exc.reason, exc.status)
            values = {
                "team_id": str(team.team_id),
                "install": body.get("install") is True,
                "install_account_id": github_app_link.parse_account_id(
                    body.get("install_account_id")
                ),
            }
        ticket = app_signin.sign_ticket(
            app, provider=provider_name, user_id=str(request.user.id), **values
        )
        return Response(
            {
                "url": f"{settings.BACKEND_BASE_URL}/api/v2/oauth/app/{provider_name}/start/"
                f"?ticket={ticket}"
            }
        )


class AppConnectFinishView(AppSignInView):
    """The app came back with the code. Only the person who started may finish, and only now is
    the provider asked for anything."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request: Request):
        try:
            grant = app_signin.claim(body_object(request), kind=AppSignInKind.CONNECT)
            if grant.user_id != request.user.id:
                raise app_signin.CodeRefused("code_wrong_person", grant)
        except app_signin.CodeRefused as refusal:
            return _refused(request, refusal)
        reason = OAuthCallbackView().finish_app_connect(
            user=grant.user,
            provider_name=grant.provider,
            code=grant.provider_code,
            params=grant.params,
        )
        if reason:
            return _error(reason)
        return Response({"connected": True, "provider": _shown_provider(grant.provider)})
