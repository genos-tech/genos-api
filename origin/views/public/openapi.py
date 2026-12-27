"""The OpenAPI document for `/api/public/v1/`, and why it is written by hand.

Served from the API rather than shipped in the frontend so there is ONE
copy. A spec duplicated into the marketing site is a spec that drifts,
and the drift is invisible — nobody notices a stale schema until an
integrator has already built against it.

## Hand-authored, with a test instead of a generator

`drf-spectacular` was the obvious choice and is the wrong one here. It
introspects serializers, and these views have none: `v1_views` builds its
responses from explicit dicts (`_serialize_task`) precisely so the public
shape cannot drift when a model gains a field. Pointed at them, a
generator produces empty schemas that then need hand-written annotations
on every method — the same hand-authoring, spread across the view file
and coupled to a dependency.

What a generator really buys is "the spec cannot fall behind the code".
`tests/test_public_openapi.py` buys that directly: it walks
`urls/public/urls.py` and fails if a route or method is missing here.
That is the guarantee, without the 200-view blast radius of turning
schema generation on for the whole `origin` app.

## Unauthenticated on purpose

You need the document to work out how to authenticate. It describes
routes rather than exposing them, and every path in it enforces its own
key check.
"""

from __future__ import annotations

import copy

from django.conf import settings
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from origin.views.public.mcp import surfaces

API_VERSION = "1.0.0"

# `required` names EVERY key the endpoint always returns, and
# `additionalProperties: false` forbids any it does not. Both matter:
# without `required`, a response missing every field still validates;
# without `additionalProperties`, a new model column leaking into
# `_serialize_task` ships silently. A schema with neither cannot fail a
# contract test, which is the same as not having one.
#
# `nullable` is NOT the opposite of `required` here. `display_id` is
# always present and sometimes null — that is `required` plus
# `nullable`, and conflating the two is how optional-looking fields
# quietly disappear.
_TASK = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "id",
        "display_id",
        "title",
        "status",
        "custom_status",
        "priority",
        "project_id",
        "team_id",
        "assignee_id",
        "reporter_id",
        "due_date",
        "start_date",
        "created_at",
        "updated_at",
    ],
    "properties": {
        "id": {"type": "integer", "example": 4821},
        "display_id": {
            "type": "string",
            "nullable": True,
            "description": "Project code + per-project number, e.g. `GEN-42`. Null until the project has a code.",
            "example": "GEN-42",
        },
        "title": {"type": "string", "example": "Ship the public API"},
        "status": {"type": "string", "example": "Open"},
        "custom_status": {
            "type": "object",
            "nullable": True,
            "description": "The project's own label for `status`, or null when the task has none.",
            "additionalProperties": False,
            "required": ["id", "name", "category"],
            "properties": {
                "id": {"type": "integer"},
                "name": {"type": "string", "example": "Ready"},
                "category": {"type": "string", "example": "Open"},
            },
        },
        "priority": {"type": "string", "nullable": True, "example": "High"},
        "project_id": {"type": "integer", "nullable": True},
        "team_id": {"type": "string", "format": "uuid", "nullable": True},
        "assignee_id": {"type": "string", "format": "uuid", "nullable": True},
        "reporter_id": {"type": "string", "format": "uuid", "nullable": True},
        "due_date": {"type": "string", "format": "date", "nullable": True},
        "start_date": {"type": "string", "format": "date", "nullable": True},
        "created_at": {"type": "string", "format": "date-time"},
        "updated_at": {"type": "string", "format": "date-time"},
    },
}

_PROJECT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["id", "name", "code", "team_id", "is_private", "created_at"],
    "properties": {
        "id": {"type": "integer"},
        "name": {"type": "string"},
        "code": {"type": "string", "nullable": True},
        "team_id": {"type": "string", "format": "uuid", "nullable": True},
        "is_private": {"type": "boolean"},
        "created_at": {"type": "string", "format": "date-time"},
    },
}

_ERROR = {
    "type": "object",
    "properties": {"error": {"type": "string"}},
}

# The framework's refusals (the key, the scope, a rate limit) name their sentence `detail`.
_DETAIL = {
    "type": "object",
    "required": ["detail"],
    "properties": {"detail": {"type": "string"}},
}

