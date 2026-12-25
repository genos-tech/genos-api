"""Signing in and confirming with a passkey (MIP-2981, plan sections 6.4 and 6.5).

    POST /api/v2/user/signin/passkey/options/      {}                              -> {challenge_id, publicKey}
    POST /api/v2/user/signin/passkey/verify/       {challenge_id, credential}      -> a session, as password sign-in
    POST /api/v2/user/signin/mfa/passkey/options/  {mfa_token}                     -> {challenge_id, publicKey}
    POST /api/v2/user/signin/mfa/passkey/          {mfa_token, challenge_id, credential} -> a session
    POST /api/v2/user/passkeys/reauth/options/     {}  (signed in)                 -> {challenge_id, publicKey}
    POST /api/v2/user/confirm-passkey/             {challenge_id, credential} (signed in) -> {recent_auth_token}

Everything answers 404 until `PASSKEYS_ENABLED`, before anything else is looked at.

**Sign-in takes no email and looks up no account**, and every failure is the same 401
(`passkey_not_accepted`), so the pair says nothing about who has an account. There is no
Turnstile here: an assertion cannot be made without the private key, and a widget would break
browser autofill, which starts before it could be solved. The per-IP throttles stay.

A passkey with user verification is the device plus the face, fingerprint or PIN, so it is NOT
followed by the six-digit code. It is the only path that skips it, and it mints the session
through `CustomTokenObtainPairSerializer.get_token`, exactly as every other sign-in does.
"""

from __future__ import annotations

import logging

from django.contrib.auth.models import update_last_login
from django.http import Http404, JsonResponse
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings

from origin.models.common.security_event_models import SecurityAction
from origin.serializers.common.user_serializers import (
    CustomTokenObtainPairSerializer,
    UserSerializer,
)
from origin.services import (
    mfa,
    passkey_auth,
    passkey_challenges,
    passkeys,
    recent_auth,
    signin_notice,
)
from origin.services.security_events import record_security_event
from origin.services.session_auth import SessionJWTAuthentication
from origin.services.throttles import AuthThrottle, WindowRateThrottle, with_defaults
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.common.mfa_views import _locked
from origin.views.common.object_body import TEXT_PARSERS, ObjectBodyMixin
from origin.views.utils.request_validators import body_object

from .auth_views import SignInRequestAllowed, _set_refresh_cookie, _signed_in_response
from .passkey_views import refusal, unavailable

logger = logging.getLogger(__name__)

NOT_ACCEPTED = "passkey_not_accepted"
_NOT_ACCEPTED_TEXT = "That passkey didn't work. Try again, or sign in with your password."


# Refusals of "Confirm it's you" that count as a wrong answer. An expired or already used
# challenge (a double click, a slow prompt) is not one.
_GUESS_REASONS = frozenset(
    {"unknown_credential", "other_account", "handle_mismatch", "bad_assertion", "counter"}
)


class PasskeySignInBurstThrottle(AuthThrottle):
    rate = "60/min"
    scope = "passkey_signin_burst"


class PasskeySignInSustainedThrottle(AuthThrottle):
    rate = "600/hour"
    scope = "passkey_signin_sustained"


class PasskeyReauthThrottle(WindowRateThrottle):
    """Confirming with a passkey, per person. Fail closed, as confirming with the password is."""

    rate = "30/hour"
    scope = "passkey_reauth"
    fail_closed = True


def _not_accepted() -> Response:
    return refusal(NOT_ACCEPTED, _NOT_ACCEPTED_TEXT, status.HTTP_401_UNAUTHORIZED)


def _options_response(challenge_id, options) -> Response:
    response = Response({"challenge_id": challenge_id, "publicKey": options})
    response["Cache-Control"] = "no-store"
    return response


class _PublicPasskeyView(ObjectBodyMixin, APIView):
    """Public, no cookie or bearer token means anything here; 404 while the switch is off."""

    parser_classes = TEXT_PARSERS
    # What the challenges are made for. The phone app's routes have their own two, and their own
    # session (`app_session_views`).
    signin_purpose = "signin"
    second_step_purpose = "second_step"

    permission_classes = [permissions.AllowAny]
    authentication_classes: list = []
    throttle_classes = [PasskeySignInBurstThrottle, PasskeySignInSustainedThrottle]

    def initial(self, request, *args, **kwargs):
        if not passkeys.enabled():
            raise Http404
        super().initial(request, *args, **kwargs)

    def signed_in(self, request, user, metadata: dict):
        return _mint_session(request, user, metadata=metadata)


def _mint_session(request, user, *, metadata: dict) -> JsonResponse:
    """The finished sign-in: the same pair, body and cookie as the password and two-step paths."""
    refresh = CustomTokenObtainPairSerializer.get_token(user)
    if jwt_api_settings.UPDATE_LAST_LOGIN:
        update_last_login(None, user)
    record_security_event(
        SecurityAction.SIGNIN_SUCCEEDED, request=request, actor=user, metadata=metadata
    )
    response = JsonResponse(
        _signed_in_response(UserSerializer(user).data, str(refresh.access_token))
    )
    _set_refresh_cookie(response, str(refresh))
    signin_notice.after_signin(request, response, user)
    return response


def _record_refusal(request, exc: passkey_auth.AuthRefused, *, stage: str) -> None:
    """The reason goes to the trail (against the owner when the credential is theirs), never
    into the answer."""
    owner = exc.passkey.user if exc.passkey is not None and exc.reason != "other_account" else None
    # The owner is the target, not the actor, as for a wrong password: nobody has signed in.
    record_security_event(
        SecurityAction.SIGNIN_FAILED,
        request=request,
        target_type="user" if owner else "",
        target_id=owner.pk if owner else "",
        metadata={"method": "passkey", "stage": stage, "reason": exc.reason},
    )


