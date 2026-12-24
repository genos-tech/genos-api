"""The rules of a chat draft (MIP-3525): who keeps one, how long, and when it is erased.

A draft is served and kept only while its owner could still send it from where it waits:

* they are in the chat (`channel_scope.chat_member_q`'s rule, written per row here);
* the chat is there and not archived, and neither is its project;
* a thread's first message is still in that chat;
* the API key or app connection it came through has not ended;
* it is younger than `LIFETIME`.

A draft that stops passing is never served. It is erased at once where the change happens
(`erase_for_*`, called from leaving, archiving and disconnecting), and by `erase_dead_drafts`,
which the reminder tick runs, for expiry and for anything no call site told us about. The sweep
runs whether or not `CHAT_DRAFTS_ENABLED` is on: the switch hides the feature, it keeps nothing.

One paused key or connection is different: its drafts are hidden while it is paused, not erased.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.utils import timezone

from origin.models.chat.draft_models import ChatDraft
from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMembers
from origin.services.draft_text_match import same_words
from origin.services.mcp_client_family import APP_FAMILIES

log = logging.getLogger(__name__)

# Where a send names the draft it came from, inside the message's `metadata`. Never stored.
SENT_KEY = "draftId"

LIFETIME = timedelta(days=7)
MAX_PER_PERSON = 20


class DraftRefused(Exception):
    """`code` is `not_found` (no such chat or thread for this person), `read_only` (archived, or
    they may only view it) or `too_many`."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Saved:
    draft: ChatDraft
    # A waiting draft of the same chat or thread was replaced.
    replaced: bool


def enabled() -> bool:
    return bool(getattr(settings, "CHAT_DRAFTS_ENABLED", False))


def _standing_q(now) -> Q:
    """The drafts that may still be kept: the list at the top of this module."""
    in_chat = Exists(
        ChannelMember.objects.filter(
            channel_id=OuterRef("channel_id"), user_id=OuterRef("user_id"), is_deleted=False
        )
    )
    on_project = Exists(
        ProjectMembers.objects.filter(
            project_id=OuterRef("channel__project_id"), attendee_id=OuterRef("user_id")
        )
    )
    return (
        Q(expires_at__gt=now)
        & Q(channel__is_deleted=False, channel__archived_at__isnull=True)
        # Both are also true when there is no project, key or connection (an outer join).
        & Q(channel__project__archived_at__isnull=True)
        & (Q(thread_root__isnull=True) | Q(thread_root__channel_id=F("channel_id")))
        & (
            (~Q(channel__kind=ChannelKind.PM) & Q(in_chat))
            | (Q(channel__kind=ChannelKind.PM) & Q(on_project))
        )
        & Q(api_key__revoked_at__isnull=True)
        & (Q(api_key__expires_at__isnull=True) | Q(api_key__expires_at__gt=now))
        & Q(mcp_connection__revoked_at__isnull=True)
    )


def waiting_drafts(user_id) -> QuerySet:
    """The drafts `user_id` may see now, newest first."""
    return ChatDraft.objects.filter(
        _standing_q(timezone.now()),
        user_id=user_id,
        api_key__suspended_at__isnull=True,
        mcp_connection__suspended_at__isnull=True,
    ).order_by("-ts_updated_at")