# The app's own answer at a monthly limit (`quota_guards`), plus `resets_at`.
_MONTHLY_LIMIT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["error", "limit_reached", "used", "limit", "category", "resets_at"],
    "properties": {
        "error": {
            "type": "string",
            "example": "You've created all 50 tasks for this month. Upgrade your plan to keep going.",
        },
        "limit_reached": {"type": "boolean", "example": True},
        "used": {"type": "integer", "example": 50},
        "limit": {"type": "integer", "example": 50},
        "category": {"type": "string", "example": "task_create"},
        "resets_at": {
            "type": "string",
            "format": "date-time",
            "description": "When the count starts over: the 1st of next month, 00:00 UTC.",
            "example": "2027-01-01T00:00:00+00:00",
        },
    },
}


def _json(schema):
    return {"content": {"application/json": {"schema": schema}}}


def _error(description):
    return {"description": description, **_json(_ERROR)}


def _refused(description):
    return {"description": description, **_json(_DETAIL)}


def _write_forbidden():
    """A write's 403: the key's scope says `detail`; View only on the project says `error`."""
    return {
        "description": "This key is read-only, or you have View only access to the project.",
        **_json({"anyOf": [_DETAIL, _ERROR]}),
    }


_ARCHIVED = "The project is archived."


OPENAPI = {
    "openapi": "3.0.3",
    "info": {
        "title": "Genos Public API",
        "version": API_VERSION,
        "description": (
            "Read and write tasks and projects in your Genos workspace.\n\n"
            "Authenticate with an API key created in **Settings → Developer**. "
            "Send it as `Authorization: ApiKey <key>` — the scheme is `ApiKey`, "
            "not `Bearer`, so a key can never be mistaken for a session token "
            "by middleware that only looks for `Bearer`.\n\n"
            "Keys are either a **personal access token** (acts as you, across "
            "every team you belong to — so `team_id` is required where a team "
            "must be chosen) or **team-scoped** (bound to one team, which is "
            "then implied).\n\n"
            "Write endpoints additionally require a key created with `write` "
            "scope. A read key gets 403, never a silent no-op."
        ),
    },
    "servers": [
        {"url": "https://api.genosai.dev", "description": "Production"},
    ],
    "components": {
        "securitySchemes": {
            "ApiKey": {
                "type": "apiKey",
                "in": "header",
                "name": "Authorization",
                "description": "`ApiKey <your key>`",
            }
        },
        "schemas": {
            "Task": _TASK,
            "Project": _PROJECT,
            "Error": _ERROR,
            "Detail": _DETAIL,
            "MonthlyLimit": _MONTHLY_LIMIT,
        },
    },
    "security": [{"ApiKey": []}],
    "tags": [
        {"name": "identity", "description": "Who this key belongs to."},
        {"name": "projects"},
        {"name": "tasks"},
    ],
    "paths": {
        "/api/public/v1/me/": {
            "get": {
                "tags": ["identity"],
                "summary": "Identify the caller",
                "description": (
                    "Resolves the key to its user and reports the key's own "
                    "scope and team binding. The first call to make when "
                    "wiring up an integration — it answers 'is this key live, "
                    "and what may it do' without touching any data."
                ),
                "responses": {
                    "200": {
                        "description": "The authenticated user and the key used.",
                        **_json(
                            {
                                "type": "object",
                                "properties": {
                                    "user_id": {"type": "string", "format": "uuid"},
                                    "username": {"type": "string"},
                                    "email": {"type": "string", "format": "email"},
                                    "key": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string", "format": "uuid"},
                                            "name": {"type": "string"},
                                            "scope": {
                                                "type": "string",
                                                "enum": ["read", "write"],
                                            },
                                            "team_id": {
                                                "type": "string",
                                                "format": "uuid",
                                                "nullable": True,
                                                "description": (
                                                    "Null for a personal access token."
                                                ),
                                            },
                                        },
                                    },
                                },
                            }
                        ),
                    },
                    "401": _refused("Missing, unknown, revoked or expired key."),
                },
            }
        },
        "/api/public/v1/projects/": {
            "get": {
                "tags": ["projects"],
                "summary": "List projects you can see",
                "description": (
                    "Scoped to your project memberships, not the whole team — "
                    "the same rule the app itself applies."
                ),
                "parameters": [
                    {
                        "name": "team_id",
                        "in": "query",
                        "schema": {"type": "string", "format": "uuid"},
                        "description": (
                            "Required for a personal access token. Ignored for "
                            "a team-scoped key, which already names its team."
                        ),
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Projects visible to this key.",
                        **_json(
                            {
                                "type": "object",
                                "properties": {
                                    "projects": {
                                        "type": "array",
                                        "items": {"$ref": "#/components/schemas/Project"},
                                    }
                                },
                            }
                        ),
                    },
                    "400": _error("`team_id` required for a personal access token."),
                    "401": _refused("Missing or invalid key."),
                },
            }
        },
        "/api/public/v1/tasks/": {
            "get": {
                "tags": ["tasks"],
                "summary": "List tasks",
                "parameters": [
                    {
                        "name": "team_id",
                        "in": "query",
                        "schema": {"type": "string", "format": "uuid"},
                        "description": "Required for a personal access token.",
                    },
                    {
                        "name": "project_id",
                        "in": "query",
                        "schema": {"type": "integer"},
                        "description": "Narrow to one project you belong to.",
                    },
                    {
                        "name": "limit",
                        "in": "query",
                        # NO `maximum`. In OpenAPI that means "reject
                        # above this", and the server CLAMPS instead — a
                        # generated client would refuse to send limit=200
                        # locally for a request the server would have
                        # happily answered with 100. The constraint has to
                        # describe what the server does, not what it
                        # would be tidy for it to do.
                        "schema": {"type": "integer", "default": 50, "minimum": 1},
                        "description": (
                            "Default 50. Values above 100 are clamped to 100 and values "
                            "below 1 are clamped to 1 — never rejected."
                        ),
                    },
                    {
                        "name": "offset",
                        "in": "query",
                        # `maximum` IS right here: the server returns 400
                        # above this, so a client refusing early agrees
                        # with it.
                        "schema": {
                            "type": "integer",
                            "default": 0,
                            "minimum": 0,
                            "maximum": 1000000,
                        },
                        "description": (
                            "Default 0. Above 1,000,000 the request is refused with 400 "
                            "rather than answered with an empty page — at that size it is "
                            "almost always a paging-loop bug."
                        ),
                    },
                ],
                "responses": {
                    "200": {
                        "description": "A page of tasks, newest first.",
                        **_json(
                            {
                                "type": "object",
                                "properties": {
                                    "tasks": {
                                        "type": "array",
                                        "items": {"$ref": "#/components/schemas/Task"},
                                    },
                                    "total": {
                                        "type": "integer",
                                        "description": "Total matching tasks, for paging.",
                                    },
                                    "limit": {"type": "integer"},
                                    "offset": {"type": "integer"},
                                },
                            }
                        ),
                    },
                    "400": _error("Bad `project_id`, `limit` or `offset`."),
                    "401": _refused("Missing or invalid key."),
                    "404": _error("Project not found, or not one you belong to."),
                },
            },
            "post": {
                "tags": ["tasks"],
                "summary": "Create a task",
                "description": (
                    "Requires a key with `write` scope. Each task counts toward the monthly "
                    "task limit of the plan of the person who made the key, as a task made in "
                    "the app does."
                ),
                "requestBody": {
                    "required": True,
                    **_json(
                        {
                            "type": "object",
                            "required": ["title", "project_id"],
                            "properties": {
                                "title": {"type": "string", "maxLength": 255},
                                "project_id": {"type": "integer"},
                                "status": {"type": "string", "default": "Open"},
                                "priority": {"type": "string", "nullable": True},
                                "assignee_id": {
                                    "type": "string",
                                    "format": "uuid",
                                    "nullable": True,
                                    "description": (
                                        "A person of the project or of its team who can see "
                                        "the project. Anyone else is a 400 and no task is made."
                                    ),
                                },
                                "due_date": {
                                    "type": "string",
                                    "format": "date",
                                    "nullable": True,
                                    "description": "YYYY-MM-DD.",
                                },
                            },
                        }
                    ),
                },
                "responses": {
                    "201": {
                        "description": "The created task.",
                        **_json({"$ref": "#/components/schemas/Task"}),
                    },
                    "400": _error(
                        "`title` or `project_id` is missing, an unknown status, a `due_date` "
                        "that is not YYYY-MM-DD, or an `assignee_id` who cannot be assigned "
                        "in this project."
                    ),
                    "401": _refused("Missing or invalid key."),
                    "403": _refused("This key is read-only."),
                    "404": _error("Project not found, or not one you belong to."),
                    "409": _error(_ARCHIVED),
                    "429": {
                        "description": (
                            "Either the monthly task limit or a rate limit. With "
                            "`limit_reached: true` it is the monthly limit: no task was made, "
                            "and sending the request again does not help before `resets_at` "
                            "or a change of plan. Without `limit_reached` it is a rate limit: "
                            "wait the seconds in the `Retry-After` header."
                        ),
                        **_json(
                            {
                                "oneOf": [
                                    {"$ref": "#/components/schemas/MonthlyLimit"},
                                    {"$ref": "#/components/schemas/Detail"},
                                ]
                            }
                        ),
                    },
                },
            },
        },
        "/api/public/v1/tasks/{task_id}/": {
            "parameters": [
                {
                    "name": "task_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "integer"},
                }
            ],
            "get": {
                "tags": ["tasks"],
                "summary": "Fetch one task",
                "responses": {
                    "200": {
                        "description": "The task.",
                        **_json({"$ref": "#/components/schemas/Task"}),
                    },
                    "401": _refused("Missing or invalid key."),
                    "404": _error(
                        "No such task — or one you cannot see. The two are "
                        "deliberately indistinguishable, so task ids cannot be "
                        "probed for existence."
                    ),
                },
            },
            "patch": {
                "tags": ["tasks"],
                "summary": "Update a task",
                "description": (
                    "Requires `write` scope. Only `title`, `status` and "
                    "`priority` are writable: the field list is an allowlist, "
                    "not a passthrough, so a new model column never silently "
                    "joins the public API. When changing `status`, send a `reason` "
                    "(not stored on the task): Genos posts it on the task as a "
                    "comment in the key owner's name, \"Status: Open → Closed: "
                    '...", marked as made through the connected app. Without one the '
                    "change still goes through and the response carries a `suggestions` "
                    "list asking for it."
                ),
                "requestBody": {
                    "required": True,
                    **_json(
                        {
                            "type": "object",
                            "minProperties": 1,
                            "properties": {
                                "title": {"type": "string", "maxLength": 255},
                                "status": {
                                    "type": "string",
                                    "enum": [
                                        "Open",
                                        "WIP",
                                        "Blocked",
                                        "Pending",
                                        "Closed",
                                        "Rejected",
                                        "Deleted",
                                    ],
                                },
                                "reason": {
                                    "type": "string",
                                    "maxLength": 1000,
                                    "description": (
                                        "Why the status changes. Optional, but a status "
                                        "change without it gets a `suggestions` entry."
                                    ),
                                },
                                "priority": {"type": "string"},
                            },
                        }
                    ),
                },
                "responses": {
                    "200": {
                        "description": "The updated task.",
                        **_json({"$ref": "#/components/schemas/Task"}),
                    },
                    "400": _error(
                        "Empty title, no writable field supplied, an unknown status, or a "
                        "`reason` over 1000 characters (`field: reason`)."
                    ),
                    "401": _refused("Missing or invalid key."),
                    "403": _write_forbidden(),
                    "404": _error("No such task, or not one you can see."),
                    "409": _error(_ARCHIVED),
                },
            },
        },
        # Documented as one opaque POST on purpose. The body is JSON-RPC
        # 2.0 and its real schema is the MCP specification, not ours —
        # enumerating `initialize` / `tools/list` / `tools/call` here
        # would be a second, worse copy of a document that already exists
        # and versions independently. What belongs in *our* spec is that
        # the route exists, what authenticates it, and where to read the
        # rest.
        "/api/public/v1/mcp": {
            "post": {
                "tags": ["mcp"],
                "summary": "Model Context Protocol endpoint",
                "description": (
                    "Speaks [MCP](https://modelcontextprotocol.io) over Streamable "
                    "HTTP, so an AI coding agent can read and work your Genos tasks "
                    "directly. **Requires the Pro plan or above** — the rest of "
                    "this API is available on every plan. Point a client at this "
                    "URL with your API key:\n\n"
                    "```\nclaude mcp add --transport http genos \\\n"
                    "  https://api.genosai.dev/api/public/v1/mcp \\\n"
                    '  --header "Authorization: ApiKey gnos_..."\n```\n\n'
                    "A personal access token must also name a team, as "
                    "`?team_id=<uuid>` on the URL; a team-scoped key carries its "
                    "own. A read-only key sees only the read tools — writing "
                    "tasks and comments needs a write-scoped key.\n\n"
                    "Stateless: no sessions, and no GET stream (both were removed "
                    "in revision 2026-07-28). Supported revisions are returned by "
                    "`initialize` and `server/discover`."
                ),
                "parameters": [
                    {
                        "name": "team_id",
                        "in": "query",
                        "schema": {"type": "string", "format": "uuid"},
                        "description": "Required for a personal access token.",
                    }
                ],
                "requestBody": {
                    "required": True,
                    **_json({"type": "object", "description": "A JSON-RPC 2.0 request."}),
                },
                "responses": {
                    "200": {
                        "description": "A JSON-RPC 2.0 response.",
                        **_json({"type": "object"}),
                    },
                    "202": {"description": "A JSON-RPC notification was accepted."},
                    "400": _error("Malformed request, or no team named."),
                    "401": _error("Missing or invalid key."),
                    "403": _error("Plan does not include MCP, or a disallowed Origin."),
                    "404": _error("Unknown JSON-RPC method, or team not found."),
                },
            }
        },
        "/api/public/v1/mcp/html-upload": {
            "post": {
                "tags": ["mcp"],
                "summary": "Send an HTML note's page as a file",
                "description": (
                    "The second step of the MCP tool `upload_html_note`, which answers with "
                    "this URL and a one-time token. The request body is the page's file, as it "
                    "is (`curl --data-binary @page.html`), sent with `Authorization: Upload "
                    "<token>`. The token works once, for 10 minutes, for the note it was made "
                    "for. Available only where the tool is."
                ),
                "security": [],
                "parameters": [
                    {
                        "name": "Authorization",
                        "in": "header",
                        "required": True,
                        "schema": {"type": "string"},
                        "description": "`Upload <token>`.",
                    }
                ],
                "requestBody": {
                    "required": True,
                    "content": {"text/html": {"schema": {"type": "string"}}},
                },
                "responses": {
                    "200": {
                        "description": "The saved note and its warnings, as text.",
                        "content": {"text/plain": {"schema": {"type": "string"}}},
                    },
                    "400": {"description": "Not saved; the text says why."},
                    "401": {"description": "The token is unknown, used or expired."},
                    "403": {"description": "Plan or team access, or a disallowed Origin."},
                    "404": {"description": "File upload is not available."},
                    "411": {"description": "No Content-Length."},
                    "413": {"description": "Larger than any plan's page size."},
                    "415": {"description": "Sent as a form instead of as the body."},
                    "429": {"description": "Too many requests."},
                },
            }
        },
    },
}

