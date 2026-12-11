"""The consent step of connecting an AI app to Genos over MCP (MIP-1077).

`GET /oauth/authorize/` (a client's browser) ends at the consent page of the Genos app. The page
is the member's, so it talks to the API as them, with their JWT, through these two endpoints:

    POST /api/v2/mcp/oauth/consent/context/   what is being asked, to show the member
    POST /api/v2/mcp/oauth/consent/decision/  what they decided; answers where to send the browser

Both take the authorization parameters the page was given and **validate them again from
scratch** with the same library and the same checks as `/oauth/authorize/`: the page is not
trusted, a forged request gets the same refusal. JWT only, never an API key: a key that could
grant an AI app access would let one app mint another.

An approval creates or updates the member's `McpConnection` for that app (scope, destructive
opt-in, the teams chosen, a default team) and issues the authorization code, bound to the MCP
resource, in one transaction. A denial changes nothing and answers with `access_denied`.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.db import transaction
from django.http import Http404
from django.test import RequestFactory
from oauth2_provider.exceptions import OAuthToolkitError
from oauth2_provider.models import get_application_model
from rest_framework import status
from rest_framework.response import Response

from apis.mcp_oauth_settings import SCOPES
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMaster
from origin.search_engine.quota import get_mcp_enabled
from origin.services import (
    credential_alert,
    mcp_connections,
    mcp_notice,
    mcp_oauth,
    mcp_tier_limits,
    recent_auth,
)
from origin.services.mcp_credential import McpOAuthCredential
from origin.services.security_events import record_security_event
from origin.services.session_auth import SessionJWTAuthentication
from origin.services.throttles import WindowRateThrottle
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.public.oauth_views import Library, describe_error, refusal


class McpConsentThrottle(WindowRateThrottle):
    scope = "mcp_oauth_consent"
    fail_closed = True


def _problem(error: str, description: str, http: int = 400, **extra) -> Response:
    return Response({"error": error, "error_description": description, **extra}, status=http)


def _teams_of(user) -> list[TeamMaster]:
    return mcp_connections.member_teams(user)


class _ConsentBase(AuthenticatedAPIView):
    authentication_classes = [SessionJWTAuthentication]
    throttle_classes = [McpConsentThrottle]

    def initial(self, request, *args, **kwargs):
        # Sign-in and the body guard first, as every view here does; then dark with the rest
        # of the server: a 404 until it is switched on.
        super().initial(request, *args, **kwargs)
        if not mcp_oauth.enabled():
            raise Http404

    def _validated(self, request):
        """Run the authorization request through the library as the member, or answer why not.

        Returns `(error_response, None)` or `(None, (django_request, scopes, credentials))`."""
        query, why = mcp_oauth.authorize_query(request.data.get("params"))
        if why:
            return _problem("invalid_request", why), None
        fake = RequestFactory().get("/oauth/authorize/?" + query)
        fake.user = request.user
        try:
            scopes, credentials = Library().validate_authorization_request(fake)
        except OAuthToolkitError as error:
            return self._library_error(error), None
        application = get_application_model().objects.get(client_id=credentials["client_id"])
        why = mcp_oauth.client_problem(application)
        if why:
            return _problem("invalid_client", why, redirect_to=None), None
        problem = mcp_oauth.authorize_problem(
            fake.GET.get("code_challenge_method"),
            fake.GET.get("code_challenge", ""),
            fake.GET.getlist("resource"),
        )
        if problem:
            return self._library_error(refusal(credentials, *problem)), None
        return None, (fake, scopes, credentials)

    @staticmethod
    def _library_error(error: OAuthToolkitError) -> Response:
        url, code, description, _status = describe_error(error)
        # `redirect_to` only when the client's own address is trustworthy: the page sends the
        # browser there so the client learns the outcome; otherwise the page shows the error.
        return _problem(code, description, redirect_to=url)


class McpConsentContextView(_ConsentBase):
    """What the consent page shows: who is asking, for what, and which teams to offer."""

    def post(self, request):
        failure, ok = self._validated(request)
        if failure:
            return failure
        _fake, scopes, credentials = ok
        application = get_application_model().objects.get(client_id=credentials["client_id"])
        teams = _teams_of(request.user)
        existing = McpConnection.objects.filter(user=request.user, application=application).first()
        redirect_host = urlsplit(credentials["redirect_uri"]).hostname or ""
        return Response(
            {
                "client": {**mcp_oauth.client_summary(application), "redirectHost": redirect_host},
                "scopes": [{"name": s, "description": SCOPES[s]} for s in SCOPES if s in scopes],
                "teams": [{"id": str(t.team_id), "name": t.team_name} for t in teams],
                "planAllowed": get_mcp_enabled(str(request.user.id)),
                "existing": (
                    {
                        "active": existing.is_active,
                        "scope": existing.scope,
                        "allowDestructive": existing.allow_destructive,
                        "defaultTeamId": str(existing.default_team_id),
                        "teamIds": list(existing.team_ids),
                    }
                    if existing
                    else None
                ),
            },
            status=status.HTTP_200_OK,
        )


class McpConsentDecisionView(_ConsentBase):
    """The member's decision. Answers `{redirect_to}`: where to send the browser."""

    def post(self, request):
        failure, ok = self._validated(request)
        if failure:
            return failure
        fake, requested, credentials = ok
        allow = request.data.get("allow")
        if not isinstance(allow, bool):
            return _problem("invalid_request", "`allow` must be true or false.")

        library = Library()
        if not allow:
            return self._outcome(library, fake, credentials, [], allow=False)

        # Allowing an app (new, brought back, or consenting again with wider scopes) is a lasting
        # foothold: a stolen session must not be enough, so the password is asked for again
        # (MIP-2240). Declining needs nothing. The page reads `recent_auth_required` and prompts.
        if refused := recent_auth.sensitive_refusal(request):
            return refused
        if not get_mcp_enabled(str(request.user.id)):
            return _problem(
                "plan_required",
                "Connecting an AI app is available on the Core plan and above.",
                http=status.HTTP_403_FORBIDDEN,
            )
        decision, why = mcp_oauth.check_decision(request.data, requested)
        if why:
            return _problem("invalid_request", why)
        # Membership (owner or active member, team not deleted) is read from the database here,
        # and again on every call.
        team_ids = decision["team_ids"]
        live = {str(t.team_id) for t in _teams_of(request.user)}
        if not all(t in live for t in team_ids):
            return _problem("invalid_teams", "You can only choose teams you belong to.")

        application = get_application_model().objects.get(client_id=credentials["client_id"])
        scopes = decision["scopes"]
        # The plan's limit on connected apps (MIP-1367 phase 3): dark. A NEW connection, or one
        # brought back after a disconnect, is refused over the limit; consenting again to one that
        # is active is not a new connection. Checked before anything is written.
        if limited := self._over_the_plans_connections(request.user, application):
            return limited
        with transaction.atomic():
            # Consenting again after a disconnect starts clean: whatever tokens the old
            # connection left are not woken up by the new one.
            was_revoked = McpConnection.objects.filter(
                user=request.user, application=application, revoked_at__isnull=False
            ).exists()
            if was_revoked:
                mcp_connections.end_tokens(request.user, application)
            connection, created = McpConnection.objects.update_or_create(
                user=request.user,
                application=application,
                defaults={
                    "scope": "write" if "mcp:write" in scopes else "read",
                    "allow_destructive": "mcp:destructive" in scopes,
                    "default_team_id": decision["default_team_id"],
                    "team_ids": team_ids,
                    "revoked_at": None,
                },
            )
            response = self._outcome(
                library,
                fake,
                credentials,
                scopes,
                allow=True,
                record=(connection, created, created or was_revoked),
            )
            if response.status_code != 200:
                transaction.set_rollback(True)
        return response

    @staticmethod
    def _over_the_plans_connections(user, application) -> Response | None:
        active = McpConnection.objects.filter(user=user, revoked_at__isnull=True)
        hit = mcp_tier_limits.check_new_credential(
            user.id,
            mcp_tier_limits.MAX_CONNECTIONS,
            active.count,
            exempt=lambda: active.filter(application=application).exists(),
        )
        if hit is None:
            return None
        # The consent page shows `error_description` (as it does for `plan_required`), and the
        # plan-limit names the web app already reads sit beside it.
        return _problem(
            "plan_limit",
            f"Your plan allows {hit.limit} connected AI apps, and you have {hit.used}. "
            "Disconnect one you no longer use in Settings → Connected apps, or upgrade your "
            "plan. Your existing connections keep working.",
            http=status.HTTP_429_TOO_MANY_REQUESTS,
            limit_reached=True,
            used=hit.used,
            limit=hit.limit,
            category=hit.category,
        )

    @staticmethod
    def _outcome(library, fake, credentials, scopes, *, allow, record=None) -> Response:
        # Always bound to ONE of our resources: the one the client named at authorize (the URL it
        # connects to, RFC 8707), or the full endpoint when it named none. A token with no resource
        # is unrestricted, and the MCP endpoint refuses those. Read from the request the library
        # just validated, never from the decision step's own fields.
        credentials = {
            **credentials,
            "resource": [mcp_oauth.granted_resource(fake.GET.getlist("resource"))],
        }
        try:
            uri, _headers, _body, _status = library.create_authorization_response(
                request=fake, scopes=" ".join(scopes), credentials=credentials, allow=allow
            )
        except OAuthToolkitError as error:
            url, code, description, _s = describe_error(error)
            if not allow and code == "access_denied":
                return Response({"redirect_to": url}, status=status.HTTP_200_OK)
            return _problem(code, description, redirect_to=url)
        if record:
            connection, created, is_new_app = record
            record_security_event(
                SecurityAction.MCP_CONNECTED,
                request=None,
                actor=fake.user,
                team_id=connection.default_team_id,
                target_type="mcp_connection",
                target_id=connection.id,
                target_label=connection.application.name or connection.application.client_id,
                metadata={
                    "scope": connection.scope,
                    "allow_destructive": connection.allow_destructive,
                    "teams": len(connection.team_ids),
                    "reconsent": not created,
                },
            )
            if is_new_app:
                # A new app on the account is a risky kind (MIP-2063): tell its owner, who can
                # disconnect it if it was not them. Consenting again to an ACTIVE app is not new;
                # one brought back after a disconnect is (the plan limit treats it the same).
                credential = McpOAuthCredential(connection)
                mcp_notice.notify_credential_event(
                    credential=credential,
                    notice=mcp_notice.connected_notice(credential, action="oauth"),
                    tool_name="app_connected",
                )
                # The same news by email, where a stolen session cannot dismiss it (MIP-2240).
                credential_alert.notify_created(
                    fake.user,
                    kind=credential_alert.KIND_CONNECTION,
                    label=connection.application.name or connection.application.client_id,
                )
        return Response({"redirect_to": uri}, status=status.HTTP_200_OK)
