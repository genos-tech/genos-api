"""`POST /api/public/v1/mcp` — the endpoint.

Auth, team resolution, then JSON-RPC dispatch. The tools do their own
ACL work, so this layer's job is narrow: establish *who* is calling and
*which team* they're calling about, and never let either be asserted by
the caller.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import time
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

from django.conf import settings
from rest_framework import authentication, exceptions
from rest_framework.response import Response

from origin.models.common.api_key_models import KEY_PREFIX, SCOPE_READ
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.llm import spend as llm_spend
from origin.search_engine.llm.choice import (
    reset_llm_choice,
    resolve_user_choice,
    set_llm_choice,
)
from origin.search_engine.metered import metered_request
from origin.search_engine.quota import get_mcp_enabled
from origin.services import (
    agent_calls,
    briefing_gate,
    mcp_notice,
    mcp_oauth,
    member_events,
    security_events,
    write_volume,
)
from origin.services.session_auth import SessionJWTAuthentication
from origin.views.common.api_key_auth import ApiKeyAuthentication
from origin.views.common.mcp_oauth_auth import McpOAuthAuthentication
from origin.views.public.anonymous_throttle import McpAnonymousThrottle
from origin.views.public.credentials import credential_of
from origin.views.public.mcp import (
    hook_tools,
    limit_gate,
    mcp_search_credits,
    prompts,
    protocol,
    request_guard,
    session_probe,
    surfaces,
    tools,
)
from origin.views.public.mcp.protocol import JsonRpcError
from origin.views.public.mcp.result_log import note_result
from origin.views.public.permissions import HasCredential, McpApiThrottle
from origin.views.public.v1_views import PublicApiView
from origin.views.utils.scope_guards import participates_in_team

log = logging.getLogger(__name__)


def _demo_search_capped(request: Any) -> bool:
    """MIP-2364: a demo user's `search_workspace` call counts against the demo daily caps. When a
    cap stops it the search still runs, plain (no rewrite, no rerank), never refused."""
    from origin.services.demo_ai_limits import check_demo_ask  # noqa: PLC0415

    return check_demo_ask(request, getattr(request, "user", None)) is not None


@contextlib.contextmanager
def _server_default_models(tool_name: str) -> Iterator[None]:
    """MIP-2371: a connected app picks no model, so without a bound choice the search's rerank
    (and rewrite, when asked for) inherits the server's answer model with thinking on. Binding the
    server's default provider lets the catalog's `subprocesses` pins apply, as they do in the app.
    """
    if tool_name != mcp_search_credits.SEARCH_TOOL:
        yield
        return
    token = set_llm_choice(resolve_user_choice(None, None))
    try:
        yield
    finally:
        reset_llm_choice(token)


def _limit_category(refusal: Any) -> str:
    """Which plan limit refused a call, from the refusal's own `limit_reached` data (the 429 body
    or the result's `_meta`), else `limit`."""
    try:
        data = getattr(refusal, "data", None)
        if isinstance(data, dict):
            found = (data.get("error") or {}).get("data") or {}
            if found.get("category"):
                return str(found["category"])
            found = (data.get("_meta") or {}).get("genos/limit") or {}
            if found.get("category"):
                return str(found["category"])
        elif isinstance(refusal, dict):
            found = (refusal.get("_meta") or {}).get("genos/limit") or {}
            if found.get("category"):
                return str(found["category"])
    except Exception:  # noqa: BLE001 - a category we cannot read is just `limit`
        pass
    return "limit"


CONNECTION_ENDED = "This connection has ended. Connect the app again."
API_KEY_AS_BEARER = "Send an API key as `Authorization: ApiKey <key>`, not as a Bearer token."


