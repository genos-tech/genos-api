"""Sign in with Apple for the Genos phone app (MIP-3489). See `services/apple_signin.py`.

  POST /api/v2/app/session/apple/nonce/   {}
  POST /api/v2/app/session/apple/         {challenge_id, identity_token, authorization_code, name?}
  POST /api/v2/app/session/apple/create/  {signup_token, accepted_terms, team_name?}

The second answers a session, or `{terms_required: true, signup_token, email}` for a person with no
account yet; the third makes that account, its first workspace and the session. All three answer
404 while Sign in with Apple is off. A person with no account for whom Apple gives no address gets
none: 403 `email_missing`. Like every route of the app's session they are not for web
pages and read no cookie: the web's sign-in is untouched.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from origin.services import apple_signin, signup_consent
from origin.services.demo_seeder import kick_off_demo_reindex
from origin.services.first_workspace import Refused, start_first_workspace
from origin.services.guide_notes import seed_guide_notes
from origin.services.oauth.base import ProviderProfile, TokenResponse
from origin.services.starter_language import starter_language
from origin.services.throttles import AuthThrottle
from origin.views.utils.request_validators import body_object

from .app_session_views import _AppSignIn
from .oauth_views import NO_ADDRESS_REASON, OAuthCallbackView, SignInRefusal, _NewAccount

logger = logging.getLogger(__name__)


class AppleNonceThrottle(AuthThrottle):
    """One per look at the sign-in screen and one per press, many phones behind one address."""

    rate = "600/hour"
    scope = "app_apple_nonce"


class AppleSignInThrottle(AuthThrottle):
    rate = "120/hour"
    scope = "app_apple_signin"


class AppleCreateThrottle(AuthThrottle):
    rate = "60/hour"
    scope = "app_apple_create"


def _error(code: str, http_status: int = status.HTTP_400_BAD_REQUEST, **extra) -> Response:
    return Response({"error": code, **extra}, status=http_status)


def _profile(identity: apple_signin.AppleIdentity) -> ProviderProfile:
    return ProviderProfile(
        provider_user_id=identity.sub,
        email=identity.email,
        display_name=identity.name,
        email_verified=identity.email_verified,
    )


def _token_response(identity: apple_signin.AppleIdentity) -> TokenResponse:
    return TokenResponse(
        access_token=identity.access_token,
        refresh_token=identity.refresh_token,
        expires_in_seconds=identity.expires_in,
        granted_scopes=apple_signin.scopes_for(identity),
    )


def _vouched_at(identity: apple_signin.AppleIdentity) -> datetime:
    """The time of the sign-in, as Google's and GitHub's sessions carry it (`recent_auth`)."""
    return datetime.fromtimestamp(identity.vouched_at, tz=UTC)


def _refused(refusal: SignInRefusal, identity: apple_signin.AppleIdentity) -> Response:
    """Why the account cannot be used this way, and which way works. Not inside a transaction."""
    # Apple gives the name and the address when a person first agrees. With this permission ended,
    # the next press is a first one again.
    apple_signin.end_unused_grant(
        sub=identity.sub, refresh_token=identity.refresh_token, client_id=identity.client_id
    )
    if refusal.reason == NO_ADDRESS_REASON:
        # `code` is for the phone apps that do not know the reason: they say that the sign-in did
        # not finish and to try again.
        return Response(
            {"error": refusal.reason, "code": "invalid_grant"}, status=status.HTTP_403_FORBIDDEN
        )
    extra = {}
    if refusal.primary:
        extra["primary"] = refusal.primary
    if refusal.also:
        extra["also"] = list(refusal.also)
    return _error(refusal.reason, status.HTTP_403_FORBIDDEN, **extra)


class _AppleRoute(_AppSignIn, APIView):
    def initial(self, request, *args, **kwargs):
        if not apple_signin.is_enabled():
            raise NotFound()
        super().initial(request, *args, **kwargs)

    def post(self, request: Request) -> Response:
        try:
            return self.handle_body(request, body_object(request))
        except apple_signin.TokenRefused as refused:
            logger.warning("apple sign-in refused: %s", refused.reason)
            return _error("invalid_grant")
        except apple_signin.AppleUnavailable:
            return _error("apple_unavailable", status.HTTP_503_SERVICE_UNAVAILABLE)

    def keep_tokens(self, rules: OAuthCallbackView, user, identity) -> None:
        """The newest grant is the one to end when the account is deleted."""
        row = user.connected_accounts.filter(
            provider=apple_signin.PROVIDER, provider_user_id=identity.sub
        ).first()
        if row is not None:
            row.scopes = apple_signin.scopes_for(identity)
            row.provider_email = identity.email or row.provider_email
            rules._save_tokens(row, _token_response(identity))


class AppleNonceView(_AppleRoute):
    throttle_classes = [AppleNonceThrottle]

    def handle_body(self, request: Request, body: dict) -> Response:
        challenge_id, nonce = apple_signin.new_nonce()
        return Response({"challenge_id": challenge_id, "nonce": nonce})


class AppleSignInView(_AppleRoute):
    throttle_classes = [AppleSignInThrottle]

    def handle_body(self, request: Request, body: dict) -> Response:
        identity = apple_signin.verify(
            challenge_id=body.get("challenge_id"),
            identity_token=body.get("identity_token"),
            authorization_code=body.get("authorization_code"),
            name=body.get("name"),
        )
        identity = apple_signin.with_held_answer(identity)
        rules = OAuthCallbackView()
        with transaction.atomic():
            found = rules._find_login(
                provider_name=apple_signin.PROVIDER,
                profile=_profile(identity),
                terms_accepted_at=None,
                terms_version=None,
            )
        if isinstance(found, SignInRefusal):
            if found.reason != signup_consent.TERMS_REQUIRED_OAUTH_REASON:
                return _refused(found, identity)
            return Response(
                {
                    "terms_required": True,
                    "signup_token": apple_signin.hold_signup(identity),
                    "email": identity.email,
                }
            )
        self.keep_tokens(rules, found, identity)
        return self.signed_in(
            request,
            found,
            {"method": apple_signin.PROVIDER},
            authenticated_at=_vouched_at(identity),
        )


class AppleCreateView(_AppleRoute):
    """The person agreed to the terms: make the account, and a workspace to open."""

    throttle_classes = [AppleCreateThrottle]

    def handle_body(self, request: Request, body: dict) -> Response:
        if not signup_consent.is_accepted(body.get("accepted_terms")):
            return _error(signup_consent.TERMS_NOT_ACCEPTED_CODE)
        identity = apple_signin.take_signup(body.get("signup_token"))
        rules = OAuthCallbackView()
        rules.request = request
        made = False
        try:
            with transaction.atomic():
                found = rules._find_login(
                    provider_name=apple_signin.PROVIDER,
                    profile=_profile(identity),
                    terms_accepted_at=timezone.now().isoformat(),
                    terms_version=signup_consent.TERMS_VERSION,
                )
                if isinstance(found, _NewAccount):
                    found = rules._create_account(
                        provider_name=apple_signin.PROVIDER,
                        profile=_profile(identity),
                        token_response=_token_response(identity),
                        new=found,
                    )
                    made = True
        except IntegrityError:
            # Two requests made the same account at once; the other one won.
            return _error("try_again", status.HTTP_409_CONFLICT)
        if isinstance(found, SignInRefusal):
            return _refused(found, identity)
        if made:
            _first_workspace(
                found, body.get("team_name"), starter_language(found, request, body.get("language"))
            )
        else:
            self.keep_tokens(rules, found, identity)
        return self.signed_in(
            request,
            found,
            {"method": apple_signin.PROVIDER, "new": made},
            authenticated_at=_vouched_at(identity),
        )


def _first_workspace(user, name, language) -> None:
    """A new person of the phone app has no page to make a workspace on, so they get the one the
    web would make for them. Who may have one is `first_workspace`'s rule (not someone who was
    invited, for one). Best-effort: the account stands without it."""
    try:
        outcome = start_first_workspace(user, name=name, with_starter=True, language=language)
        if isinstance(outcome, Refused):
            return
        team, _ = outcome
        if seed_guide_notes(user, team, language=language):
            kick_off_demo_reindex(team.team_id, entity_types=("note", "note_folder"))
    except Exception:  # noqa: BLE001
        logger.exception("apple sign-up: first workspace failed for user=%s", user.pk)
