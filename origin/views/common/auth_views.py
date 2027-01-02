import hashlib
import logging
import secrets
import uuid
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from rest_framework import mixins, permissions, status, viewsets
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, UnsupportedMediaType
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.utils import get_md5_hash_password
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from apis.request_id import describe_exception
from origin.models.common.passkey_models import UserPasskey
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMaster
from origin.search_engine.team_reindex import mark_indexing
from origin.services import (
    daily_totals,
    demo_v2,
    mfa,
    passkeys,
    push_registrations,
    signin_backoff,
    signin_notice,
    turnstile,
)
from origin.services.credential_revocation import end_all_credentials, recent_webhooks
from origin.services.demo_seeder import (
    DEMO_LANGUAGES,
    DEMO_PROVISION_MAX_FAILURES,
    create_demo_people,
    delete_demo_environment,
    demo_provision_failures,
    is_demo_workspace_provisioned,
    start_demo_provisioning,
)
from origin.services.security_events import record_security_event, typed_address_label
from origin.services.session_auth import SessionJWTAuthentication, session_is_current
from origin.services.session_tokens import SessionRefreshToken
from origin.services.throttles import AuthThrottle, WindowRateThrottle, count_use
from origin.views.utils.request_validators import body_object

from .base_auth_api_view import AuthenticatedAPIView
from .object_body import TEXT_PARSERS, ObjectBodyMixin

logger = logging.getLogger(__name__)