class PasskeySignInOptionsView(_PublicPasskeyView):
    def post(self, request):
        try:
            challenge_id, options = passkey_auth.begin_signin(self.signin_purpose)
        except passkey_challenges.ChallengeStoreUnavailable:
            return unavailable()
        return _options_response(challenge_id, options)


class PasskeySignInVerifyView(_PublicPasskeyView):
    permission_classes = [permissions.AllowAny, SignInRequestAllowed]

    def post(self, request):
        body = body_object(request)
        try:
            passkey = passkey_auth.verify(
                body.get("credential"),
                body.get("challenge_id"),
                self.signin_purpose,
                request=request,
            )
        except passkey_auth.AuthRefused as exc:
            _record_refusal(request, exc, stage="signin")
            return _not_accepted()
        except passkey_challenges.ChallengeStoreUnavailable:
            return unavailable()
        return self.signed_in(
            request, passkey.user, {"method": "passkey", "passkey_id": str(passkey.id)}
        )


class PasskeySecondStepOptionsView(_PublicPasskeyView):
    def post(self, request):
        user = mfa.read_pending_token(body_object(request).get("mfa_token"))
        if user is None:
            return refusal(
                "mfa_token_invalid",
                "That sign-in expired. Enter your password again.",
                status.HTTP_401_UNAUTHORIZED,
            )
        try:
            mfa.assert_unlocked(user)
            challenge_id, options = passkey_auth.begin_for_user(user, self.second_step_purpose)
        except mfa.Locked as exc:
            return _locked(exc)
        except mfa.NotEnabled:
            return refusal(
                "mfa_token_invalid",
                "That sign-in expired. Enter your password again.",
                status.HTTP_401_UNAUTHORIZED,
            )
        except passkey_auth.NoPasskeys:
            return refusal(
                "passkey_unavailable_for_account",
                "There is no passkey to use. Use your code instead.",
                status.HTTP_400_BAD_REQUEST,
            )
        except passkey_challenges.ChallengeStoreUnavailable:
            return unavailable()
        return _options_response(challenge_id, options)


class PasskeySecondStepView(_PublicPasskeyView):
    """The second step of a password sign-in, with a passkey instead of a code. The pending token
    names the account; a passkey of anyone else is refused and counted like a wrong code."""

    permission_classes = [permissions.AllowAny, SignInRequestAllowed]

    def post(self, request):
        body = body_object(request)
        user = mfa.read_pending_token(body.get("mfa_token"))
        if user is None:
            return refusal(
                "mfa_token_invalid",
                "That sign-in expired. Enter your password again.",
                status.HTTP_401_UNAUTHORIZED,
            )
        try:
            mfa.assert_unlocked(user)
            passkey = passkey_auth.verify(
                body.get("credential"),
                body.get("challenge_id"),
                self.second_step_purpose,
                user=user,
                request=request,
            )
        except mfa.Locked as exc:
            return _locked(exc)
        except mfa.NotEnabled:
            return refusal(
                "mfa_token_invalid",
                "That sign-in expired. Enter your password again.",
                status.HTTP_401_UNAUTHORIZED,
            )
        except passkey_auth.AuthRefused as exc:
            _record_refusal(request, exc, stage="second_step")
            mfa.note_passkey_failure(user, request=request)
            return _not_accepted()
        except passkey_challenges.ChallengeStoreUnavailable:
            return unavailable()
        mfa.note_passkey_success(user)
        return self.signed_in(
            request,
            user,
            {
                "method": "password",
                "second_factor": "passkey",
                "passkey_id": str(passkey.id),
            },
        )


class _ReauthView(AuthenticatedAPIView):
    authentication_classes = [SessionJWTAuthentication]
    throttle_classes = with_defaults(PasskeyReauthThrottle)

    def initial(self, request, *args, **kwargs):
        if not passkeys.enabled():
            raise Http404
        super().initial(request, *args, **kwargs)


class PasskeyReauthOptionsView(_ReauthView):
    def post(self, request):
        try:
            challenge_id, options = passkey_auth.begin_for_user(request.user, "reauth")
        except passkey_auth.NoPasskeys:
            return refusal(
                "passkey_unavailable_for_account",
                "You have no passkey to use.",
                status.HTTP_400_BAD_REQUEST,
            )
        except passkey_challenges.ChallengeStoreUnavailable:
            return unavailable()
        return _options_response(challenge_id, options)


class ConfirmPasskeyView(_ReauthView):
    """ "Confirm it's you" with a passkey: the same short-lived token `confirm-password/` gives,
    marked as earned with a passkey (only a gate that insists on the password tells them apart)."""

    def post(self, request):
        body = body_object(request)
        try:
            passkey = passkey_auth.verify(
                body.get("credential"),
                body.get("challenge_id"),
                "reauth",
                user=request.user,
                request=request,
            )
        except passkey_auth.AuthRefused as exc:
            if exc.reason in _GUESS_REASONS:
                recent_auth.note_failure(request.user, request)
            return _not_accepted()
        except passkey_challenges.ChallengeStoreUnavailable:
            return unavailable()
        record_security_event(
            SecurityAction.PASSKEY_REAUTH,
            request=request,
            actor=request.user,
            target_type="passkey",
            target_id=passkey.id,
            metadata={"passkey_id": str(passkey.id)},
        )
        response = Response(
            {
                "required": True,
                "recent_auth_token": recent_auth.issue(request.user, by=recent_auth.BY_PASSKEY),
                "expires_in": recent_auth.WINDOW_SECONDS,
            }
        )
        response["Cache-Control"] = "no-store"
        return response
