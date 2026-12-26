"""The phone app's session (MIP-3484). See `services/app_sessions.py`.

  Sign in
    POST /api/v2/app/session/password/              {email, password, turnstile_token}
    POST /api/v2/app/session/mfa/                   {mfa_token, code}
    POST /api/v2/app/session/passkey/options/       {}
    POST /api/v2/app/session/passkey/verify/        {challenge_id, credential}
    POST /api/v2/app/session/mfa/passkey/options/   {mfa_token}
    POST /api/v2/app/session/mfa/passkey/           {mfa_token, challenge_id, credential}
  Afterwards
    POST /api/v2/app/session/renew/                 {renewal_token}
    POST /api/v2/app/session/end/                   {renewal_token}

Google and GitHub come in through the browser: `AppSignInExchangeView` in `app_signin_views.py`.

A finished sign-in answers `{access, expires_in, renewal_token, account}`; renewing answers the
first three. "This session is over" is always 401 with `{"error": "session_ended"}`, and nothing
else is: the app signs the person out on that answer only.

Signing in is the web's own code: the same checks, limits and locks, run by the same views. Only
the last step differs. No route here reads or sets a cookie. Every route but `end/` answers 404
while `APP_SESSION_ENABLED` is off: a person can always sign out.
"""

from __future__ import annotations

import logging

from django.contrib.auth.models import update_last_login
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.serializers import TokenObtainSerializer
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings

from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMembers
from origin.services import app_sessions, signin_notice
from origin.services.app_signin import PHONE
from origin.services.security_events import record_security_event
from origin.services.throttles import AuthThrottle
from origin.views.common.object_body import ObjectBodyMixin, TextJSONParser
from origin.views.utils.request_validators import body_object

from .auth_views import CustomTokenObtainPairView
from .mfa_views import SignInMfaView
from .passkey_signin_views import (
    PasskeySecondStepOptionsView,
    PasskeySecondStepView,
    PasskeySignInOptionsView,
    PasskeySignInVerifyView,
)

logger = logging.getLogger(__name__)


class AppRenewThrottle(AuthThrottle):
    """A volume cap, not a guard against guessing: a token is 256 random bits. Wide, because many
    phones share one address of a mobile network, and open when the counter store is down: nobody
    may be cut off by that."""

    rate = "3000/hour"
    scope = "app_session_renew"
    fail_closed = False


# ---- who may call ------------------------------------------------------------------------------


def sent_by_browser(request: Request) -> bool:
    """A browser names the page's `Origin` on every POST and adds `Sec-Fetch-*` to every request,
    and a script can neither remove nor change them. The app sends none of these. What a request
    without them is allowed to do is decided by its credentials, never by their absence."""
    return "HTTP_ORIGIN" in request.META or any(
        name.startswith("HTTP_SEC_FETCH_") for name in request.META
    )


class NotABrowser(permissions.BasePermission):
    def has_permission(self, request, view) -> bool:
        if sent_by_browser(request):
            raise PermissionDenied({"error": "origin_not_allowed"})
        return True


class AppSessionRoute(ObjectBodyMixin):
    """List it first. 404 while the switch is off, not for web pages, JSON bodies only, no cookie
    and no bearer token read, and answers that no cache may keep."""

    works_while_off = False
    parser_classes = [TextJSONParser]
    authentication_classes: list = []
    permission_classes = [permissions.AllowAny, NotABrowser]

    def initial(self, request, *args, **kwargs):
        if not (self.works_while_off or app_sessions.is_enabled()):
            raise NotFound()
        super().initial(request, *args, **kwargs)
        request.data  # a body that is not JSON is a 415, also where no field of it is read

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


# ---- answers -----------------------------------------------------------------------------------


def _token_fields(tokens: app_sessions.Tokens) -> dict:
    return {
        "access": tokens.access,
        "expires_in": tokens.expires_in,
        "renewal_token": tokens.renewal_token,
    }