def _set_refresh_cookie(response, refresh_value: str) -> None:
    """Centralised helper so every place that issues a refresh cookie
    uses the exact same SameSite/Secure/HttpOnly attributes. Different
    attributes between set/delete cause the browser to keep stale
    cookies in production.

    `max_age` matters as much as the security attributes. Without it the
    browser treats this as a SESSION cookie and drops it when the browser
    (or the installed PWA) is fully closed — so the user was signed out
    by quitting the app, even though the refresh token inside was still
    valid for days. Pinning it to REFRESH_TOKEN_LIFETIME makes the cookie
    last exactly as long as the credential it carries: closing the app
    stops ending the session, while an expired or revoked token still
    does.

    Rotation keeps this from becoming a fixed 7-day clock: every refresh
    issues a new token and re-sets this cookie, so an active user's
    window rolls forward and only real inactivity expires it.
    """
    response.set_cookie(
        key="refresh",
        value=refresh_value,
        httponly=True,
        secure=settings.AUTH_COOKIE_SECURE,
        samesite=settings.AUTH_COOKIE_SAMESITE,
        max_age=int(settings.SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"].total_seconds()),
    )


def _origin_allowed(request) -> bool:
    """False when the request names an `Origin` that is not one of our frontends (MIP-1882).

    The two endpoints that read the refresh cookie (refresh, signout) refuse a foreign Origin before
    touching the cookie: defence in depth next to the Lax cookie. No Origin header is allowed
    (same-origin navigations and non-browser clients send none, and a cross-site POST under Lax
    carries no cookie anyway). The literal "null" (sandboxed frames, redirects) is refused. Not
    `CORS_ALLOW_ALL_ORIGINS`: it is on under DEBUG.
    """
    # Browsers label who started the request. A cross-site one is never ours, and this also covers
    # the GET that a link or redirect from another site sends with the Lax cookie and no Origin.
    if request.META.get("HTTP_SEC_FETCH_SITE") == "cross-site":
        return False
    origin = request.META.get("HTTP_ORIGIN")
    if not origin:
        return True
    return origin.rstrip("/") in {o.rstrip("/") for o in settings.CORS_ALLOWED_ORIGINS}


_FOREIGN_ORIGIN = {"error": "Origin not allowed"}
_NOT_JSON = {"error": "Send the request as JSON"}


class SignInRequestAllowed(permissions.BasePermission):
    """What a request to a route that signs a person in must look like (MIP-3508): JSON, and from
    one of our frontends when it names an `Origin` (`_origin_allowed`; the phone app sends none).

    A permission, so DRF runs it before the throttles and before anything reads the body.
    """

    def has_permission(self, request, view) -> bool:
        if not _origin_allowed(request):
            raise PermissionDenied(_FOREIGN_ORIGIN)
        media_type = (request.content_type or "").split(";")[0].strip().lower()
        if media_type != "application/json":
            raise UnsupportedMediaType(media_type, detail=_NOT_JSON)
        return True


from origin.serializers.common.user_serializers import (
    CustomTokenObtainPairSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    ResendVerificationSerializer,
    UserCreateSerializer,
    UserSerializer,
)
from origin.services import (
    first_month_trial,
    password_policy,
    signup_browser,
    signup_consent,
    start_here_note,
)
from origin.services.email import run_after_response, send_templated_email

User = get_user_model()


# --------------------------------------------------------------------------- #
# Per-IP throttles for the unauthenticated auth endpoints.                    #
#                                                                             #
# Same pattern as DemoSignInThrottle below: AuthThrottle subclasses with an   #
# explicit `rate` (so the numbers live next to the endpoints they guard).     #
# AuthThrottle refuses when Redis can't be read, where a plain                #
# AnonRateThrottle would allow everything (MIP-724). Client IP resolution     #
# behind the Railway/Cloud Run edge is handled by                             #
# REST_FRAMEWORK["NUM_PROXIES"] in settings — without it every user would     #
# share the proxy's address and one attacker could exhaust the bucket for     #
# everyone.                                                                   #
# --------------------------------------------------------------------------- #


class SignInBurstThrottle(AuthThrottle):
    """Caps online password guessing without bothering real users — a
    human retrying a forgotten password stays far under 20/min."""

    rate = "20/min"
    scope = "signin_burst"


class SignInSustainedThrottle(AuthThrottle):
    """Backstop for low-and-slow guessing that ducks the burst limit."""

    rate = "300/hour"
    scope = "signin_sustained"


class SignUpThrottle(AuthThrottle):
    """Each signup writes a user row and sends a verification email —
    uncapped, it's a mass-registration + email-spam vector."""

    rate = "20/hour"
    scope = "signup"


class PasswordResetRequestThrottle(AuthThrottle):
    """Each hit can send an email; uncapped it's an email-bombing vector
    (the enumeration-safe 200 also hides abuse from the caller)."""

    rate = "10/hour"
    scope = "password_reset"


class PasswordResetConfirmThrottle(AuthThrottle):
    """Token brute-force is already infeasible (256-bit random, hashed,
    short TTL); this just keeps volumetric guessing off the DB."""

    rate = "20/hour"
    scope = "password_reset_confirm"


class ResendVerificationThrottle(AuthThrottle):
    rate = "6/hour"
    scope = "resend_verification"


class VerifyEmailThrottle(AuthThrottle):
    """The token is 256-bit random, so guessing is infeasible; this keeps volumetric hits (each is
    a DB lookup) off the database. A real person opens the link once or twice (MIP-2232)."""

    rate = "60/hour"
    scope = "verify_email"


class OAuthCallbackThrottle(AuthThrottle):
    """The provider redirect lands here once per sign-in, and each one exchanges a code with the
    provider and may create an account. Per address, with room for an office behind one NAT."""

    rate = "120/hour"
    scope = "oauth_callback"


class TokenRefreshThrottle(AuthThrottle):
    """Every page load or new tab refreshes (the access token lives in memory), so this is a volume
    cap for a shared office address, not a guessing guard. Generous for a shared address; and it fails OPEN: a cache outage must not sign
    everyone out the moment their access token expires (the refresh token is the secret here)."""

    rate = "1200/hour"
    scope = "token_refresh"
    fail_closed = False


class UserViewSet(mixins.CreateModelMixin, viewsets.GenericViewSet):
    """Signup endpoint. Deliberately create-only: the URLconf maps just
    `{"post": "create"}`, and narrowing from ModelViewSet guarantees a
    future router registration can't accidentally expose AllowAny
    list/retrieve/update/delete over the full user table."""

    queryset = User.objects.all()
    # Anyone may register; an invite signup also signs in.
    permission_classes = [permissions.AllowAny, SignInRequestAllowed]
    parser_classes = TEXT_PARSERS
    throttle_classes = [SignUpThrottle]

    def get_serializer_class(self):
        if self.action == "create":
            return UserCreateSerializer
        return UserSerializer

    def create(self, request, *args, **kwargs):
        """Register a user. For email/password signups, send a verification
        link instead of issuing JWTs — the user must click the link before
        they can sign in. Non-email paths (none currently use this endpoint
        but kept defensively) still receive immediate tokens."""
        # The human check first (MIP-2294): off unless configured.
        if (refused := turnstile.refusal(request)) is not None:
            return refused

        # Signing up is agreeing to the Terms and the Privacy Policy, and
        # the person says so on the signup screen. Refuse before anything
        # is validated or written, so a refusal leaves no account behind.
        # The record (when, which text) is stored with the account below.
        body = request.data
        if not signup_consent.is_accepted(
            body.get("accepted_terms") if hasattr(body, "get") else None
        ):
            return Response(
                {
                    "code": signup_consent.TERMS_NOT_ACCEPTED_CODE,
                    "message": "You must accept the Terms of Service and the Privacy Policy.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # An address that already has an account gets the same answer as a new one (MIP-2232):
        # "we sent an email". Every other field is validated first, exactly as for a new address,
        # so a bad password or invite token answers 400 either way. The owner gets a different
        # email ("you already have an account", or a link to choose a password if they never
        # verified), so nobody can ask this open endpoint whether an address is registered.
        typed_email = body.get("email") if hasattr(body, "get") else None
        existing = None
        if isinstance(typed_email, str) and typed_email.strip():
            existing = User.objects.with_email(typed_email.strip()).first()
        serializer = UserCreateSerializer(
            data=request.data,
            context={**self.get_serializer_context(), "allow_existing_email": existing is not None},
        )
        if not serializer.is_valid():
            body_out = {"message": serializer.errors.items()}
            # A refused password carries a stable code so the client can say why in the
            # member's language (MIP-2238); other 400s keep their old shape.
            if "password" in serializer.errors:
                body_out.update(password_policy.rejection_payload(serializer.errors["password"]))
            return Response(body_out, status=status.HTTP_400_BAD_REQUEST)

        if existing is not None:
            # The new path pays for a password hash; so does this one, so the two take alike.
            make_password(serializer.validated_data["password"])
            if existing.is_deleted or existing.is_system_user:
                pass  # no inbox to tell; the answer is still the same
            elif not _awaits_verification(existing):
                _send_existing_account_notice(existing)
            elif _may_mail_verification(existing) and (
                raw := _sign_up_again(existing, serializer.validated_data["username"])
            ):
                _send_choose_password_email_after_response(existing, raw)
            response = Response(
                {
                    "message": "verification_email_sent",
                    "email": User.objects.normalize_email(typed_email.strip()),
                },
                status=status.HTTP_201_CREATED,
            )
            # The same cookie as for a new address. An earlier sign-up's no longer counts.
            signup_browser.give(response, known_account=existing)
            return response

        user = serializer.save(**signup_consent.acceptance_fields())

        # The one "Start here" note every new account gets (MIP-1555). After the
        # account exists, before either branch below; never raises, never needed
        # for the signup to succeed.
        start_here_note.create_for(user, request=request)

        # Invite-signup path. The token was validated in the serializer
        # (live + invited_email matches this signup), so receiving it proves
        # inbox ownership: skip the verification email and mint a JWT so the
        # client is authenticated immediately. The actual team-join is left
        # to the frontend consume funnel (POST /team/invite/accept/ from
        # /jointeam), so the new-account and existing-account paths are
        # identical post-auth (sign in → /jointeam → accept → /workspace).
        invite_token = (request.data.get("invite_token") or "").strip()
        if invite_token and user.primary_auth_provider == "email":
            if not user.is_email_verified:
                user.is_email_verified = True
                user.save(update_fields=["is_email_verified"])
            # The token proved the inbox, so the first month of Core can start now
            # (MIP-1737). A no-op while the offer is off; never raises.
            first_month_trial.start_for_new_account(user)
            refresh = SessionRefreshToken.for_user(user)
            record_security_event(
                SecurityAction.SIGNIN_SUCCEEDED,
                request=request,
                actor=user,
                metadata={"method": "invite_signup"},
            )
            response = JsonResponse(
                {
                    "access": str(refresh.access_token),
                    "user": {
                        "username": user.username,
                        "email": user.email,
                        "id": str(user.id),
                    },
                    "message": "invite_signup_complete",
                },
                status=status.HTTP_201_CREATED,
            )
            _set_refresh_cookie(response, str(refresh))
            signin_notice.after_signin(request, response, user)
            return response

        if user.primary_auth_provider == "email":
            raw = _issue_verification_token(user)
            # After the response, like the existing-account notice above, so the two answers take
            # the same time. A failure doesn't fail the signup; the user can request a resend.
            _send_verification_email_after_response(user, raw)
            response = Response(
                {"message": "verification_email_sent", "email": user.email},
                status=status.HTTP_201_CREATED,
            )
            # The link in that mail may sign this browser in (`VerifyEmailSignInView`).
            signup_browser.give(response, new_account=user)
            return response

        # (Defensively) non-email providers: none reach this endpoint
        # today, but they have no inbox to verify, so return a JWT for
        # immediate use.
        refresh = SessionRefreshToken.for_user(user)
        response = Response(
            {
                "access": str(refresh.access_token),
                "user": {"username": user.username, "email": user.email, "id": user.id},
                "message": "User creation completed",
            },
            status=status.HTTP_201_CREATED,
        )
        _set_refresh_cookie(response, str(refresh))
        return response


def _record_signin_failed(request, email, *, reason: str) -> None:
    """A refused sign-in. The address typed is the label (masked, and only if
    it is an address: the box is where a password is pasted by mistake,
    MIP-1789); the account it names, when one exists, is the target, so its
    owner's trail shows the attempt."""
    email = str(email or "")
    target = User.objects.with_email(email).only("pk").first() if email else None
    record_security_event(
        SecurityAction.SIGNIN_FAILED,
        request=request,
        actor_label=typed_address_label(email),
        target_type="user" if target else "",
        target_id=target.pk if target else "",
        metadata={"method": "password", "reason": reason},
    )


def _signed_in_response(user_data: dict, access: str) -> dict:
    """The body of a finished sign-in, shared by the password step and the two-factor step.

    The refresh token is not in it: it travels only in the HttpOnly cookie (MIP-3507).
    """
    return {
        "access": access,
        "username": user_data["username"],
        "user_id": user_data["id"],
        "email": user_data["email"],
        "profile_image_file_name": user_data["profile_image_file_name"],
        "ts_joined_at": user_data["ts_created_at"],
        "is_offline_forced": user_data["is_offline_forced"],
        "role": user_data["role"],
        # The client mirrors these into localStorage and builds
        # `myself` from it, so without them your own profile card
        # comes back blank after every sign-out.
        "current_location": user_data["current_location"],
        "about_me": user_data["about_me"],
        "custom_status": user_data["custom_status"],
        # The client sends no analytics for a marked account (MIP-2653), from its first page.
        "is_internal": user_data["is_internal"],
    }


class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer  # Use custom serializer
    permission_classes = [permissions.AllowAny, SignInRequestAllowed]
    parser_classes = TEXT_PARSERS
    # Burst + sustained pair: the burst cap stops fast credential
    # stuffing, the sustained cap stops the slow variant that stays
    # under it. Successful sign-ins count too, but 300/hour/IP is far
    # beyond any legitimate use.
    throttle_classes = [SignInBurstThrottle, SignInSustainedThrottle]

    def post(self, request, *args, **kwargs):
        # Email-verification gate. We check before delegating to
        # `super().post()` so we never mint a token for an unverified
        # account. The `check_password` guard ensures `email_not_verified`
        # is only revealed once credentials are otherwise valid — wrong
        # passwords still flow through to the normal 401 below, so this
        # doesn't leak account existence.
        body = body_object(request)
        email = body.get("email")
        password = body.get("password")
        # Per-account backoff (MIP-2237), keyed on the typed address, so the answer is the
        # same for an address with no account.
        locked = signin_backoff.check(email)
        if locked is not None:
            return locked
        # The human check, before the password is looked at (MIP-2294). A refusal is not a
        # password failure, so it neither counts toward the backoff nor says whether the
        # address exists.
        if (refused := turnstile.refusal(request)) is not None:
            return refused
        # The serializer below reads a number as its text (`5` signs in as "5"), so the
        # gate has to check that text too: `check_password` raises (a 500) for a number,
        # and skipping the gate for one would let it past `email_not_verified`. Anything
        # else that is not text is the serializer's to refuse, and is not checked here.
        if isinstance(password, (int, float)) and not isinstance(password, bool):
            password = str(password)
        if email and password and isinstance(password, str):
            unverified = User.objects.with_email(email).first()
            if (
                unverified is not None
                and unverified.primary_auth_provider == "email"
                and not unverified.is_email_verified
                and unverified.check_password(password)
            ):
                _record_signin_failed(request, email, reason="email_not_verified")
                return JsonResponse(
                    {
                        "detail": "email_not_verified",
                        "email": unverified.email,
                    },
                    status=403,
                )

        # Two-factor (MIP-2239). A person who turned it on gets NO token here, only a pending
        # one that authenticates nothing; `POST /signin/mfa/` mints the session after the
        # code. The password is checked once, here, so a wrong one costs the same as for
        # an account without two-factor, and is answered exactly as simplejwt answers it.
        if isinstance(email, str) and isinstance(password, str) and email and password.strip():
            candidate = User.objects.with_email(email).first()
            if candidate is not None and candidate.is_active and mfa.is_enabled(candidate):
                # The serializer below strips the password (a DRF CharField does), and signup
                # and reset store it stripped, so this check has to read it the same way.
                if not candidate.check_password(password.strip()):
                    signin_backoff.note_failure(email, request)
                    _record_signin_failed(request, email, reason="bad_credentials")
                    raise AuthenticationFailed(
                        CustomTokenObtainPairSerializer.default_error_messages["no_active_account"],
                        "no_active_account",
                    )
                return JsonResponse(
                    {
                        "mfa_required": True,
                        "mfa_token": mfa.issue_pending_token(candidate),
                        "methods": mfa.second_step_methods(candidate),
                        "expires_in": mfa.PENDING_MAX_AGE_SECONDS,
                    }
                )

        try:
            response = super().post(request, *args, **kwargs)
        except AuthenticationFailed:
            signin_backoff.note_failure(email, request)
            _record_signin_failed(request, email, reason="bad_credentials")
            raise
        signin_backoff.clear(email)
        return self.signed_in(request, response.data)

    def signed_in(self, request, data) -> JsonResponse:
        """The answer once the password is right. The phone app has its own (`app_session_views`)."""
        user = User.objects.filter(pk=data["user"]["id"]).first()
        record_security_event(
            SecurityAction.SIGNIN_SUCCEEDED,
            request=request,
            actor=user,
            metadata={"method": "password"},
        )

        # Create JSON response (access token sent in response, refresh token in cookie)
        response = JsonResponse(_signed_in_response(data["user"], data["access"]))

        # Set the refresh token in a httpOnly cookie. SameSite/Secure
        # come from settings so the cookie is `SameSite=None; Secure`
        # in production (where the frontend host differs from the API
        # host) and `SameSite=Lax; Secure=False` in local dev (where
        # plain-HTTP localhost can't send Secure cookies).
        _set_refresh_cookie(response, data["refresh"])
        signin_notice.after_signin(request, response, user)

        return response


class DemoSignInThrottle(AuthThrottle):
    """Per-IP throttle for the unauthenticated demo signin endpoint.

    Each call seeds ~150 rows, so without a cap a botnet could exhaust
    the DB. 10/hour per IP is generous for legitimate evaluation while
    making volumetric abuse impractical.
    """

    rate = "10/hour"
    scope = "demo_signin"


def _demo_language(request: Request) -> str:
    """Which content table to seed for this demo visitor.

    Fallback chain, most to least explicit:
      1. an explicit `lang` in the request body (what the LP's 日本語/EN
         toggle will send once the frontend passes it through);
      2. the browser's `Accept-Language` — so a Japanese browser lands in
         a Japanese workspace even before the LP is wired up;
      3. English, which is also what anything unrecognised degrades to.

    Never raises and never 400s. The endpoint is unauthenticated and its
    whole job is a frictionless first impression, so a malformed locale
    has to cost the visitor the right language at worst — not the demo.
    `request.data` itself can throw on an unparseable body, hence the
    broad guard.
    """
    try:
        requested = request.data.get("lang") if hasattr(request.data, "get") else None
    except Exception:  # malformed / non-JSON body
        requested = None

    if isinstance(requested, str) and requested.strip().lower() in DEMO_LANGUAGES:
        return requested.strip().lower()

    # `Accept-Language: ja,en-US;q=0.9` → first tag whose primary subtag
    # we have a table for. Prefix-matched on purpose: `ja-JP` is Japanese.
    header = request.META.get("HTTP_ACCEPT_LANGUAGE") or ""
    for chunk in header.split(","):
        tag = chunk.split(";")[0].strip().lower()
        primary = tag.split("-")[0]
        if primary in DEMO_LANGUAGES:
            return primary

    return "en"


class DemoWorkspaceThrottle(WindowRateThrottle):
    """The app polls this about once a second while the sample workspace is built."""

    rate = "600/hour"
    scope = "demo_workspace"


def _demo_workspace_status(team_id) -> str:
    team = TeamMaster.objects.filter(team_id=team_id).first()
    return "ready" if team is not None and is_demo_workspace_provisioned(team) else "pending"


class DemoSignInView(APIView):
    """Provision a one-click demo user, team, and seeded sample data.

    Mirrors the response shape of `CustomTokenObtainPairView` so the
    frontend can re-use its existing post-signin handler, plus adds
    `team_id` / `team_name` / `is_demo` so the client can skip the
    team-picker (`/jointeam`) and land directly in `/workspace`.

    Accepts an optional `{"lang": "ja" | "en"}` choosing which content
    table seeds the workspace — the LP that links here ships a 日本語/EN
    toggle, so a visitor reading the Japanese LP should land in a
    Japanese workspace. See `_demo_language` for the fallback chain.
    """

    permission_classes = [permissions.AllowAny, SignInRequestAllowed]
    throttle_classes = [DemoSignInThrottle]

    def post(self, request: Request):
        daily_totals.spend("demo_signins", settings.DEMO_SIGNINS_PER_DAY, "Demo sign-ins")
        short = uuid.uuid4().hex[:8]
        email = f"demo+{short}@genos.app"
        lang = _demo_language(request)
        # The visitor is a person in a team, not "Demo User 1ce530b4": the
        # workspace is what the landing page's screenshots show (MIP-1237).
        username = demo_v2.VISITOR_NAMES.get(lang, demo_v2.VISITOR_NAMES["en"])

        try:
            with transaction.atomic():
                user = User.objects.create_user(
                    email=email,
                    username=username,
                    password=secrets.token_urlsafe(32),
                    is_demo=True,
                    is_email_verified=True,
                )
                # The team and its people only; the content is built in the background
                # (MIP-1879), the app shows a "setting up" state until it is there.
                team_info = create_demo_people(user, lang=lang, version=demo_v2.VISITOR_VERSION)
        except Exception as exc:
            logger.exception("Demo signin failed: %s", exc)
            return Response(
                {"error": "Failed to create demo environment. Please try again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Build the workspace content now (tests: inline) or on a daemon thread; the reindex that
        # makes it searchable runs right after it, inside `provision_demo_workspace`. A failure
        # is logged, never raised: the visitor is signed in and the status endpoint retries.
        try:
            mark_indexing(team_info["team_id"])
            start_demo_provisioning(team_info["team_id"])
        except Exception as exc:
            logger.exception("Demo workspace provisioning could not start: %s", exc)

        refresh = SessionRefreshToken.for_user(user)
        record_security_event(
            SecurityAction.SIGNIN_SUCCEEDED,
            request=request,
            actor=user,
            metadata={"method": "demo"},
        )
        response_data = {
            "access": str(refresh.access_token),
            "username": user.username,
            "user_id": str(user.id),
            "email": user.email,
            "profile_image_file_name": user.profile_image_file_name or "",
            "ts_joined_at": user.ts_created_at.isoformat() if user.ts_created_at else "",
            "is_offline_forced": user.is_offline_forced,
            "role": user.role or "",
            "current_location": user.current_location or "",
            "about_me": user.about_me or "",
            "custom_status": user.custom_status or "",
            "team_id": team_info["team_id"],
            "team_name": team_info["team_name"],
            "is_demo": True,
            # Lets a browser marked by an earlier internal sign-in measure the demo again.
            "is_internal": False,
            # Echoed so the client knows which language it actually got —
            # the request is a preference, not a guarantee (an unknown
            # code degrades to "en"), and the UI should follow the
            # workspace rather than its own toggle if they disagree.
            "lang": lang,
            # "ready" when the content is already built (inline mode), else "pending": the app
            # polls `POST /api/v2/user/demo/workspace/` until it reads "ready".
            "workspace_status": _demo_workspace_status(team_info["team_id"]),
        }
        response = JsonResponse(response_data, status=201)
        _set_refresh_cookie(response, str(refresh))
        return response


class DemoWorkspaceView(APIView):
    """Is the demo visitor's sample workspace built yet (MIP-1879)?

    `{"status": "ready" | "pending" | "failed"}`. A POST because a pending answer also (re)starts
    the build when no thread is running: a gunicorn worker recycle kills its daemon threads, and
    this is the self-heal. Only the caller's OWN demo team is ever looked at.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [DemoWorkspaceThrottle]

    def post(self, request: Request):
        user = request.user
        team = (
            TeamMaster.objects.filter(owner=user, is_demo=True, is_deleted=False).first()
            if getattr(user, "is_demo", False)
            else None
        )
        if team is None:
            return Response({"error": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if is_demo_workspace_provisioned(team):
            return Response({"status": "ready"})
        if demo_provision_failures(team.team_id) >= DEMO_PROVISION_MAX_FAILURES:
            return Response({"status": "failed"})
        start_demo_provisioning(team.team_id)
        # Inline mode (tests) has just built it.
        return Response({"status": "ready" if is_demo_workspace_provisioned(team) else "pending"})


def _refresh_token_is_current(refresh_value: str) -> bool:
    """Whether a refresh token is of an open session: minted under the user's CURRENT password,
    and not ended by a raised token version (`services/session_auth`, MIP-3093).

    `SIMPLE_JWT["CHECK_REVOKE_TOKEN"]` binds every token to the password
    it was issued under, so a password change invalidates every token
    that predates it. But that check lives in `JWTAuthentication.get_user`,
    which the refresh endpoint never reaches: `TokenRefreshSerializer`
    validates only the signature and expiry.

    Without this helper, a revoked session would get a cheerful **200 and
    a fresh access token** that then 401s on every real request. That's
    correct as security and terrible as behaviour, because nothing in the
    frontend recovers from it: `AuthContext.forceSignOut` fires only when
    THIS endpoint returns 401/403, and the axios interceptor deliberately
    skips 401 on the grounds that AuthContext owns that path. Neither
    triggers, so the user sits in a silently broken app — refresh keeps
    succeeding, everything else keeps failing — until they happen to
    reload.

    Returning 401 here instead keeps the existing frontend contract
    ("refresh 401 ⇒ sign out") intact, so a password change on one device
    cleanly signs the others out rather than zombifying them.
    """
    try:
        # Blacklisted tokens are decoded too: the grace path (MIP-1878) must not skip this check.
        token = _GraceRefreshToken(refresh_value)
    except (InvalidToken, TokenError):
        # Malformed or expired: not our call to make. Fall through and
        # let the serializer produce its own rejection.
        return True

    user = User.objects.filter(id=token.get(jwt_api_settings.USER_ID_CLAIM)).first()
    if user is None:
        # Deliberately False, not "fall through". `TokenRefreshSerializer`
        # resolves the user with a bare `.get()` and no `try`, so a token
        # for a hard-deleted user raises DoesNotExist and 500s the one
        # endpoint the frontend polls. A vanished user has no valid
        # session by definition, so 401 is both the honest answer and the
        # one the client already knows how to handle.
        return False

    # A token minted before this setting was switched on carries no claim
    # at all. `!=` treats that as a mismatch, which is what we want: those
    # tokens are already dead at `get_user`, so the refresh endpoint must
    # agree rather than handing back an access token that cannot work.
    if not session_is_current(user, token):
        return False
    if not jwt_api_settings.CHECK_REVOKE_TOKEN:
        return True
    return token.get(jwt_api_settings.REVOKE_TOKEN_CLAIM) == get_md5_hash_password(user.password)


# Claims that earlier releases put in the JWT and that must not outlive them.
# New tokens carry no `email` (MIP-619), but simplejwt's refresh ROTATION builds
# the next token out of the one it is given and copies every claim except
# `exp`, `jti` and the token type. So a session that began before MIP-619
# carried the address forward on every rotation, for as long as the user stayed
# active: in the cookie, in each access token, and in a plaintext
# `token_blacklist_outstandingtoken` row (MIP-766). `flushexpired` alone cannot
# clear that, because the live chain keeps minting new rows.
_LEGACY_PII_CLAIMS = ("email",)

# Family id of a login session (MIP-1907): set at login, copied by every rotation, so signout can
# revoke the token in the cookie AND the siblings a grace-window replay minted from it.
_FAMILY_CLAIM = "fam"


class _ScrubbedRefreshToken(RefreshToken):
    """A refresh token that drops legacy PII claims as soon as it is loaded.

    The signature is verified on the token as presented, then the claim is
    removed, so everything minted from it (the rotated refresh token and the
    access token) is clean. Nothing else is touched.
    """

    def __init__(self, token=None, verify=True):
        super().__init__(token, verify)
        for claim in _LEGACY_PII_CLAIMS:
            self.payload.pop(claim, None)
        # A session from before MIP-1907 has no family id: its own jti starts one, and the
        # rotation (which copies every custom claim) carries it to every successor.
        if token is not None and _FAMILY_CLAIM not in self.payload:
            self.payload[_FAMILY_CLAIM] = self.payload.get(jwt_api_settings.JTI_CLAIM)


class _ScrubbingTokenRefreshSerializer(TokenRefreshSerializer):
    token_class = _ScrubbedRefreshToken


# --- Grace window for the previous refresh token (MIP-1878) ----------------------------------
#
# Rotation blacklists the old refresh token. When the response carrying the new cookie is lost
# (client abort, navigation) or a second tab refreshes with the same cookie, the browser still holds
# the blacklisted token and the next refresh signed the person out. Ken decided (2026-11-21): the
# token that was just rotated is accepted again for this many seconds. The one tunable.
REFRESH_GRACE_SECONDS = 30
_GRACE_MAX_USES = 3


class _GraceRefreshToken(_ScrubbedRefreshToken):
    """Signature, expiry and type are still verified; only the blacklist lookup is skipped, so the
    view can tell "blacklisted" apart from "invalid" and decide on the grace window itself."""

    def check_blacklist(self):
        pass


class _GraceTokenRefreshSerializer(_ScrubbingTokenRefreshSerializer):
    token_class = _GraceRefreshToken


def _grace_key(jti: str) -> str:
    return f"refresh-grace:{jti}"


def _grace_uses_key(jti: str) -> str:
    return f"refresh-grace-uses:{jti}"


def _grace_pred_key(jti: str) -> str:
    return f"refresh-grace-pred:{jti}"


def _open_grace(jti: str, user_id) -> None:
    """Remember that this token is about to be rotated. Best effort: a cache that is down only
    means no grace (today's behaviour), never a failed refresh."""
    try:
        cache.set(_grace_key(jti), str(user_id), REFRESH_GRACE_SECONDS)
        cache.add(_grace_uses_key(jti), 0, REFRESH_GRACE_SECONDS)
    except Exception:
        logger.warning("refresh grace window not recorded (cache unavailable)")


def _close_grace(jti: str) -> None:
    try:
        pred = cache.get(_grace_pred_key(jti))
        keys = [_grace_key(jti), _grace_uses_key(jti), _grace_pred_key(jti)]
        if pred:
            keys += [_grace_key(pred), _grace_uses_key(pred)]
        cache.delete_many(keys)
    except Exception:
        logger.warning("refresh grace window not closed (cache unavailable)")


def _family_revoked_key(fam) -> str:
    return f"refresh-fam-revoked:{fam}"


def _revoke_family(fam) -> None:
    """Signout: no token of this family refreshes again. The default cache, like the grace window
    it limits: a flushed cache forgets the revocation, but the token in the cookie is blacklisted
    in the database either way, so only a sibling copied within 30 s of a rotation is affected."""
    if not fam:
        return
    try:
        cache.set(
            _family_revoked_key(fam),
            1,
            int(jwt_api_settings.REFRESH_TOKEN_LIFETIME.total_seconds()),
        )
    except Exception:
        logger.warning("refresh family revocation not recorded (cache unavailable)")


def _family_revoked(fam) -> bool:
    """Fails OPEN on a cache that is down: refusing every refresh would sign everyone out."""
    if not fam:
        return False
    try:
        return bool(cache.get(_family_revoked_key(fam)))
    except Exception:
        logger.warning("refresh family revocation not checked (cache unavailable)")
        return False


def _grace_window_gone(jti: str) -> bool:
    """True only when the cache answered and holds no window for this jti. A cache that is down
    says nothing, so it is NOT treated as an expired window (a revocation must never be a guess)."""
    try:
        return cache.get(_grace_key(jti)) is None
    except Exception:
        return False


def _revoke_family_tokens(user_id, fam) -> int:
    """Blacklist every still-valid refresh token of one login family in the database (MIP-2242).

    `_revoke_family` is cache-only; this one survives a cache flush. A family is the `fam` claim,
    so the user's outstanding tokens are decoded (unverified: they were issued by us) and matched.
    """
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

    count = 0
    try:
        outstanding = OutstandingToken.objects.filter(
            user_id=user_id, expires_at__gt=timezone.now()
        ).exclude(blacklistedtoken__isnull=False)
        for row in outstanding.iterator():
            try:
                payload = RefreshToken(row.token, verify=False).payload
            except Exception:
                continue
            token_fam = payload.get(_FAMILY_CLAIM) or payload.get(jwt_api_settings.JTI_CLAIM)
            if token_fam == fam:
                BlacklistedToken.objects.get_or_create(token=row)
                count += 1
    except Exception:
        logger.exception("refresh family tokens not blacklisted")
    return count


def _handle_refresh_reuse(request, old, jti, user_id) -> None:
    """A blacklisted refresh token came back outside the grace window: someone holds a copy.
    Whoever refreshed first keeps a chain, so the whole family goes, thief and owner both; the
    owner signs in again. Writes a security event (ids and counts only)."""
    fam = old.get(_FAMILY_CLAIM) or jti
    _revoke_family(fam)
    revoked = _revoke_family_tokens(user_id, fam)
    push_registrations.end_session(user_id, fam)
    user = User.objects.filter(id=user_id).first() if user_id else None
    record_security_event(
        SecurityAction.REFRESH_REUSED,
        request=request,
        actor=user,
        metadata={"tokens_revoked": revoked},
    )


def _consume_grace(jti: str, user_id) -> bool:
    """One use of the window. Fails closed on anything unexpected, including a cache that is down."""
    try:
        if cache.get(_grace_key(jti)) != str(user_id):
            return False
        used = cache.incr(_grace_uses_key(jti))
    except Exception:
        return False
    return used is not None and used <= _GRACE_MAX_USES


class CookieTokenRefreshView(TokenRefreshView):
    # The inherited `post` uses this too, so both ways in scrub the claim.
    serializer_class = _ScrubbingTokenRefreshSerializer
    throttle_classes = [TokenRefreshThrottle]

    # Refresh reads the httpOnly cookie, never the body (MIP-1882). POST only: a state-changing
    # GET could be set off by a plain navigation (MIP-1908).
    def post(self, request: Request, *args, **kwargs):
        return self._refresh_from_cookie(request)

    def _refresh_from_cookie(self, request: Request):
        if not _origin_allowed(request):
            return Response(_FOREIGN_ORIGIN, status=403)

        refresh = request.COOKIES.get("refresh")  # Get refresh token from cookies

        if not refresh or refresh == "":
            return Response({"error": "No refresh token provided"}, status=403)

        if not _refresh_token_is_current(refresh):
            return Response({"error": "Invalid or expired refresh token"}, status=401)

        try:
            old = _GraceRefreshToken(refresh)
        except (InvalidToken, TokenError):
            return Response({"error": "Invalid or expired refresh token"}, status=403)
        jti = old[jwt_api_settings.JTI_CLAIM]
        user_id = old.get(jwt_api_settings.USER_ID_CLAIM)

        # Signed out (MIP-1907): refused before anything is rotated, graced or not.
        if _family_revoked(old.get(_FAMILY_CLAIM)):
            return Response({"error": "Invalid or expired refresh token"}, status=403)

        graced = BlacklistedToken.objects.filter(token__jti=jti).exists()
        if graced:
            # Rotated before: only the grace window lets it through.
            if not _consume_grace(jti, user_id):
                if _grace_window_gone(jti):
                    _handle_refresh_reuse(request, old, jti, user_id)
                return Response({"error": "Invalid or expired refresh token"}, status=403)
        else:
            # Opened BEFORE the rotation commits, so another tab that arrives between the
            # blacklist row and this write still finds it.
            _open_grace(jti, user_id)

        serializer_class = (
            _GraceTokenRefreshSerializer if graced else _ScrubbingTokenRefreshSerializer
        )
        try:
            validated = self._rotate(serializer_class, refresh)
        except (InvalidToken, TokenError):
            if not graced and BlacklistedToken.objects.filter(token__jti=jti).exists():
                # A parallel request blacklisted it between the check above and the serializer.
                if _consume_grace(jti, user_id):
                    try:
                        validated = self._rotate(_GraceTokenRefreshSerializer, refresh)
                    except (InvalidToken, TokenError):
                        return Response({"error": "Invalid or expired refresh token"}, status=403)
                    self._link_successor(validated, jti)
                    return self._respond(validated)
            if not graced:
                _close_grace(jti)
            return Response({"error": "Invalid or expired refresh token"}, status=403)

        # Also for a graced use, so signing out with the token it minted closes the old window.
        self._link_successor(validated, jti)
        return self._respond(validated)

    @staticmethod
    def _rotate(serializer_class, refresh):
        serializer = serializer_class(data={"refresh": refresh})
        serializer.is_valid(raise_exception=True)
        return dict(serializer.validated_data)

    @staticmethod
    def _link_successor(validated, old_jti):
        """So a signout with the NEW token also closes the old one's window."""
        try:
            new = validated.get("refresh")
            if new:
                new_jti = RefreshToken(new, verify=False)[jwt_api_settings.JTI_CLAIM]
                cache.set(_grace_pred_key(new_jti), old_jti, REFRESH_GRACE_SECONDS)
        except Exception:
            logger.warning("refresh grace successor link not recorded")

    @staticmethod
    def _respond(validated):
        # Drop the (now-rotated) refresh value out of the JSON body: the client relies on the
        # httpOnly cookie for refresh and does not see the value in JS land.
        new_refresh = validated.pop("refresh", None)
        response = Response(validated)
        # `ROTATE_REFRESH_TOKENS=True` issues a fresh refresh token on every successful refresh.
        # Persist it back into the cookie so the next refresh uses the new token.
        if new_refresh:
            _set_refresh_cookie(response, new_refresh)
        return response


class LogoutView(APIView):
    """Sign-out endpoint.

    `permission_classes = [AllowAny]` because the client may be
    calling this with an already-expired access token (or no Bearer
    header at all in the cross-tab case); the cookie is what
    identifies the session being ended.

    On success we both blacklist the refresh token server-side (so it
    cannot be replayed even if it leaks) AND clear the cookie on the
    browser using the same SameSite/Secure attrs it was set with —
    otherwise some browsers won't actually evict it.
    """

    permission_classes = [permissions.AllowAny]

    def post(self, request: Request):
        # A foreign Origin must not be able to end someone's session (MIP-1882).
        if not _origin_allowed(request):
            return JsonResponse(_FOREIGN_ORIGIN, status=403)

        refresh = request.COOKIES.get("refresh")

        # Identify the user *before* blacklisting so we can clean up
        # demo accounts. LogoutView is AllowAny and the frontend
        # logout fetch does not currently attach a Bearer header, so
        # we look at the JWT first (in case it's there) and fall back
        # to decoding the refresh cookie's claims.
        user = None
        try:
            auth_result = SessionJWTAuthentication().authenticate(request)
            if auth_result:
                user = auth_result[0]
        except Exception:
            pass
        if user is None and refresh:
            try:
                user_id = _GraceRefreshToken(refresh).get("user_id")
                user = User.objects.filter(id=user_id).first()
            except (InvalidToken, TokenError, KeyError, AttributeError):
                pass

        if refresh:
            try:
                # Signing out ends the grace window of a rotated token too (MIP-1878), and the
                # whole family: a token a graced replay minted is no longer worth a session.
                signing_out = _GraceRefreshToken(refresh)
                _close_grace(signing_out[jwt_api_settings.JTI_CLAIM])
                _revoke_family(signing_out.get(_FAMILY_CLAIM))
                push_registrations.end_session(
                    signing_out.get(jwt_api_settings.USER_ID_CLAIM),
                    signing_out.get(_FAMILY_CLAIM),
                )
            except (InvalidToken, TokenError, KeyError):
                pass
            try:
                # `.blacklist()` requires the `token_blacklist` app
                # to be in INSTALLED_APPS and its migrations to have
                # been run. Wrap in try/except so a malformed /
                # already-expired token doesn't 500 the logout.
                RefreshToken(refresh).blacklist()
            except (InvalidToken, TokenError, AttributeError):
                # Fall through: even if we can't blacklist, we still
                # want to clear the cookie below so the browser stops
                # sending it.
                pass

        if user is not None:
            record_security_event(SecurityAction.SIGNOUT, request=request, actor=user)

        # Demo users are deleted on signout so each demo session is
        # isolated and the DB doesn't accumulate abandoned demos. The
        # daily cron sweeps anything that slipped through. Cleanup is
        # best-effort — never 500 the logout if it fails.
        if user is not None and getattr(user, "is_demo", False):
            try:
                delete_demo_environment(user)
            except Exception as exc:
                logger.exception("Demo cleanup on signout failed: %s", exc)

        response = JsonResponse({"message": "Signed out"})
        response.delete_cookie(
            "refresh",
            samesite=settings.AUTH_COOKIE_SAMESITE,
        )
        return response


class UserInfoView(AuthenticatedAPIView):
    def get(self, request):
        user = request.user  # Get the currently authenticated user
        serializer = UserSerializer(user)  # Serialize user data
        return Response(serializer.data)


def _password_reset_is_allowed(user) -> bool:
    """Whether this account is allowed to have a usable password at all.

    Only accounts that signed up with email/password are. An account
    created through Google or GitHub has `set_unusable_password()` on it
    and authenticates solely through the provider.

    The password-reset flow used to ignore this, which meant a reset
    could set a REAL password on an OAuth-only account and quietly create
    a second way in — one that bypasses everything the provider was doing
    for us (Google's own MFA, its anomaly detection, an org's ability to
    disable the account centrally). `is_email_verified` is already True
    on OAuth signups, so nothing downstream would have blocked that
    login.

    Anyone can trigger a reset for a known address, and the mail lands in
    the owner's inbox rather than the attacker's, so this isn't a
    takeover on its own — it's an attack-surface expansion that turns
    "read the victim's email once" into "permanent password login that
    Google can't see or revoke".

    Same principle as `_can_sign_in_with` in the OAuth views: the fact
    that an identity EXISTS never implies it may be used to sign in.

    A system user is refused too. It has an email-provider row but is
    not a person and never signs in, and a reset is the one way to give
    it a usable password again. Its address is made up by the client, so
    nobody can say whose inbox the link would reach.
    """
    return user.primary_auth_provider == "email" and not user.is_system_user


class PasswordResetRequestView(APIView):
    """Accept an email, mint a one-time reset token, and email a link.

    Always returns 200 — even if the email isn't registered — to
    prevent user-enumeration via response or timing differences. The
    token is stored as a SHA-256 hash so a DB read can't recover the
    live URL.

    Only email-signup accounts get a token. See
    `_password_reset_is_allowed` for why an OAuth account must not.
    """

    permission_classes = [permissions.AllowAny]
    throttle_classes = [PasswordResetRequestThrottle]

    def post(self, request: Request):
        # Before the address is looked up (MIP-2294): the same answer for every address.
        if (refused := turnstile.refusal(request)) is not None:
            return refused
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]

        user = User.objects.with_email(email).filter(is_deleted=False).first()
        if user is not None and not _password_reset_is_allowed(user):
            # Silently skip: still a 200, still no email, so this stays
            # enumeration-safe. The cost is that a Google user who clicks
            # "forgot password" receives nothing at all — worth a
            # follow-up that emails them "you signed up with Google, sign
            # in with Google" instead, which is safe because that mail
            # only ever reaches the real owner.
            logger.info(
                "Password reset requested for a %s account; refused.",
                user.primary_auth_provider,
            )
            user = None
        # Recorded whether or not a token went out: an attacker asking
        # for resets is worth seeing too. Only the response has to be
        # the same for both.
        record_security_event(
            SecurityAction.PASSWORD_RESET_REQUESTED,
            request=request,
            actor_label=typed_address_label(email),
            target_type="user" if user is not None else "",
            target_id=user.pk if user is not None else "",
            metadata={"issued": user is not None},
        )
        if user is not None:
            token = secrets.token_urlsafe(32)
            user.password_reset_token_hash = hashlib.sha256(token.encode()).hexdigest()
            user.password_reset_token_expires_at = timezone.now() + timedelta(
                minutes=settings.PASSWORD_RESET_TOKEN_EXPIRY_MINUTES
            )
            user.save(
                update_fields=[
                    "password_reset_token_hash",
                    "password_reset_token_expires_at",
                ]
            )
            reset_url = f"{settings.FRONTEND_BASE_URL}/reset-password?token={token}"
            # After the response (MIP-2232): sent inside the request, a slow answer meant the
            # account exists. A failure is logged for ops and never reaches the client (it would
            # also leak that the email exists). Everything the thread needs is read here.
            pk, to, name = user.pk, user.email, user.username
            expiry = settings.PASSWORD_RESET_TOKEN_EXPIRY_MINUTES
            # A reset keeps passkeys, so the mail says how many there are to check.
            passkey_count = (
                UserPasskey.objects.filter(user=user).count() if passkeys.enabled() else 0
            )
            review_url = f"{settings.FRONTEND_BASE_URL}/workspace?settings=security"
            run_after_response(
                lambda: send_templated_email(
                    to=to,
                    subject="Reset your Genos password",
                    template_base="password_reset",
                    context={
                        "reset_url": reset_url,
                        "expiry_minutes": expiry,
                        "user_name": name,
                        "passkey_count": passkey_count,
                        "passkey_review_url": review_url,
                    },
                ),
                # The type only: a mail error's text quotes the address (MIP-622).
                on_error=lambda exc: logger.error(
                    "Password reset email send failed user=%s: %s", pk, describe_exception(exc)
                ),
            )

        return Response(status=status.HTTP_200_OK)


class PasswordResetConfirmView(APIView):
    """Consume a reset token + set the new password.

    Looks the token up by its SHA-256 hash (so DB reads can't recover
    live tokens), checks expiry, runs Django's full password validator
    chain, then clears the token so it can't be reused. The token went to the address and
    nowhere else, so an address that was not verified yet is verified by it.
    """

    permission_classes = [permissions.AllowAny]
    throttle_classes = [PasswordResetConfirmThrottle]

    def post(self, request: Request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data["token"]
        new_password = serializer.validated_data["new_password"]

        token_hash = hashlib.sha256(token.encode()).hexdigest()
        user = User.objects.filter(
            password_reset_token_hash=token_hash,
            password_reset_token_expires_at__gt=timezone.now(),
            is_deleted=False,
        ).first()
        if user is None:
            return Response(
                {"detail": "Invalid or expired token."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Defence in depth. The request view no longer mints tokens for
        # OAuth accounts, but tokens minted BEFORE that gate existed are
        # still live and valid for their TTL, and a provider could in
        # principle change on an account. Same 400 as an unknown token so
        # this adds no signal.
        if not _password_reset_is_allowed(user):
            logger.info(
                "Password reset confirm refused for a %s account.",
                user.primary_auth_provider,
            )
            return Response(
                {"detail": "Invalid or expired token."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        refusals = password_policy.check_password_policy(new_password, user=user)
        if refusals:
            return Response(
                {
                    "detail": " ".join(text for _, text in refusals),
                    **password_policy.rejection_payload(
                        [SimpleNamespace(code=code) for code, _ in refusals]
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # One transaction: a reset that changed the password but failed to end the
        # connected apps and API keys would leave the member believing they were safe.
        # Everything here is after the checks above, so a refused reset ends nothing.
        with transaction.atomic():
            user.set_password(new_password)
            user.password_reset_token_hash = None
            user.password_reset_token_expires_at = None
            newly_verified = not user.is_email_verified
            user.is_email_verified = True
            user.email_verification_token_hash = None
            user.email_verification_token_expires_at = None
            user.save(
                update_fields=[
                    "password",
                    "password_reset_token_hash",
                    "password_reset_token_expires_at",
                    "is_email_verified",
                    "email_verification_token_hash",
                    "email_verification_token_expires_at",
                ]
            )
            # Browser sessions end by themselves (the JWT is bound to the old password
            # hash). A connected AI app's token and an API key are not, so they end here
            # (owner decision 2026-11-14), each leaving the row an explicit disconnect or
            # revoke leaves.
            ended = end_all_credentials(user, by="password_reset", request=request)
            # Passkeys stay, but a recently added one waits for its owner (MIP-3018).
            passkeys.pause_for_reset_review(user, request=request)
            signin_backoff.clear(user.email)
            record_security_event(
                SecurityAction.PASSWORD_RESET,
                request=request,
                actor=user,
                target_type="user",
                target_id=user.pk,
                target_label=user.email,
                metadata={
                    "connections_ended": ended.connections,
                    "api_keys_revoked": ended.api_keys,
                },
            )
        if newly_verified:
            # As after the verification link (`VerifyEmailView`).
            first_month_trial.start_for_new_account(user)
        # Counts only. The frontend words the notice ("connected apps and API keys were
        # ended; reconnect them"); nothing in here names an app, a key or a token.
        return Response(
            {
                "connections_ended": ended.connections,
                "api_keys_revoked": ended.api_keys,
                # Webhooks are not ended by a reset: list the last 7 days' so the owner can
                # remove any they did not make (host and id only; MIP-2290).
                "recent_webhooks": recent_webhooks(user),
            },
            status=status.HTTP_200_OK,
        )


def _issue_verification_token(user) -> str:
    """Mint a fresh verification token, hash it onto the user row, and
    return the raw token for the URL. Overwrites any existing token so
    the most recent link in the user's inbox is the only one that works.
    """
    raw = secrets.token_urlsafe(32)
    user.email_verification_token_hash = hashlib.sha256(raw.encode()).hexdigest()
    user.email_verification_token_expires_at = timezone.now() + timedelta(
        minutes=settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_MINUTES
    )
    user.save(
        update_fields=[
            "email_verification_token_hash",
            "email_verification_token_expires_at",
        ]
    )
    return raw


def _awaits_verification(user) -> bool:
    return (
        user.primary_auth_provider == "email" and not user.is_email_verified and not user.is_deleted
    )


def _may_mail_verification(user) -> bool:
    """Five verification mails an hour to one account, whoever asks for them. A caller over it is
    told nothing: the answer stays the same, and the last mail's link stays good."""
    return count_use("verification_mail", str(user.pk), "5/hour") <= 0


def _sign_up_again(user, username: str) -> str | None:
    """A sign-up for an account whose address nobody has verified yet. Its name and accepted terms
    replace the earlier ones. No password of either counts any more: the two sign-ups need not be
    the same person, and only the owner of the mailbox may choose it. Returns the token of the link
    that asks for one, or None (nothing written) when this is not such an account.

    Nobody can be signed in to an unverified account, so there is no session to end. The row is
    locked and read again: the link of the earlier sign-up may be opened at this moment.
    """
    with transaction.atomic():
        fresh = User.objects.select_for_update().get(pk=user.pk)
        if not _awaits_verification(fresh):
            return None
        fresh.username = username
        fresh.set_unusable_password()
        # The link of the earlier sign-up would verify the address without asking for a password.
        fresh.email_verification_token_hash = None
        fresh.email_verification_token_expires_at = None
        accepted = signup_consent.acceptance_fields()
        for name, value in accepted.items():
            setattr(fresh, name, value)
        fresh.save(
            update_fields=[
                "username",
                "password",
                "email_verification_token_hash",
                "email_verification_token_expires_at",
                *accepted,
            ]
        )
        raw = _issue_choose_password_token(fresh)
    user.username = username  # the mail greets by it
    return raw


def _issue_choose_password_token(user) -> str:
    """A token for the page that sets a password (`PasswordResetConfirmView`, which also verifies
    the address), valid as long as a verification link."""
    raw = secrets.token_urlsafe(32)
    user.password_reset_token_hash = hashlib.sha256(raw.encode()).hexdigest()
    user.password_reset_token_expires_at = timezone.now() + timedelta(
        minutes=settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_MINUTES
    )
    user.save(update_fields=["password_reset_token_hash", "password_reset_token_expires_at"])
    return raw


def _send_choose_password_email_after_response(user, raw_token: str) -> None:
    pk, to = user.pk, user.email
    context = {
        "choose_url": f"{settings.FRONTEND_BASE_URL}/reset-password?token={raw_token}",
        "expiry_hours": settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_MINUTES // 60,
        "user_name": user.username,
    }
    run_after_response(
        lambda: send_templated_email(
            to=to,
            subject="Choose a password for your Genos account",
            template_base="signup_choose_password",
            context=context,
        ),
        # The type only: a mail error's text quotes the address (MIP-622).
        on_error=lambda exc: logger.error(
            "Choose-password email send failed user=%s: %s", pk, describe_exception(exc)
        ),
    )


def _send_verification_email(user, raw_token: str) -> None:
    verify_url = f"{settings.FRONTEND_BASE_URL}/verify-email?token={raw_token}"
    send_templated_email(
        to=user.email,
        subject="Verify your Genos email",
        template_base="email_verification",
        context={
            "verify_url": verify_url,
            "expiry_hours": settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_MINUTES // 60,
            "user_name": user.username,
        },
    )


def _send_verification_email_after_response(user, raw_token: str) -> None:
    pk = user.pk
    run_after_response(
        lambda: _send_verification_email(user, raw_token),
        # The type only: a mail error's text quotes the address (MIP-622).
        on_error=lambda exc: logger.error(
            "Verification email send failed user=%s: %s", pk, describe_exception(exc)
        ),
    )


def _send_existing_account_notice(user) -> None:
    """Tell the owner that someone tried to sign up with their address (MIP-2232). After the
    response; the body names no one but the owner's own username."""
    pk = user.pk
    context = {
        "user_name": user.username,
        "signin_url": f"{settings.FRONTEND_BASE_URL}/signin",
    }
    to = user.email
    run_after_response(
        lambda: send_templated_email(
            to=to,
            subject="You already have a Genos account",
            template_base="signup_existing_account",
            context=context,
        ),
        on_error=lambda exc: logger.error(
            "Existing-account notice failed user=%s: %s", pk, describe_exception(exc)
        ),
    )


def _verify_address(token: str):
    """Use up a verification link: mark the address verified and start what follows from that.
    The account, or None when the link is not (or no longer) good."""
    if not token:
        return None
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    user = User.objects.filter(
        email_verification_token_hash=token_hash,
        email_verification_token_expires_at__gt=timezone.now(),
        is_email_verified=False,
        is_deleted=False,
    ).first()
    if user is None:
        return None
    # Only while this is still the account's link: another sign-up for the address may have
    # replaced it since the row was read.
    verified = User.objects.filter(
        pk=user.pk, email_verification_token_hash=token_hash, is_email_verified=False
    ).update(
        is_email_verified=True,
        email_verification_token_hash=None,
        email_verification_token_expires_at=None,
    )
    if not verified:
        return None
    user.refresh_from_db()
    # The address is proven: the first month of Core starts here for an email signup
    # (MIP-1737). A no-op while the offer is off; never raises.
    first_month_trial.start_for_new_account(user)
    return user


class VerifyEmailView(APIView):
    """Consume a one-time verification token from the email link.

    GET /api/v2/user/verify-email/?token=<token>

    The token is looked up by its SHA-256 hash and checked against the
    expiry timestamp. On success we flip `is_email_verified=True` and
    clear the token columns so the link can't be reused. The user is
    NOT signed in by this endpoint — they still need to authenticate
    via `/signin/` afterwards. The web app asks `VerifyEmailSignInView`.
    """

    permission_classes = [permissions.AllowAny]
    throttle_classes = [VerifyEmailThrottle]

    def get(self, request: Request):
        if _verify_address(request.query_params.get("token", "")) is None:
            return Response(
                {"detail": "invalid_or_expired"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({"message": "verified"}, status=status.HTTP_200_OK)


def _has_open_session(request) -> bool:
    """Whether the browser is signed in already, as anyone: a link does not change who.
    A demo visit is nobody's account, and does not count."""
    value = request.COOKIES.get("refresh")
    if not value:
        return False
    try:
        token = _GraceRefreshToken(value)
    except (InvalidToken, TokenError):
        return False
    if not _refresh_token_is_current(value) or _family_revoked(token.get(_FAMILY_CLAIM)):
        return False
    holder = token.get(jwt_api_settings.USER_ID_CLAIM)
    return not User.objects.filter(id=holder, is_demo=True).exists()


def _may_sign_in_by_link(user) -> bool:
    """A person who signed up with email and a password, and has nothing else to show at sign-in."""
    return (
        user.primary_auth_provider == "email"
        and user.is_active
        and not user.is_demo
        and not user.is_system_user
        and user.has_usable_password()
        and not mfa.is_enabled(user)
    )


class VerifyEmailSignInView(ObjectBodyMixin, APIView):
    """`POST /api/v2/user/verify-email/signin/` `{token}`: the email link, opened in the app.

    Verifies the address as `VerifyEmailView` does. In the browser that made the sign-up it also
    signs the person in (MIP-4355): an ordinary session, answered as `/signin/` answers. That
    takes the secret the sign-up gave that browser (`services/signup_browser`) together with the
    link; in any other browser the answer is `{"message": "verified"}` and no session.
    """

    # From our own pages only, as every route that signs a person in (MIP-3508).
    permission_classes = [permissions.AllowAny, SignInRequestAllowed]
    parser_classes = TEXT_PARSERS
    throttle_classes = [VerifyEmailThrottle]

    def post(self, request: Request):
        token = body_object(request).get("token")
        user = _verify_address(token) if isinstance(token, str) else None
        if user is None:
            return Response(
                {"detail": "invalid_or_expired"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        this_browser = signup_browser.take(request, user)
        if not (this_browser and _may_sign_in_by_link(user) and not _has_open_session(request)):
            response = Response({"message": "verified"}, status=status.HTTP_200_OK)
        else:
            refresh = CustomTokenObtainPairSerializer.get_token(user)
            record_security_event(
                SecurityAction.SIGNIN_SUCCEEDED,
                request=request,
                actor=user,
                metadata={"method": "email_link"},
            )
            signed_in = _signed_in_response(UserSerializer(user).data, str(refresh.access_token))
            response = JsonResponse({"message": "verified", **signed_in})
            _set_refresh_cookie(response, str(refresh))
            signin_notice.after_signin(request, response, user)
        if this_browser:
            signup_browser.drop(response)
        return response


class ResendVerificationView(APIView):
    """Re-send the verification email for an unverified email-password user.

    POST /api/v2/user/verify-email/resend/  body: {"email": "..."}

    Always returns 200 — mirrors PasswordResetRequestView to avoid
    leaking which addresses are registered or already verified. A fresh
    token is minted (invalidating any prior link), so the most recent
    email in the user's inbox is always the working one.
    """

    permission_classes = [permissions.AllowAny]
    throttle_classes = [ResendVerificationThrottle]

    def post(self, request: Request):
        serializer = ResendVerificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]

        user = User.objects.with_email(email).filter(is_deleted=False).first()
        if user is not None and _awaits_verification(user) and _may_mail_verification(user):
            if user.has_usable_password():
                raw = _issue_verification_token(user)
                _send_verification_email_after_response(user, raw)
            else:
                # Signed up for more than once (`_sign_up_again`): it still needs a password.
                raw = _issue_choose_password_token(user)
                _send_choose_password_email_after_response(user, raw)
        return Response(status=status.HTTP_200_OK)
