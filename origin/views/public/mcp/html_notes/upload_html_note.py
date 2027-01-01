"""`upload_html_note` (MIP-3440): MCP-only, the first half of saving an HTML note from a file.

It saves nothing. It answers with a one-time address and the command that sends the file there
(`views/public/mcp/html_upload.py`, which runs `save_html_note` with the file as the page). The
target, title, summary and tags are fixed here, in the grant (`services/html_upload_grants.py`), so
the upload carries only the page.

What can be refused before a file is sent is refused here: a plan without HTML notes, a note that
cannot be replaced, a wrong kind of target or folder, an unknown tag. Everything is judged again at
the upload.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings

from origin.middleware import current_user
from origin.search_engine.agent.tools import Tool, ToolContext
from origin.search_engine.agent.tools.base import ToolError
from origin.search_engine.agent.tools.note_tag_args import parse_tag_names
from origin.services import html_note_limits, html_notes, html_upload_grants
from origin.services.email_unsubscribe import public_base_url
from origin.views.public.credentials import credential_of
from origin.views.public.mcp.html_notes.save_html_note import SAVE_HTML_NOTE

UPLOAD_PATH = "/api/public/v1/mcp/html-upload"

#: What the grant carries to `save_html_note`. The page is not here: it is the file.
_GRANT_ARGS = (
    "title",
    "summary",
    "note_id",
    "note_type",
    "folder_id",
    "project_id",
    "task_id",
    "chat_id",
    "thread_id",
    "tags",
)

_BY_HAND = "Pass the page as `html` to `save_html_note` instead."


def _feature_on() -> None:
    # Defence in depth: the catalog does not list the tool while the switch is off.
    if not getattr(settings, "HTML_NOTE_UPLOAD", False):
        raise ToolError("Saving an HTML note from a file is not available yet.")


def _command(url: str, token: str) -> str:
    return (
        f'curl -sS -X POST -H "Authorization: Upload {token}" '
        f'-H "Content-Type: text/html; charset=utf-8" --data-binary @page.html "{url}"'
    )


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    _feature_on()
    try:
        limits = html_note_limits.limits_for(ctx.user_id)
    except html_note_limits.HtmlNotesNotOnPlan as not_on_plan:
        return not_on_plan.reply()
    base = public_base_url()
    # The upload acts as the credential that asked, so there has to be one.
    credential = credential_of(getattr(current_user._state, "request", None))
    if not base or credential is None:
        raise ToolError(f"File upload is not set up on this server. {_BY_HAND}")
    parse_tag_names(args, ctx)
    if args.get("note_id") not in (None, ""):
        html_notes.check_replaceable(args, ctx)
    else:
        html_notes.check_new_target(args, ctx)

    grant = {
        "user_id": str(ctx.user_id),
        "team_id": str(ctx.team_id),
        "credential_kind": credential.kind,
        "credential_id": str(credential.id),
        # What this call said it was (an API key's User-Agent): the upload itself comes from `curl`.
        "client_app": getattr(credential, "client_app", None),
        "args": {k: args[k] for k in _GRANT_ARGS if args.get(k) not in (None, "")},
    }
    try:
        token = html_upload_grants.mint(grant)
    except html_upload_grants.GrantStoreDown:
        raise ToolError(f"No upload address could be made just now. {_BY_HAND}") from None
    url = f"{base}{UPLOAD_PATH}"
    return {
        "saved": False,
        "upload_url": url,
        "method": "POST",
        "headers": {"Authorization": f"Upload {token}"},
        "command": _command(url, token),
        "expires_in_seconds": html_upload_grants.TTL_SECONDS,
        "max_bytes": limits.max_bytes,
        "next_step": (
            "Nothing is saved yet. Run `command` with `page.html` replaced by the file's path. "
            "It works once; the answer is the saved note with its warnings."
        ),
        "__summary__": "Upload address made: send the file to save the note",
    }


_PROPERTIES = SAVE_HTML_NOTE.parameters_schema["properties"]

UPLOAD_HTML_NOTE = Tool(
    name="upload_html_note",
    description=(
        "Get a one-time address to save an HTML note from a file. REQUIRES USER APPROVAL. Pass "
        "`note_type` and `title` as for `save_html_note`, without `html`."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {name: spec for name, spec in _PROPERTIES.items() if name != "html"},
        "required": [],
    },
    run=_run,
    requires_approval=True,
    mcp_only=True,
)


def mcp_description() -> str:
    return (
        "Save an HTML note from a file on your machine, so the page is not copied into the "
        "conversation: the saved page is the file, byte for byte. Use it instead of "
        "`save_html_note` when the page is already a file, it is large or it has embedded "
        "pictures, and you can run a command that reaches the network. This call saves nothing: "
        "it takes what `save_html_note` takes except `html` (`note_type` with `title`, and the "
        "target; `note_id` to replace the page of an HTML note) and answers with an upload "
        "address and a `curl` command. Run the command with the file's path: its answer is the "
        "saved note, with the same `warnings` and `suggestions`. The address works once and for "
        "10 minutes, and takes a UTF-8 file within your plan's size (`max_bytes`). The same plan "
        "limits, rights and sharing rules as `save_html_note` apply, and its description says "
        "what a page needs. Requires a write-scoped API key."
    )
