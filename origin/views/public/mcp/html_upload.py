"""`POST /api/public/v1/mcp/html-upload` (MIP-3440): the file `upload_html_note` asked for.

The one-time token in `Authorization: Upload <token>` is the credential, and it only ever does one
thing: run `save_html_note` with the request body as the page, for the target fixed when the token
was made. Nothing is read from the address's query or from any other header.

The upload acts as the API key or connected app that asked for the token, so it is judged as that
credential's next call would be, at the moment of the upload: the credential is still live, the
member active and in the team, the plan still includes MCP, the connection may still write, and then
everything `save_html_note` checks. It is served by the MCP view, so throttles, the off switches, the
security log, the notice to the member and the write count are the ones every MCP write has.

Answers are plain text, what a person's terminal or an agent reads: 200 the text `save_html_note`
answers with, else one sentence that says what to do.
"""

from __future__ import annotations

from typing import Any

from django.http import HttpResponse
from rest_framework import authentication, exceptions

from origin.models.common.api_key_models import ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.services import (
    agent_calls,
    html_notes,
    html_upload_grants,
    mcp_oauth,
    security_events,
)
from origin.services.html_note_limits import MAX_PAGE_BYTES
from origin.services.mcp_credential import McpOAuthCredential
from origin.views.public.credentials import team_for
from origin.views.public.mcp import request_guard, tools
from origin.views.public.mcp.protocol import JsonRpcError
from origin.views.public.mcp.views import McpView

KEYWORD = "Upload"
TOOLS = ("upload_html_note", "save_html_note")

_GONE = (
    "This upload address has expired or was already used. Nothing was saved. Call "
    "`upload_html_note` for a new one."
)


def _live_credential(grant: dict[str, Any]):
    """The credential that asked for the grant, as it is now, or None when it may not act."""
    if grant["credential_kind"] == ApiKey.kind:
        key = (
            ApiKey.objects.select_related("user", "team").filter(pk=grant["credential_id"]).first()
        )
        if key is None or not key.is_active or key.suspended_at is not None:
            return None
        key.client_app = grant.get("client_app")
        credential = key
    elif grant["credential_kind"] == McpOAuthCredential.kind and mcp_oauth.enabled():
        connection = (
            McpConnection.objects.select_related("application", "user", "default_team")
            .filter(pk=grant["credential_id"])
            .first()
        )
        if connection is None or not connection.is_active or connection.suspended_at is not None:
            return None
        credential = McpOAuthCredential(connection)
    else:
        return None
    user = credential.user
    if user is None or not user.is_active or getattr(user, "is_deleted", False):
        return None
    return credential if str(user.id) == grant["user_id"] else None


class UploadGrantAuthentication(authentication.BaseAuthentication):
    def authenticate(self, request):
        header = authentication.get_authorization_header(request).split()
        if len(header) != 2 or header[0].lower() != KEYWORD.lower().encode():
            return None
        try:
            token = header[1].decode("ascii")
        except UnicodeError:
            raise exceptions.AuthenticationFailed(_GONE) from None
        grant = html_upload_grants.read(token)
        credential = _live_credential(grant) if grant else None
        if credential is None:
            raise exceptions.AuthenticationFailed(_GONE)
        note_used = (
            security_events.note_api_key_used
            if credential.kind == ApiKey.kind
            else security_events.note_mcp_used
        )
        note_used(getattr(request, "_request", request), credential)
        request.upload_token, request.upload_grant = token, grant
        return (credential.user, credential)

    def authenticate_header(self, request):
        return KEYWORD


def _text(message: str, status: int) -> HttpResponse:
    response = HttpResponse(message, status=status, content_type="text/plain; charset=utf-8")
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _switched_on() -> bool:
    """Off with `HTML_NOTE_UPLOAD` or `HTML_NOTES`, or with either tool on the operator's kill list."""
    return all(
        tools.published(tools.BY_NAME[name]) and name not in tools._disabled_tools()
        for name in TOOLS
    )


class HtmlUploadView(McpView):
    authentication_classes = [UploadGrantAuthentication]
    http_method_names = ["post", "options"]

    def dispatch(self, request, *args, **kwargs):
        # Before anything is authenticated or read: the switches, then the declared size. A file too
        # large for any plan leaves its address unspent.
        if not _switched_on():
            return _text("Not found.", 404)
        if request.method == "POST":
            if request.content_type.startswith("multipart/"):
                return _text(
                    "Send the file as the request body (`curl --data-binary @file`), not as a "
                    "form. Nothing was saved.",
                    415,
                )
            length = request_guard.declared_length(request)
            if length is None or request.META.get("HTTP_TRANSFER_ENCODING"):
                return _text("Send the file with its length (`Content-Length`).", 411)
            if length > MAX_PAGE_BYTES:
                return _text(
                    f"The file is {length:,} bytes and no plan takes more than "
                    f"{MAX_PAGE_BYTES:,} bytes per page. Nothing was saved. Make it smaller.",
                    413,
                )
        # `McpView.dispatch` checks the size of a JSON-RPC message, which this is not.
        return super(McpView, self).dispatch(request, *args, **kwargs)

    @staticmethod
    def _named_team_id(request) -> str | None:
        # What the "you are not in this team" refusals name: the grant's, never the address's.
        return request.upload_grant["team_id"]

    def resolve_team(self, request):
        """The grant's team, while the credential still reaches it."""
        credential, wanted = request.auth, request.upload_grant["team_id"]
        team = team_for(credential, request.user.id, wanted)
        return team if team is not None and str(team.team_id) == wanted else None

    def handle_exception(self, exc):
        if isinstance(exc, (exceptions.NotAuthenticated, exceptions.AuthenticationFailed)):
            if (limited := self.anonymous_limit_response()) is not None:
                return limited
            response = _text(_GONE, 401)
            response["WWW-Authenticate"] = KEYWORD
            return response
        return super().handle_exception(exc)

    def disabled_response(self, message: str):
        return _text(message, 503)

    def post(self, request):
        try:
            self._check_origin(request)
            # `_context` is the MCP's own gate: the team, membership and the plan's MCP.
            ctx, scope = self._context(request)
        except JsonRpcError as exc:
            return _text(exc.message, exc.http_status)
        try:
            page = request._request.body.decode("utf-8")
        except UnicodeDecodeError:
            page = None
        if page is None or "\x00" in page:
            return _text(
                "The file is not UTF-8 text. Nothing was saved. Save it as UTF-8 and call "
                "`upload_html_note` again.",
                400,
            )
        if not html_upload_grants.consume(request.upload_token):
            return _text(_GONE, 401)

        params = {
            "name": "save_html_note",
            "arguments": {**request.upload_grant["args"], "html": page},
        }
        self._agent_trace = self._start_agent_trace(request, ctx, scope, params)
        try:
            with html_notes.page_from_uploaded_file():
                result = self._call_tool(
                    params,
                    ctx,
                    scope,
                    self._allows_destructive(request),
                    credential_kind=request.auth.kind,
                    request=request,
                )
        except JsonRpcError as exc:
            if self._agent_trace is not None:
                self._agent_trace.mark_failed(exc)
            response = _text(exc.message, 500)
        else:
            response = _text(result["content"][0]["text"], 400 if result["isError"] else 200)
        if self._agent_trace is not None:
            agent_calls.schedule(response, self._agent_trace)
        return response