# MIP-1594: each surface is the same POST as `/api/public/v1/mcp`, with its own path. Only the
# tool list differs (see `origin/views/public/mcp/surfaces.py`); the auth and the plan rule are the same.
for _segment in surfaces.SURFACE_SEGMENTS:
    _surface_path = copy.deepcopy(OPENAPI["paths"]["/api/public/v1/mcp"])
    _surface_post = _surface_path["post"]
    _surface_post["summary"] = f"Model Context Protocol endpoint, `{_segment}` tools only"
    _surface_post["description"] = (
        f"The same server as `/api/public/v1/mcp`, publishing only the `{_segment}` tools "
        "(a fixed list: a tool outside it is refused as unknown). Authentication, the plan "
        "rule and `?team_id=` are the same as on the full endpoint."
    )
    OPENAPI["paths"][f"/api/public/v1/mcp/{_segment}"] = _surface_path


_HTML_UPLOAD_PATH = "/api/public/v1/mcp/html-upload"


def _published() -> dict:
    """`OPENAPI` without the routes whose switch is off."""
    if settings.HTML_NOTE_UPLOAD:
        return OPENAPI
    paths = {path: item for path, item in OPENAPI["paths"].items() if path != _HTML_UPLOAD_PATH}
    return {**OPENAPI, "paths": paths}


class OpenApiSchemaView(APIView):
    """`GET /api/public/v1/openapi.json` — the spec itself.

    `AllowAny`: you need this document in order to work out how to
    authenticate against everything else in it.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        return Response(_published(), status=status.HTTP_200_OK)