def save_draft(
    user,
    channel: Channel,
    *,
    body,
    body_text: str,
    thread_root: Message | None = None,
    app: str = "",
    api_key=None,
    mcp_connection=None,
) -> Saved:
    """Keep `body` as `user`'s draft for the chat, or for one thread of it. It replaces the one
    waiting there, under a new id. Nothing is posted and nobody is told."""
    from origin.services.archive import archived_channel_response
    from origin.services.channel_scope import is_chat_member

    if channel.is_deleted or not is_chat_member(channel.id, user.id):
        raise DraftRefused("not_found", "Chat not found.")
    if thread_root is not None and (
        thread_root.channel_id != channel.id
        or thread_root.is_thread_reply
        or thread_root.deleted_at is not None
    ):
        raise DraftRefused("not_found", "Thread not found.")
    refusal = archived_channel_response(channel, user.id)
    if refusal is not None:
        raise DraftRefused("read_only", refusal.data["error"])

    now = timezone.now()
    with transaction.atomic():
        # One save at a time per person, so two cannot both take the twentieth place.
        CustomUser.objects.select_for_update(no_key=True).filter(pk=user.pk).first()
        here = ChatDraft.objects.filter(user=user, channel=channel, thread_root=thread_root)
        replaced = here.filter(_standing_q(now)).exists()
        here.delete()
        standing = ChatDraft.objects.filter(_standing_q(now), user=user)
        if standing.count() >= MAX_PER_PERSON:
            raise DraftRefused(
                "too_many",
                f"{MAX_PER_PERSON} drafts are already waiting. Send or discard one first.",
            )
        draft = ChatDraft.objects.create(
            user=user,
            channel=channel,
            thread_root=thread_root,
            body=body,
            body_text=body_text,
            app=app,
            api_key=api_key,
            mcp_connection=mcp_connection,
            expires_at=now + LIFETIME,
        )
    return Saved(draft=draft, replaced=replaced)


def draft_being_sent(user_id, channel_id, parent_id, draft_id) -> ChatDraft | None:
    """The person's own waiting draft of this chat, or of this thread, that a send names. None
    for anything else, and on any failure: a send never stops for its draft."""
    try:
        pk = uuid.UUID(str(draft_id))
        thread = uuid.UUID(str(parent_id)) if parent_id else None
    except ValueError:
        return None
    try:
        with transaction.atomic():
            return (
                waiting_drafts(user_id)
                .filter(pk=pk, channel_id=channel_id, thread_root_id=thread)
                .first()
            )
    except Exception:  # noqa: BLE001
        log.exception("chat_drafts: could not read a sent draft")
        return None


def mark_for_sent(draft: ChatDraft, sent_body) -> dict | None:
    """The AI mark for a message sent from `draft`: the app that wrote it when the text is
    unchanged, else None. The same forms as `message_via`."""
    try:
        if not same_words(draft.body, sent_body):
            return None
        mark = {"kind": "api_key" if draft.api_key_id else "oauth"}
        if draft.app in APP_FAMILIES:
            mark["app"] = draft.app
        return mark
    except Exception:  # noqa: BLE001
        log.exception("chat_drafts: could not compare a sent draft")
        return None


def discard_sent(user_id, draft: ChatDraft) -> None:
    """Erase the draft a message was just sent from. A failure leaves it for its expiry."""
    try:
        with transaction.atomic():
            discard(user_id, draft.pk)
    except Exception:  # noqa: BLE001
        log.exception("chat_drafts: could not discard a sent draft")


def discard(user_id, draft_id) -> bool:
    """Erase one of the person's own waiting drafts. False when they have no such draft."""
    deleted, _ = ChatDraft.objects.filter(user_id=user_id, pk=draft_id).delete()
    return bool(deleted)


def erase_for_member(user_id, channel_id) -> None:
    """The person's membership of the chat ended."""
    ChatDraft.objects.filter(user_id=user_id, channel_id=channel_id).delete()


def erase_for_team_member(user_id, team_id, *, keep=()) -> None:
    """The person left the team. `keep`: the chats of the team that stay with them."""
    drafts = ChatDraft.objects.filter(user_id=user_id, channel__team_id=team_id)
    drafts.exclude(channel_id__in=keep).delete()


def erase_for_channel(channel_id) -> None:
    """The chat was archived."""
    ChatDraft.objects.filter(channel_id=channel_id).delete()


def erase_for_project(project_id) -> None:
    """The project was archived."""
    ChatDraft.objects.filter(channel__project_id=project_id).delete()


def erase_for_connection(connection_id) -> None:
    """The app was disconnected."""
    ChatDraft.objects.filter(mcp_connection_id=connection_id).delete()


def erase_dead_drafts() -> int:
    """Erase every draft that may no longer be kept; the number erased."""
    standing = ChatDraft.objects.filter(_standing_q(timezone.now())).values("pk")
    deleted, _ = ChatDraft.objects.exclude(pk__in=standing).delete()
    return deleted