def _account(user) -> dict:
    """Who the app is signed in as, for it to show. `team_id` is null when there is not exactly
    one: the app asks `team/getMyTeams/` then, and nothing is guessed here."""
    teams = TeamMembers.objects.filter(
        attendee=user, is_deleted=False, team__isnull=False, team__is_deleted=False
    ).values_list("team_id", flat=True)[:2]
    team_ids = list(teams)
    return {
        "user_id": str(user.pk),
        "name": user.username,
        "email": user.email,
        "team_id": str(team_ids[0]) if len(team_ids) == 1 else None,
    }


def app_session_response(user, *, client_id: str, authenticated_at=None) -> Response:
    tokens = app_sessions.start(user, client_id=client_id, authenticated_at=authenticated_at)
    return Response({**_token_fields(tokens), "account": _account(user)})


def _over() -> Response:
    return Response({"error": "session_ended"}, status=status.HTTP_401_UNAUTHORIZED)


# ---- sign in -----------------------------------------------------------------------------------


class _AppSignIn(AppSessionRoute):
    """The web's sign-in views with the app's session at the end."""

    signin_purpose = "app_signin"
    second_step_purpose = "app_second_step"

    def signed_in(self, request, user, metadata: dict, *, authenticated_at=None) -> Response:
        response = app_session_response(user, client_id=PHONE, authenticated_at=authenticated_at)
        if jwt_api_settings.UPDATE_LAST_LOGIN:
            update_last_login(None, user)
        signin_notice.after_app_signin(request, user)
        record_security_event(
            SecurityAction.SIGNIN_SUCCEEDED,
            request=request,
            actor=user,
            metadata={**metadata, "app": PHONE},
        )
        return response


class _PasswordSerializer(TokenObtainSerializer):
    """Checks the address and the password as the web's does, and makes no token."""

    def validate(self, attrs):
        super().validate(attrs)
        return {"user": self.user}


class AppPasswordView(_AppSignIn, CustomTokenObtainPairView):
    serializer_class = _PasswordSerializer

    def signed_in(self, request, data) -> Response:
        return super().signed_in(request, data["user"], {"method": "password"})


class AppMfaView(_AppSignIn, SignInMfaView):
    pass


class AppPasskeyOptionsView(_AppSignIn, PasskeySignInOptionsView):
    pass


class AppPasskeyVerifyView(_AppSignIn, PasskeySignInVerifyView):
    pass


class AppSecondStepOptionsView(_AppSignIn, PasskeySecondStepOptionsView):
    pass


class AppSecondStepView(_AppSignIn, PasskeySecondStepView):
    pass


# ---- afterwards --------------------------------------------------------------------------------


class _RenewalTokenView(AppSessionRoute, APIView):
    throttle_classes = [AppRenewThrottle]

    def post(self, request: Request) -> Response:
        token = body_object(request).get("renewal_token")
        if not isinstance(token, str) or not token:
            return Response({"error": "renewal_token_required"}, status=status.HTTP_400_BAD_REQUEST)
        return self.handle_token(request, token)


class AppSessionRenewView(_RenewalTokenView):
    def handle_token(self, request: Request, token: str) -> Response:
        try:
            tokens = app_sessions.renew(token)
        except app_sessions.TryAgain:
            return Response({"error": "try_again"}, status=status.HTTP_409_CONFLICT)
        except app_sessions.SessionOver as over:
            logger.info("app session not renewed: %s", over.reason)
            if over.person is not None:
                crossed = over.reason == over.CROSSED
                record_security_event(
                    SecurityAction.RENEWALS_CROSSED if crossed else SecurityAction.REFRESH_REUSED,
                    request=request,
                    actor=over.person,
                    metadata={"app": PHONE},
                )
            return _over()
        return Response(_token_fields(tokens))


class AppSessionEndView(_RenewalTokenView):
    """Sign out. The answer is the same whether or not there was a session, so it tells nothing."""

    works_while_off = True

    def handle_token(self, request: Request, token: str) -> Response:
        user = app_sessions.end(token)
        if user is not None:
            record_security_event(
                SecurityAction.SIGNOUT, request=request, actor=user, metadata={"app": PHONE}
            )
        return Response({"ended": True})
