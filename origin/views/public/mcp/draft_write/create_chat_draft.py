"""`create_chat_draft`: keep a message for the member to read and send (MIP-3520).

It is stored with `chat_drafts.save_draft`; nothing is posted, notified or indexed. It may be made
only where the member could send it now: the same chats their list shows for this team, and the
send function's own refusals (`chat_messages.writable_chat`). The catalog entry is behind
`CHAT_DRAFTS_ENABLED`.
"""

from __future__ import annotations

import uuid
from typing import Any

from django.http import Http404

from origin.middleware.current_user import get_current_source
from origin.models.chat.unified_models import Channel, ChannelKind, Message
from origin.models.common.api_key_models import ApiKey
from origin.models.common.mcp_connection_models import McpConnection
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMembers
from origin.search_engine.agent.tools import register_tool
from origin.search_engine.agent.tools.base import (
    Tool,
    ToolContext,
    ToolError,
    ToolForbidden,
    wrap_workspace_content,
)
from origin.search_engine.agent.tools.body_limits import check_body_size
from origin.search_engine.agent.tools.note_targets import parse_chat_ref
from origin.search_engine.chunkers.base import CHAT_TYPE_LABEL
from origin.services import app_links, chat_drafts, chat_messages, plain_text
from origin.services.channel_scope import can_read_chat, channel_titles, chat_member_rows
from origin.views.public.mcp.draft_write.message_markdown import message_blocks


def _unreadable(chat_id: str) -> str:
    return f"Chat {chat_id} not found, or you are not a member of it."


def _through() -> dict[str, Any]:
    """The API key or app connection this call came through: the draft ends with it."""
    via = get_current_source() or {}
    if via.get("kind") == "api_key":
        through = {"api_key": ApiKey.objects.filter(pk=via.get("key_id")).first()}
    elif via.get("kind") == "oauth":
        through = {
            "mcp_connection": McpConnection.objects.filter(pk=via.get("connection_id")).first()
        }
    else:
        through = {}
    if not any(through.values()):
        raise ToolError("Only a connected app or an API key can save a chat draft.")
    return {**through, "app": via.get("app") or ""}


def _others_who_see(channel: Channel, user_id: str) -> int:
    if channel.kind == ChannelKind.PM:
        people = ProjectMembers.objects.filter(
            project_id=channel.project_id, attendee__is_deleted=False
        ).values_list("attendee_id", flat=True)
    else:
        people = chat_member_rows(channel).values_list("user_id", flat=True)
    return len({str(p) for p in people} - {str(user_id)})


def _run(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    chat_id, thread_id = parse_chat_ref(args.get("chat_id"), args.get("thread_id"))
    chat_id = str(uuid.UUID(chat_id))
    through = _through()
    user = CustomUser.objects.get(pk=ctx.user_id)

    channel = Channel.objects.filter(id=chat_id, is_deleted=False).first()
    if channel is None:
        raise ToolError(_unreadable(chat_id))
    if not can_read_chat(channel, ctx.team_id, ctx.user_id):
        raise ToolForbidden(_unreadable(chat_id))
    try:
        chat_messages.writable_chat(user, channel.id)
    except Http404:
        raise ToolError(_unreadable(chat_id))
    except chat_messages.ChatWriteRefused as exc:
        raise ToolError(str(exc))
    root = None
    if thread_id:
        root = Message.seen_by(user.id).filter(id=thread_id, channel=channel).first()
        if root is None:
            raise ToolError("Thread not found.")

    body_text = args.get("body_text")
    check_body_size(body_text, "body_text")
    body = message_blocks(str(body_text or "").strip(), ctx)
    words = plain_text.body_text(body)
    if not words.strip():
        raise ToolError("`body_text` is required and must be non-empty.")
    try:
        saved = chat_drafts.save_draft(
            user, channel, body=body, body_text=words, thread_root=root, **through
        )
    except chat_drafts.DraftRefused as exc:
        raise ToolError(str(exc))

    chat_type = CHAT_TYPE_LABEL[channel.kind]
    thread = str(root.id) if root else None
    title = channel_titles([channel], ctx.user_id).get(channel.id, "")
    return {
        "status": "draft_saved_not_sent",
        "message": "Draft saved. Nothing was sent. The member reads it in Genos and sends it.",
        "chat_type": chat_type,
        "chat_id": str(channel.id),
        "thread_id": thread,
        "chat_name": wrap_workspace_content(title),
        "other_people_who_would_see_it": _others_who_see(channel, ctx.user_id),
        "chat_url": app_links.chat_url(chat_type, str(channel.id), thread),
        "expires_at": saved.draft.expires_at.isoformat(),
        "replaced_an_older_draft": saved.replaced,
        "__summary__": "Saved a chat draft. Nothing was sent.",
    }


CREATE_CHAT_DRAFT = Tool(
    name="create_chat_draft",
    description=(
        "Save a draft message for one of the member's own chats, or for one thread of it. "
        "NOTHING IS SENT and nobody is notified: only the member sees the draft, and they send it "
        "themselves in Genos. You cannot send, edit or delete chat messages, and you are not told "
        "whether a draft was sent. Say so to the member and give them `chat_url`. One draft waits "
        "per chat and per thread (a new one replaces it) for up to 7 days."
    ),
    parameters_schema={
        "type": "OBJECT",
        "properties": {
            "chat_id": {
                "type": "STRING",
                "description": "The chat's id (from `list_my_chats` or a search) or its Genos URL.",
            },
            "thread_id": {
                "type": "STRING",
                "description": "For a reply in a thread: the id of the thread's first message.",
            },
            "body_text": {
                "type": "STRING",
                "description": (
                    "The message in markdown: text, lists, links and mentions of people "
                    "(`[@Name](user:<uuid>)`). No headings, tables, quotes, code blocks, images, "
                    "files or group mentions."
                ),
            },
        },
        "required": ["chat_id", "body_text"],
    },
    run=_run,
    requires_approval=True,
    mcp_only=True,
)

register_tool(CREATE_CHAT_DRAFT)
