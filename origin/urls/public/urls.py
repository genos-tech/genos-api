"""Public API routes — `/api/public/v1/`.

A separate module and a separate prefix, following the precedent
`chat/v3_urls.py` set: a new surface gets its own file with its own URL
map in the docstring, rather than accreting into the v2 pile.

`public` in the path is doing real work. `/api/v2/` and `/api/v3/` are
internal surfaces that change when the client needs them to; anything
under `/api/public/` is a contract with people who are not in this
repository, and the prefix is the reminder that breaking it is different
in kind from breaking the others.

    GET    /api/public/v1/me/
    GET    /api/public/v1/projects/
    GET    /api/public/v1/tasks/
    POST   /api/public/v1/tasks/
    GET    /api/public/v1/tasks/<int:task_id>/
    PATCH  /api/public/v1/tasks/<int:task_id>/
    POST   /api/public/v1/mcp            (MCP — JSON-RPC, no trailing slash)
    POST   /api/public/v1/mcp/html-upload    (an HTML note's page as a file, one-time token)
    GET    /api/public/v1/openapi.json   (unauthenticated — the spec)
"""

from django.urls import path

from origin.views.public.mcp import surfaces
from origin.views.public.mcp.html_upload import HtmlUploadView
from origin.views.public.mcp.views import McpView
from origin.views.public.openai_challenge import openai_apps_challenge_view
from origin.views.public.openapi import OpenApiSchemaView
from origin.views.public.secret_scanning_views import SecretScanningView
from origin.views.public.v1_views import (
    MeView,
    ProjectListView,
    TaskDetailView,
    TaskListCreateView,
)

urlpatterns = [
    # First so the spec is reachable even if a route below is
    # misconfigured — a broken API with readable docs is debuggable.
    path(
        "api/public/v1/openapi.json",
        OpenApiSchemaView.as_view(),
        name="public_v1_openapi",
    ),
    path("api/public/v1/me/", MeView.as_view(), name="public_v1_me"),
    path("api/public/v1/projects/", ProjectListView.as_view(), name="public_v1_projects"),
    path("api/public/v1/tasks/", TaskListCreateView.as_view(), name="public_v1_tasks"),
    path(
        "api/public/v1/tasks/<int:task_id>/",
        TaskDetailView.as_view(),
        name="public_v1_task_detail",
    ),
    # No trailing slash: this URL is pasted verbatim into MCP client
    # config, and `openapi.json` above set the precedent that a path
    # people copy by hand doesn't get one. `APPEND_SLASH` can't rescue a
    # POST anyway — the redirect would drop the body.
    path("api/public/v1/mcp", McpView.as_view(), name="public_v1_mcp"),
    # MIP-1594: the same server, narrower lists. A fixed set of tool names per URL (see
    # `origin/views/public/mcp/surfaces.py`); the full endpoint above is unchanged.
    *[
        path(
            f"api/public/v1/mcp/{segment}",
            McpView.as_view(surface=surface),
            name=f"public_v1_mcp_{surface.replace('-', '_')}",
        )
        for segment, surface in surfaces.SURFACE_SEGMENTS.items()
    ],
    # MIP-3440: the file `upload_html_note` asked for. Its one-time token is the credential.
    path("api/public/v1/mcp/html-upload", HtmlUploadView.as_view(), name="public_v1_html_upload"),
    # MIP-2271: GitHub secret scanning posts leaked-key matches here (signature is the credential).
    path(
        "api/public/v1/secret-scanning/",
        SecretScanningView.as_view(),
        name="public_v1_secret_scanning",
    ),
    # MIP-1108: ChatGPT's plugin portal checks the host serves its token here (404 unless
    # `OPENAI_APPS_CHALLENGE` is set). At the origin's `.well-known`, so not under /api.
    path(
        ".well-known/openai-apps-challenge",
        openai_apps_challenge_view,
        name="openai_apps_challenge",
    ),
]
