"""`GET /api/v2/bootstrap/`: the small reads a page load makes, in one request (MIP-2720).

The web app asked for about twenty settings and lists one request at a time, each paying
authentication, the connection and a place in the queue for the API's threads. This view runs each of
those endpoints' OWN view inside one request, so the permission checks, throttles, team alignment and
answers are the endpoint's by construction: nothing here reads data or decides access.

The emoji catalogue is not listed: the browser keeps it and revalidates it with an ETag (a 304), which
a copy inside this answer would defeat.

The list is fixed here. The caller names only their team and the open project, which each endpoint
checks as it always does; it cannot name a URL. An endpoint that does not answer 200 is left out and
the client asks it directly, so errors look exactly as before.
"""

import io
import logging
import time
from urllib.parse import urlencode

from django.core.handlers.wsgi import WSGIRequest
from django.db import connection
from django.urls import resolve
from rest_framework import status
from rest_framework.response import Response

from origin.services.ops_alerts import note_server_error
from origin.services.security_events import note_forbidden
from origin.services.throttles import count_ahead
from origin.views.common.base_auth_api_view import AuthenticatedAPIView

logger = logging.getLogger(__name__)

# (path, query) per scope. `None` stands for the value the scope is named after.
USER_PARTS = (
    ("/api/v2/user/me/", {}),
    ("/api/v2/runtime-config/", {}),
    ("/api/v2/user/preferences/spotlight-web-search/", {}),
    ("/api/v2/user/preferences/timezone/", {}),
    ("/api/v2/user/preferences/ui-settings/", {}),
    ("/api/v2/user/preferences/language/", {}),
    ("/api/v2/user/notification-preferences/", {}),
    ("/api/v2/todo/reminders/", {}),
    ("/api/v2/milestone/favorite/list/", {}),
    ("/api/v3/personal-tags/", {}),
    ("/api/v3/pins/", {}),
    ("/api/v3/flags/", {"status": "active"}),
    ("/api/v3/reminders/", {}),
)
TEAM_PARTS = (
    ("/api/v2/team/exist/", {"team_id": None}),
    # `include=lockPlace` is what the app asks: the client only uses a part with the same query.
    ("/api/v2/mention-group/", {"team_id": None, "include": "lockPlace"}),
    # The app asks for open to-dos and 7 days of completed ones at startup (MIP-2918).
    ("/api/v2/todo/groups/", {"team_id": None, "done_days": "7"}),
    ("/api/v2/todo/categories/", {"team_id": None}),
    ("/api/v2/todo/schedules/", {"team_id": None}),
)
SELF_PARTS = (("/api/v2/team/getMyTeams/", {"user_id": None}),)
PROJECT_PARTS = (("/api/v2/sprint/config/", {"project_id": None}),)


def _filled(parts, value):
    for path, query in parts:
        yield path, {key: value if v is None else v for key, v in query.items()}


def _sub_request(request, path, query):
    """A GET of `path` as the same caller, with the outer request's headers."""
    meta = dict(request.META)
    meta.update(
        REQUEST_METHOD="GET",
        PATH_INFO=path,
        QUERY_STRING=urlencode(query),
        CONTENT_LENGTH="0",
    )
    meta.pop("CONTENT_TYPE", None)
    meta["wsgi.input"] = io.BytesIO()
    sub = WSGIRequest(meta)
    sub.user = request.user
    # DRF takes the caller as already authenticated: the outer request just did that, with the one
    # authentication class every listed view uses (pinned by test_bootstrap).
    sub._force_auth_user = request.user
    sub._force_auth_token = request.auth
    return sub


def _count_ahead(request, prepared):
    """The parts' rate limits, counted in one call per limit instead of one per part (MIP-2998).

    Each part's own throttle still decides; it only gets its count from here. A part that cannot
    be counted ahead counts itself, so a failure here changes nothing but the number of calls.
    """
    try:
        count_ahead(
            request.user,
            [
                (sub, match.func.view_class(**match.func.view_initkwargs).get_throttles())
                for _url, sub, match in prepared
            ],
        )
    except Exception:
        logger.exception("bootstrap rate limits not counted ahead")


def _read(request, sub, match):
    """The endpoint's own response, or None when it raised."""
    try:
        response = match.func(sub, *match.args, **match.kwargs)
        # The middleware that counts refusals and errors only sees the outer answer.
        if response.status_code == 403:
            note_forbidden(sub)
        elif response.status_code >= 500:
            note_server_error(sub, response.status_code)
        return response
    except Exception:
        logger.exception("bootstrap part failed path=%s", sub.path_info)
        note_server_error(request, 500)
        return None


class _Cost:
    """The queries of one part and the time in them, as a `connection.execute_wrapper`."""

    def __init__(self):
        self.queries = 0
        self.db_seconds = 0.0

    def __call__(self, execute, sql, params, many, context):
        started = time.perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            self.queries += 1
            self.db_seconds += time.perf_counter() - started


def _timed_read(request, sub, match, costs):
    """`_read`, with what it cost added to `costs` as `<path>:<queries>/<db ms>/<wall ms>`. The
    name is the listed path, never the query, so nothing about the caller reaches the log."""
    cost = _Cost()
    started = time.perf_counter()
    with connection.execute_wrapper(cost):
        response = _read(request, sub, match)
    name = sub.path_info.removeprefix("/api/").strip("/")
    costs.append(
        f"{name}:{cost.queries}/{round(cost.db_seconds * 1000)}"
        f"/{round((time.perf_counter() - started) * 1000)}"
    )
    return response


class BootstrapView(AuthenticatedAPIView):
    def get(self, request):
        parts = list(USER_PARTS) + list(_filled(SELF_PARTS, str(request.user.pk)))
        team_id = request.query_params.get("team_id")
        if team_id:
            parts += _filled(TEAM_PARTS, team_id)
        project_id = request.query_params.get("project_id")
        if project_id:
            parts += _filled(PROJECT_PARTS, project_id)

        prepared = []
        for path, query in parts:
            sub = _sub_request(request, path, query)
            sub.resolver_match = match = resolve(path)
            url = f"{path}?{urlencode(query)}" if query else path
            prepared.append((url, sub, match))
        _count_ahead(request, prepared)

        answered, costs = [], []
        for url, sub, match in prepared:
            response = _timed_read(request, sub, match, costs)
            if response is not None and response.status_code == 200 and hasattr(response, "data"):
                answered.append({"url": url, "data": response.data})
        # Written on the request's `perf.request` line (MIP-2998).
        request._request.perf_parts = ",".join(costs)
        return Response({"parts": answered}, status=status.HTTP_200_OK)