class McpView(PublicApiView):
    """MCP over Streamable HTTP, stateless.

    Inherits `PublicApiView` for its authenticators (the only place a key
    authenticates), `resolve_team` and the per-key throttle, but
    **replaces its permission set**, and that is the one surprising
    thing in this file:

    `HasRequiredScope` decides read-vs-write from the HTTP method. Every
    MCP message is a POST — `tools/list` and a read-only `tools/call`
    included — so inheriting it unchanged would 403 a read-scoped key on
    every request it ever makes, including pure reads. Scope is therefore
    enforced per *tool* in `tools.call`, which is the only place that
    knows whether a given message writes.

    That forfeits the safe-by-default property `permissions.py` is built
    around, where a new endpoint inherits the rule instead of having to
    remember it. The compensation is that there is no "new endpoint"
    here: one view, one dispatcher, and a write tool cannot reach the
    registry without passing the scope check in `tools.call`.
    """

    # An API key, or a connected app's OAuth access token (MIP-1077). The OAuth one goes first
    # because both it and SimpleJWT read `Bearer`: it takes a token that is one of ours and
    # passes on any other, so a session JWT still reaches the permission's own refusal.
    authentication_classes = [
        McpOAuthAuthentication,
        SessionJWTAuthentication,
        ApiKeyAuthentication,
    ]
    permission_classes = [HasCredential]
    throttle_classes = [McpApiThrottle]
    # POST only. Earlier MCP revisions opened a standalone SSE stream with
    # GET and ended sessions with DELETE; this revision has neither, and
    # the spec says to answer both with 405. Claude Code still tries the
    # GET and carries on unbothered when it gets one.
    http_method_names = ["post", "options"]
    # The body is JSON-RPC's to judge, and it answers in JSON-RPC's own
    # words (`_parse`: an array is -32600 "Expected a single JSON-RPC
    # request object."), which a client shows. The base view's guard would
    # answer `[1]` with a bare 400 `{"error": ...}` instead.
    object_body_required = False

    # Which endpoint this is (MIP-1594): `None` is the full catalog, otherwise a key of
    # `surfaces.SURFACE_SEGMENTS`, set per URL with `as_view(surface=...)`, never per request.
    surface: str | None = None

    def dispatch(self, request, *args, **kwargs):
        # Before DRF authenticates or parses anything: an oversized request is refused on its
        # `Content-Length` alone, so it costs no key lookup and no JSON parse (`request_guard`).
        refusal = request_guard.refusal_for(request)
        if refusal is not None:
            return refusal
        # For the prompt hook's time budget (MIP-4196): authentication and throttles count.
        request.received_at = time.monotonic()
        return super().dispatch(request, *args, **kwargs)

    def _echoable_id(self) -> Any:
        """The JSON-RPC `id` to echo in an answer made before the call is read, or None.

        An unreadable body just has no id, and a large one is not parsed for it: that would
        spend a full parse of up to the request limit on a caller who has not authenticated.
        """
        if request_guard.too_big_to_echo_id(self.request):
            return None
        try:
            data = self.request.data
            if isinstance(data, dict):
                return data.get("id")
        except Exception:  # noqa: BLE001 - an unreadable body just has no id
            pass
        return None

    def disabled_message(self) -> str | None:
        # `PUBLIC_API_DISABLED` (all key access) or `MCP_DISABLED` (this
        # endpoint only), MIP-865.
        if getattr(settings, "MCP_DISABLED", False):
            return "MCP is temporarily unavailable."
        return super().disabled_message()

    def disabled_response(self, message: str) -> Response:
        # The transport's own convention is a JSON-RPC error body, so a
        # client shows the message instead of a bare HTTP failure. 503
        # is the HTTP half. The id is echoed when the body is readable.
        request_id = self._echoable_id()
        error = JsonRpcError(protocol.SERVICE_UNAVAILABLE, message, http_status=503)
        return Response(error.as_response(request_id), status=error.http_status)

    def handle_exception(self, exc):
        if isinstance(exc, (exceptions.NotAuthenticated, exceptions.AuthenticationFailed)):
            # A refused call is counted per address; past the limit the answer is a 429, not
            # another 401 (MIP-1367). Authenticated calls never pass through here.
            return self.anonymous_limit_response() or self.unauthorized_response(exc)
        return super().handle_exception(exc)

    def anonymous_limit_response(self) -> Response | None:
        """The 429 for an address that keeps presenting no valid credential, or None.

        JSON-RPC shaped like every other refusal here, and with the body unread: the point of
        the limit is that a refused caller costs next to nothing. `data` tells a client it was a
        limit and which one (`limit_reached` / `category`, as the plan limits do).
        """
        throttle = McpAnonymousThrottle()
        if throttle.allow_request(self.request, self):
            return None
        wait = max(1, int(throttle.wait() or 60))
        error = JsonRpcError(
            protocol.INVALID_REQUEST,
            "Too many requests without a valid credential from this address. "
            f"Wait {wait} seconds, then connect again.",
            data={"limit_reached": True, "category": McpAnonymousThrottle.scope},
            http_status=429,
        )
        response = Response(error.as_response(None), status=429)
        response["Retry-After"] = str(wait)
        return response

    def unauthorized_response(self, exc) -> Response:
        """A 401 an MCP client can act on (MIP-1078).

        The HTTP half: `WWW-Authenticate`. When OAuth is set up (`MCP_RESOURCE_METADATA_URL`)
        it is `Bearer resource_metadata="<url>"`, which is how a client that was never told
        how to sign in finds out (RFC 9728, and the MCP authorization spec says MUST); when
        a credential WAS presented and refused it also says `error="invalid_token"`, which is
        what tells a client to refresh or start over rather than give up. Without that
        setting it is the header it always was, so nothing changes until OAuth exists.

        The body half is the transport's own convention, a JSON-RPC error, so a client shows
        a message instead of DRF's bare `{"detail": ...}`. The id is echoed when readable.
        """
        request_id = self._echoable_id()
        # The authenticator's own words, as before: the API-key one says "Invalid or
        # revoked API key." for an unknown, a revoked and an expired key alike, and an
        # OAuth authenticator will say its own. Only the shape of the body is new.
        # A JWT error's `detail` is a dict, and a client shows this text to the person (MIP-4305).
        message = str(exc.detail) if isinstance(exc.detail, str) else self._ended_words()
        error = JsonRpcError(protocol.INVALID_REQUEST, message, http_status=401)
        response = Response(error.as_response(request_id), status=401)
        challenge = self.challenge(failed=isinstance(exc, exceptions.AuthenticationFailed))
        response["WWW-Authenticate"] = (
            challenge or self.get_authenticate_header(self.request) or "Bearer"
        )
        return response

    def _ended_words(self) -> str:
        """For a Bearer value no authenticator knows."""
        presented = authentication.get_authorization_header(self.request).split()
        if len(presented) == 2 and presented[1].startswith(KEY_PREFIX.encode()):
            return API_KEY_AS_BEARER
        return CONNECTION_ENDED

    def _has_prompts(self) -> bool:
        return surfaces.publishes(self.surface, "get_my_briefing")

    def challenge(self, *, failed: bool) -> str | None:
        """The `WWW-Authenticate` challenge that points at the OAuth metadata, or None
        when OAuth is not configured. On a surface it points at that URL's own metadata (RFC 9728
        section 3.3: the document's `resource` must be the URL that was called), and only while
        the setting is on, so it stays dark with the rest of OAuth."""
        url = (getattr(settings, "MCP_RESOURCE_METADATA_URL", "") or "").strip()
        if not url or '"' in url or "\n" in url or "\r" in url:
            return None
        if self.surface is not None:
            url = mcp_oauth.metadata_url_for(self.surface)
        params = []
        if failed:
            params.append('error="invalid_token"')
        params.append(f'resource_metadata="{url}"')
        return "Bearer " + ", ".join(params)

    def post(self, request):
        # The agent call log's facts for a `tools/call` (MIP-2006), set by `_dispatch`.
        self._agent_trace: agent_calls.CallTrace | None = None
        body = None
        try:
            self._check_origin(request)
            body = self._parse(request)
            response = self._dispatch(request, body)
        except JsonRpcError as exc:
            request_id = None
            if isinstance(getattr(request, "data", None), dict):
                request_id = request.data.get("id")
            if self._agent_trace is not None:
                self._agent_trace.mark_failed(exc)
            response = Response(exc.as_response(request_id), status=exc.http_status)
        except Exception as exc:
            # Not ours to answer (DRF makes the 500), but the call still leaves its row, written
            # at once because there is no response to attach it to.
            if self._agent_trace is not None:
                self._agent_trace.mark_failed(exc)
                agent_calls.schedule(object(), self._agent_trace)
                self._agent_trace = None
            raise
        if body is not None:
            # MIP-2010 spike, off unless `MCP_SESSION_ID_PROBE`: adds `Mcp-Session-Id` to a
            # successful `initialize` and logs whether later calls send it back. Never raises.
            session_probe.observe(request, body, response)
        if self._agent_trace is not None:
            # After the response has gone out; never blocks or fails the call.
            agent_calls.schedule(response, self._agent_trace)
        return response

    def http_method_not_allowed(self, request, *args, **kwargs):
        # GET and DELETE stay 405. With the session probe on, they are logged first: a DELETE is
        # a client ending its session, which is what the probe wants to see (MIP-2010).
        session_probe.observe_other_method(request)
        return super().http_method_not_allowed(request, *args, **kwargs)

    # -- transport concerns ------------------------------------------------

    def _check_origin(self, request) -> None:
        """Reject a cross-origin browser caller.

        A spec MUST, aimed at DNS rebinding: a page on the open web
        resolving a hostname to a private address and then driving a
        local MCP server. Genuine MCP clients are not browsers and send
        no `Origin` at all — Claude Code doesn't — so the check only ever
        fires on something that is a browser and shouldn't be here.
        """
        origin = request.headers.get("Origin")
        if not origin:
            return
        allowed = set(getattr(settings, "CORS_ALLOWED_ORIGINS", []) or [])
        if origin in allowed:
            return
        host = (urlparse(origin).hostname or "").lower()
        if host in {"localhost", "127.0.0.1", "::1"}:
            return
        raise JsonRpcError(
            protocol.INVALID_REQUEST,
            f"Origin {origin} is not allowed.",
            http_status=403,
        )

    def _parse(self, request) -> dict[str, Any]:
        body = request.data
        if isinstance(body, (bytes, str)):
            try:
                body = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise JsonRpcError(protocol.PARSE_ERROR, "Invalid JSON.", http_status=400)
        if not isinstance(body, dict):
            # A batch (JSON array) lands here too. Batching was removed in
            # the current revision and no client we serve sends one.
            raise JsonRpcError(
                protocol.INVALID_REQUEST,
                "Expected a single JSON-RPC request object.",
                http_status=400,
            )
        return body

    # -- dispatch ----------------------------------------------------------

    def _dispatch(self, request, body: dict[str, Any]) -> Response:
        method = body.get("method")
        params = body.get("params") or {}
        modern = protocol.is_modern(body)

        # Branch on the *absence of an id*, not on the method name: that
        # is what makes a JSON-RPC message a notification, and the rule
        # has to hold for a notification we've never heard of.
        # `notifications/initialized` arrives this way from every legacy
        # client, and answering it with a JSON-RPC envelope — even a
        # correct-looking one — violates the protocol.
        if "id" not in body:
            return Response(status=202)

        request_id = body.get("id")

        if modern:
            protocol.validate_headers(body, request.headers)
        declared = protocol.requested_version(body)
        if declared is not None and declared not in protocol.SUPPORTED_VERSIONS:
            raise protocol.unsupported_version(declared)

        if method == "initialize":
            return self._ok(request_id, protocol.initialize_result(params), modern=modern)

        if method == "ping":
            return self._ok(request_id, {}, modern=modern)

        if method == "server/discover":
            return self._ok(request_id, self._discover(), modern=modern)

        # Everything past here needs to know who is asking and about what.
        name = params.get("name") if isinstance(params, dict) else None
        # The plugin's prompt hook only: every other call is treated as before.
        prompt_hook = name == hook_tools.ANSWERS and (
            method == "tools/call" and surfaces.is_hook_call(self.surface, name)
        )
        try:
            ctx, scope = self._context(request)
        except JsonRpcError:
            # A plugin's hook runs on its own, so a refusal (a Free plan, a team left) would show
            # the person an error at every prompt: answer with nothing instead. Nothing is read.
            if prompt_hook:
                return self._ok(request_id, hook_tools.empty(), modern=modern)
            raise
        allow_destructive = self._allows_destructive(request)

        if method == "tools/list":
            listed = [
                tools.describe(t, getattr(credential_of(request), "kind", "api_key"))
                for t in tools.visible_tools(
                    scope, allow_destructive=allow_destructive, surface=self.surface
                )
            ]
            # The one cacheable result we serve, so the one that carries
            # cache hints. See `protocol.CACHE_HINTS_NO_STORE` for why the
            # answer is "don't store this".
            return self._ok(
                request_id,
                {"tools": listed},
                modern=modern,
                cache_hints=protocol.CACHE_HINTS_NO_STORE,
            )

        if method == "tools/call":
            # The plan's calls-per-minute / per-day / search limits (MIP-1367, phase 3): dark. With
            # `MCP_TIER_LIMITS_MODE` unset this returns None on its first line.
            self._agent_trace = self._start_agent_trace(request, ctx, scope, params)
            # A hook's call is not one the member or their model made: it does not use up the
            # plan's calls (the per-credential throttle still holds it).
            limited = (
                None
                if prompt_hook
                else limit_gate.admit_response(request, request_id, params, ctx.user_id)
            )
            if limited is not None:
                if self._agent_trace is not None:
                    self._agent_trace.mark_limited(_limit_category(limited))
                return limited
            result = self._call_tool(
                params,
                ctx,
                scope,
                allow_destructive,
                credential_kind=getattr(credential_of(request), "kind", "api_key"),
                request=request,
                surface=self.surface,
            )
            if prompt_hook and result == hook_tools.empty():
                # Nothing was read or given: no row in the call log for it (MIP-4196).
                self._agent_trace = None
            return self._ok(request_id, result, modern=modern)

        # The secretary's commands (MIP-1073). Behind the same gate as the tools they
        # ask the model to call: a prompt for a plan the member does not have would only
        # lead to a refusal on the first tool.
        if method == "prompts/list":
            # The prompts send the model to `get_my_briefing`: a URL that does not publish it
            # lists none (and `prompts/get` answers as for an unknown prompt, below).
            return self._ok(
                request_id,
                {"prompts": prompts.list_prompts() if self._has_prompts() else []},
                modern=modern,
                cache_hints=protocol.CACHE_HINTS_NO_STORE,
            )

        if method == "prompts/get":
            if not isinstance(params, dict):
                raise JsonRpcError(
                    protocol.INVALID_PARAMS, "`params` must be an object.", http_status=400
                )
            if not self._has_prompts():
                raise prompts.unknown_prompt(params.get("name"), ())
            # Written for what this key can do: see `prompts.py`.
            visible = frozenset(
                t.name
                for t in tools.visible_tools(
                    scope, allow_destructive=allow_destructive, surface=self.surface
                )
            )
            return self._ok(
                request_id,
                prompts.get_prompt(params.get("name"), params.get("arguments"), visible),
                modern=modern,
            )

        raise protocol.method_not_found(str(method), modern=modern)

    def _start_agent_trace(self, request, ctx, scope, params) -> agent_calls.CallTrace | None:
        """The agent call log's record of this call (MIP-2006), or None while the log is off."""
        try:
            if not agent_calls.enabled():
                return None
            credential = credential_of(request)
            if credential is None:
                return None
            name = params.get("name") if isinstance(params, dict) else None
            args = params.get("arguments") if isinstance(params, dict) else None
            trace = agent_calls.CallTrace(
                user=getattr(request, "user", None),
                team_id=ctx.team_id,
                credential=credential,
                tool_name=name,
                scope=scope,
                raw_args=args if isinstance(args, dict) else None,
                run_keys=agent_calls.identify(request, params),
            )
            agent_calls.start_run(trace)
            return trace
        except Exception:  # noqa: BLE001 - the log never fails a call
            log.warning("agent call log trace failed", exc_info=True)
            return None

    def _ok(
        self,
        request_id: Any,
        payload: dict[str, Any],
        *,
        modern: bool,
        cache_hints: dict[str, Any] | None = None,
    ) -> Response:
        return Response(
            protocol.envelope(
                request_id, protocol.result(payload, modern=modern, cache_hints=cache_hints)
            )
        )

    def _discover(self) -> dict[str, Any]:
        return {
            "supportedVersions": list(protocol.SUPPORTED_VERSIONS),
            "capabilities": dict(protocol.CAPABILITIES),
            "_meta": {"io.modelcontextprotocol/serverInfo": dict(protocol.SERVER_INFO)},
            "instructions": protocol.initialize_result({})["instructions"],
        }

    # -- identity ----------------------------------------------------------

    def _context(self, request) -> tuple[ToolContext, str]:
        """Establish the server-trusted `(team, user)` every tool assumes.

        Every tool docstring calls `ctx.team_id` "server-trusted", which
        is only true if something checks it. `resolve_team` refuses a team
        the key's owner isn't a member of, for both kinds of key (a team
        key since MIP-718). The gate below is the looser one —
        `participates_in_team` also admits guests and cross-team
        participants — so for MCP it is now redundant; it stays as the
        line that holds if `resolve_team` ever widens.
        """
        team = self.resolve_team(request)
        if team is None:
            credential = credential_of(request)
            # The team it was asked for, else the one it falls back to: a connection whose
            # default team its owner has left must say so, not "no team named".
            named = self._named_team_id(request)
            if not named and not request.query_params.get("team_id"):
                # Only when the request named NOTHING: a malformed `team_id` is its own
                # mistake ("No team for this request" below), not a problem with the default.
                named = (
                    str(credential.default_team_id)
                    if credential and credential.default_team_id
                    else None
                )
            if named:
                if credential is not None and credential.kind != "api_key":
                    raise self._team_not_allowed(named)
                raise self._not_a_member(named)
            raise JsonRpcError(
                protocol.INVALID_PARAMS,
                "No team for this request. A personal access token must name "
                "one with ?team_id=<uuid> on the server URL; a team-scoped key "
                "carries its own.",
                http_status=400,
            )

        user_id = str(request.user.id)
        team_id = str(team.team_id)
        if not participates_in_team(team_id, user_id):
            raise self._not_a_member(team_id)

        # MCP is a Pro-and-up capability. Checked HERE because this is
        # the one place both `tools/list` and `tools/call` pass through,
        # so neither can be reached without it — a gate on the two call
        # sites is a gate someone forgets when a third arrives.
        #
        # `initialize`, `ping` and `server/discover` deliberately stay
        # open: they carry no workspace data, and answering them lets the
        # client complete its handshake and SHOW this message instead of
        # reporting a bare connection failure.
        if not get_mcp_enabled(user_id):
            raise JsonRpcError(
                protocol.INVALID_REQUEST,
                "MCP is available on the Core plan and above, and your current plan "
                "doesn't include it. Plan details are in Genos under "
                "Settings → Plan & Usage. The REST API at "
                "/api/public/v1/ is available on every plan.",
                http_status=403,
            )

        scope = getattr(request.auth, "scope", SCOPE_READ)
        return ToolContext(team_id=team_id, user_id=user_id, surface="mcp"), scope

    @staticmethod
    def _allows_destructive(request) -> bool:
        """The key's owner opted it into destructive tools (MIP-723).

        Read off the key, never inferred from scope: a write key minted
        before the opt-in existed edits tasks but deletes nothing.
        """
        return getattr(request.auth, "allow_destructive", False) is True

    @staticmethod
    def _named_team_id(request) -> str | None:
        """The team the caller *asked for*, whether or not it resolved —
        the key's own team, else `?team_id=`. Lets a refusal tell "you
        named no team" apart from "you named one you aren't in". A value
        that isn't a UUID counts as naming nothing: that one *is* a typo,
        and the no-team message is the one that shows the right shape."""
        credential = credential_of(request)
        if credential is not None and credential.pinned_team_id:
            return str(credential.pinned_team_id)
        try:
            return str(uuid.UUID(str(request.query_params.get("team_id"))))
        except (ValueError, AttributeError, TypeError):
            return None

    @staticmethod
    def _not_a_member(team_id: str) -> JsonRpcError:
        """The refusal for a valid key whose owner isn't on the team.

        This used to say "Team not found.", which sent people hunting for
        a typo in a `team_id` that was correct. Saying "you aren't a
        member" leaks nothing: it reads the same whether or not the team
        exists, and it only echoes the id the caller supplied. Key states
        (unknown, revoked, expired) are a different refusal, made earlier
        in `api_key_auth`, and deliberately stay undifferentiated.

        403, not 404: a modern-era client reads a 404 carrying a JSON-RPC
        body as "this server lacks the method".
        """
        return JsonRpcError(
            protocol.INVALID_REQUEST,
            f"This API key is valid, but its owner isn't a member of team "
            f"{team_id}, or was removed from it. Ask an admin of that team "
            "to add you back, or point ?team_id= at a team you belong to.",
            http_status=403,
        )

    @staticmethod
    def _team_not_allowed(team_id: str) -> JsonRpcError:
        """The same refusal for a connected app (MIP-1078): it works in the teams its
        owner granted it, and only while they are still in them."""
        return JsonRpcError(
            protocol.INVALID_REQUEST,
            f"This connection can't use team {team_id}: it wasn't granted that team, or "
            "its owner isn't a member of it any more. Choose another team, or change the "
            "teams this connection may use in Genos under Settings → Connected apps.",
            http_status=403,
        )

    def _call_tool(
        self,
        params: dict[str, Any],
        ctx: ToolContext,
        scope: str,
        allow_destructive: bool,
        credential_kind: str = "api_key",
        request=None,
        surface: str | None = None,
    ) -> dict[str, Any]:
        """One `get_my_briefing` in flight per member (MIP-2092): a second one asked while the
        first is being built gets a "retry in N seconds" suggestion instead of running a heavy
        call in parallel (`origin/services/briefing_gate.py`). Every other call goes straight on."""
        held = None
        if params.get("name") == briefing_gate.TOOL_NAME:
            gate = briefing_gate.enter(ctx.team_id, ctx.user_id)
            if isinstance(gate, briefing_gate.Busy):
                busy = briefing_gate.busy_result(gate)
                note_result(request, briefing_gate.TOOL_NAME, busy)
                trace = getattr(self, "_agent_trace", None)
                if trace is not None:
                    trace.result = busy
                return busy
            held = gate
        try:
            return self._call_tool_ungated(
                params,
                ctx,
                scope,
                allow_destructive,
                credential_kind=credential_kind,
                request=request,
                surface=surface,
            )
        finally:
            briefing_gate.leave(held)

    def _call_tool_ungated(
        self,
        params: dict[str, Any],
        ctx: ToolContext,
        scope: str,
        allow_destructive: bool,
        credential_kind: str = "api_key",
        request=None,
        surface: str | None = None,
    ) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise JsonRpcError(
                protocol.INVALID_PARAMS, "`arguments` must be an object.", http_status=400
            )

        def unknown(tool_name: str) -> Exception:
            available = ", ".join(
                t.name
                for t in tools.visible_tools(
                    scope, allow_destructive=allow_destructive, surface=surface
                )
            )
            return JsonRpcError(
                protocol.INVALID_PARAMS,
                f"Unknown tool: {tool_name}. Available: {available}.",
            )

        credential = credential_of(request) if request is not None else None
        trace = getattr(self, "_agent_trace", None)

        # The plan's bulk-size, page-size and chat-history limits (MIP-1367, phase 3): dark. A call
        # a tool would refuse first (read-only key, no destructive opt-in) is left to it.
        arguments, limited = limit_gate.prepare(
            name, arguments, ctx, scope, allow_destructive, surface=surface
        )
        if limited is not None:
            note_result(request, name, limited)
            if trace is not None:
                trace.mark_limited(_limit_category(limited))
                trace.result = limited
            return limited

        def audit(tool_name: str, outcome: str, args: dict[str, Any], declared) -> None:
            # A destructive call leaves a trace of which key or connected app made it
            # (MIP-1140). Names and ids only: `note_mcp_destructive` decides what is kept.
            if trace is not None and outcome == security_events.DESTRUCTIVE_REFUSED:
                trace.destructive_refused = True
            if credential is None:
                return
            security_events.note_mcp_destructive(
                getattr(request, "_request", request),
                credential,
                team_id=ctx.team_id,
                tool=tool_name,
                outcome=outcome,
                arguments=args,
                declared=declared,
            )

        def record_use(tool, resolved_args: dict[str, Any]) -> None:
            # Which item the member's AI app opened or changed, as a marker (MIP-1143):
            # ids from the call's own arguments, never anything it returned.
            if trace is not None:
                trace.resolved_args = resolved_args
            member_events.record_call(
                user=getattr(request, "user", None),
                team_id=ctx.team_id,
                tool_name=tool.name,
                write=tool.write,
                args=resolved_args,
                credential=credential,
            )
            if tool.write:
                # The rewrite-volume alert (MIP-2265): counts rows changed per key or app.
                write_volume.note_write(
                    request,
                    credential,
                    team_id=ctx.team_id,
                    tool_name=tool.name,
                    args=resolved_args,
                )

        def notify(tool, resolved_args: dict[str, Any], payload: dict[str, Any]) -> None:
            # What the member's AI app just did, as a notice to the member (MIP-1432).
            mcp_notice.notify_owner(
                user=getattr(request, "user", None),
                team_id=ctx.team_id,
                credential=credential,
                tool_name=tool.name,
                args=resolved_args,
                payload=payload or {},
            )

        # `search_workspace` embeds its query, which costs money. Bound the
        # spend to a named surface so it lands on this team's ledger
        # instead of `unattributed`.
        #
        # The tool runs inline, on the request thread, deliberately:
        # `TaskActivity.actor` is read from a thread-local that
        # `CurrentUserMiddleware` sets per request. Hand this to a worker
        # thread and every task Claude edits shows up in the activity feed
        # with no author.
        #
        # MIP-1965: `search_workspace` is metered under the billable surface `mcp_search`, so its
        # rewrite and rerank are charged to the caller's AI credits. With no credits left it runs
        # plain (no model call, metered under `mcp`, never charged) and says so. The same while a
        # monthly spend limit is reached (MIP-2363).
        spend_surface = "mcp"
        if name == mcp_search_credits.SEARCH_TOOL:
            notice = mcp_search_credits.plain_notice(ctx.user_id, ctx.team_id)
            if notice or _demo_search_capped(request):
                ctx = dataclasses.replace(ctx, plain_search=True, plain_search_notice=notice)
            else:
                spend_surface = mcp_search_credits.MCP_SEARCH_SURFACE
        with (
            _server_default_models(name),
            metered_request(surface=spend_surface, user_id=ctx.user_id, team_id=ctx.team_id),
        ):
            if trace is not None and spend_surface != "mcp":
                # A billable surface: the log copies what the credit engine charged for this call.
                spend_ctx = llm_spend.current_context()
                trace.credit_request_id = getattr(spend_ctx, "request_id", None)
            try:
                result = tools.call(
                    name,
                    arguments,
                    ctx,
                    scope,
                    allow_destructive=allow_destructive,
                    on_unknown_tool=unknown,
                    credential_kind=credential_kind,
                    audit=audit,
                    record_use=record_use,
                    notify=notify,
                    received=getattr(request, "received_at", None),
                    surface=surface,
                )
                # Size and name for the `perf.request` line, and the shadow cap's log line
                # (MIP-1367). Observes only: `result` goes back exactly as built.
                note_result(request, name, result)
                if trace is not None:
                    trace.result = result
                return result
            except JsonRpcError:
                raise
            except Exception:  # noqa: BLE001 — an unexpected bug is ours, not the caller's
                log.exception("MCP tool %s failed", name)
                raise JsonRpcError(
                    protocol.INTERNAL_ERROR,
                    f"`{name}` failed unexpectedly. This is a bug in Genos, not in your request.",
                )
