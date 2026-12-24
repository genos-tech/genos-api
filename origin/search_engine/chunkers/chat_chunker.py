"""Chat chunker covering DM, GM, MDM, PM — unified Channel/Message schema.

Sources from the v3 unified messaging tables (`Channel` + `Message`),
which replaced the per-type `DMMessages` / `GMMessages` / `MDMMessages` /
`PMMessages` tables (dropped in migration `0132_drop_legacy_chat_models`).
Chat identity is the UUID pair `Channel.id` (chat_id) / `Message.id`
(message id + thread-root id), NOT the legacy integer ids.

For each chat *thread* (including the main non-thread channel as
thread_id=None), we produce:

  - One `chat_message` chunk per individual message (good for keyword
    search and short queries).
  - One `chat_thread_window` chunk concatenating every message in the
    thread, in order (good for semantic / natural-language search and
    to give RAG enough context).

A top-level message that roots a thread (has replies) is represented
inside its thread (as the `anchor` chunk), not in the main channel —
the two sets are mutually exclusive so a message's text is indexed once.

Preceding-message context: each `chat_message` chunk's `search_text` is
prefixed with the previous N messages from the same channel/thread
(default N=2, via `RAG_CHAT_CONTEXT_WINDOW`). This gives the embedding
lane real conversational context so terse replies like "yes, ship it"
embed near related preceding messages. The `snippet_text` stays focused
on the focal message so the UI doesn't show prior text as the matched
content.

ACL is denormalized per chunk: the chat's allowed user list is copied
into `acl_user_ids` so retrieval-time filtering is a single `terms`
clause. DM/GM/MDM membership comes from `ChannelMember`; PM membership
comes from `ProjectMembers` keyed on the channel's `project_id`.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Iterator, Optional

from django.conf import settings
from django.db.models import Q

from origin.models.chat.unified_models import Channel, ChannelMember, Message
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMembers
from origin.search_engine.acl_dirty import DirtyScopes
from origin.search_engine.chunkers.base import (
    CHAT_TYPE_DM,
    CHAT_TYPE_GM,
    CHAT_TYPE_LABEL,
    CHAT_TYPE_MDM,
    CHAT_TYPE_PM,
    Chunk,
    EntityChunks,
    chat_entity_id,
    iso,
    make_snippet,
    own_chunk_id,
)
from origin.search_engine.models import ThreadSummary
from origin.search_engine.text_extraction import extract_text


def iter_dm_chunks(
    since: Optional[datetime] = None,
    dirty: Optional[DirtyScopes] = None,
    team_id: Optional[str] = None,
) -> Iterator[EntityChunks]:
    yield from _iter_kind_chunks(CHAT_TYPE_DM, "dm", since, dirty, team_id)


def iter_gm_chunks(
    since: Optional[datetime] = None,
    dirty: Optional[DirtyScopes] = None,
    team_id: Optional[str] = None,
) -> Iterator[EntityChunks]:
    yield from _iter_kind_chunks(CHAT_TYPE_GM, "gm", since, dirty, team_id)


def iter_mdm_chunks(
    since: Optional[datetime] = None,
    dirty: Optional[DirtyScopes] = None,
    team_id: Optional[str] = None,
) -> Iterator[EntityChunks]:
    yield from _iter_kind_chunks(CHAT_TYPE_MDM, "mdm", since, dirty, team_id)


def iter_pm_chunks(
    since: Optional[datetime] = None,
    dirty: Optional[DirtyScopes] = None,
    team_id: Optional[str] = None,
) -> Iterator[EntityChunks]:
    yield from _iter_kind_chunks(CHAT_TYPE_PM, "pm", since, dirty, team_id)


def iter_all_chat_chunks(
    since: Optional[datetime] = None,
    dirty: Optional[DirtyScopes] = None,
    team_id: Optional[str] = None,
) -> Iterator[EntityChunks]:
    yield from iter_dm_chunks(since, dirty, team_id)
    yield from iter_gm_chunks(since, dirty, team_id)
    yield from iter_mdm_chunks(since, dirty, team_id)
    yield from iter_pm_chunks(since, dirty, team_id)


# --------------------------------------------------------------------------- #
# Per-kind driver                                                             #
# --------------------------------------------------------------------------- #


def _iter_kind_chunks(
    kind_code: int,
    label: str,
    since: Optional[datetime],
    dirty: Optional[DirtyScopes] = None,
    team_id: Optional[str] = None,
) -> Iterator[EntityChunks]:
    """Yield one EntityChunks per (channel, thread) for a single chat kind.

    With `since`, only what changed is re-emitted (MIP-2383): a channel whose
    readers changed (`dirty`) re-chunks whole (every chunk carries the ACL);
    any other channel with a message updated at/after `since` re-emits only
    its changed threads, and its main timeline only when that can have
    changed (see `_incremental_scope`). Ingestion still dedupes unchanged
    chunks by hash, so a wider emit is always safe, never wrong."""
    channels = Channel.objects.filter(kind=kind_code, is_deleted=False).select_related(
        "project", "team"
    )
    if team_id is not None:
        # One team's pass (MIP-2374): the same chunks a full pass writes for it.
        channels = channels.filter(team_id=team_id)

    if since is not None:
        dirty_channel_ids = set(
            Message.all_rows.filter(channel__kind=kind_code, ts_updated_at__gte=since).values_list(
                "channel_id", flat=True
            )
        )
        dirty_channel_ids |= _chats_changed_for_one_person(kind_code, since)
        if dirty and dirty.acl_channel_ids:
            dirty_channel_ids |= set(
                Channel.objects.filter(kind=kind_code, id__in=dirty.acl_channel_ids).values_list(
                    "id", flat=True
                )
            )
        channels = channels.filter(id__in=dirty_channel_ids)
        acl_ids = {str(i) for i in (dirty.acl_channel_ids if dirty else ())}
        scopes = _incremental_scopes(kind_code, since, acl_ids)
    else:
        scopes = {}

    channel_list = list(channels)
    if not channel_list:
        return
    channel_ids = [c.id for c in channel_list]

    # ACL preload.
    is_pm = kind_code == CHAT_TYPE_PM
    members_by_channel: dict[object, list[str]] = defaultdict(list)
    members_by_project: dict[int, list[str]] = defaultdict(list)
    if is_pm:
        project_ids = [c.project_id for c in channel_list if c.project_id]
        for row in ProjectMembers.objects.filter(project_id__in=project_ids).values(
            "project_id", "attendee_id"
        ):
            if row["attendee_id"] is not None:
                members_by_project[row["project_id"]].append(str(row["attendee_id"]))
    else:
        for row in ChannelMember.objects.filter(
            channel_id__in=channel_ids, is_deleted=False
        ).values("channel_id", "user_id"):
            if row["user_id"] is not None:
                members_by_channel[row["channel_id"]].append(str(row["user_id"]))

    summarized = _load_summarized_threads()
    by_reader = _chats_that_differ_by_reader(kind_code, channel_ids)

    for channel in channel_list:
        if not channel.team_id:
            continue
        if channel.id in by_reader:
            yield from _emit_per_reader(
                channel, label, sorted(members_by_channel.get(channel.id, []))
            )
            continue
        # One channel's messages at a time (MIP-1868): loading every dirty
        # channel up front held all of them in memory at once.
        scope = scopes.get(channel.id)
        if (
            scope is not None
            and Message.objects.filter(channel_id=channel.id, deleted_at__isnull=True).exists()
        ):
            msgs = _load_scope_messages(channel.id, scope)
        else:
            scope = None
            msgs = _load_channel_messages(channel.id)
        if not msgs and scope is None:
            # No live messages left (all soft-deleted): tombstone the main
            # entity so ingestion purges its chunks. Thread entities can't
            # be enumerated without messages — the orphan sweep in
            # `search_engine.purge` reaps those.
            yield EntityChunks(
                entity_type="chat",
                entity_id=chat_entity_id(label, str(channel.id)),
                chunks=[],
            )
            continue
        if is_pm:
            acl_user_ids = members_by_project.get(channel.project_id, [])
            project_id = str(channel.project_id) if channel.project_id else None
        else:
            acl_user_ids = members_by_channel.get(channel.id, [])
            project_id = None

        # An empty ACL would index chunks no user can retrieve (and, if the
        # retrieval-time ACL filter ever treats an empty `terms` list as
        # match-any, could leak the chunk to everyone). Skip the channel —
        # same defensive stance as thread_summary_chunker / note_summary_chunker.
        # Skipping leaves what is already indexed, under its old ACL, so a
        # channel whose last reader just left is tombstoned instead.
        if not acl_user_ids:
            if dirty and str(channel.id) in dirty.acl_channel_ids:
                yield from _tombstone_channel(label, channel, msgs)
            continue

        yield from _emit_channel_chunks(
            channel=channel,
            label=label,
            team_id=str(channel.team_id),
            acl_user_ids=acl_user_ids,
            messages=msgs,
            project_id=project_id,
            sender_names=_load_sender_names({m.sender_id for m in msgs if m.sender_id}),
            summarized=summarized,
            scope=scope,
        )


def _chats_changed_for_one_person(kind_code: int, since: datetime) -> set:
    """The direct messages where what only one person reads changed at or after `since`: that
    moves no `ts_updated_at` (`services/undelivered.py`)."""
    if kind_code != CHAT_TYPE_DM:
        return set()
    from origin.services.undelivered import kept_since_q  # noqa: PLC0415

    return set(
        Message.all_rows.filter(kept_since_q(since), channel__kind=kind_code).values_list(
            "channel_id", flat=True
        )
    )


def _chats_that_differ_by_reader(kind_code: int, channel_ids: list) -> set:
    """The direct messages holding something only its sender reads (`services/undelivered.py`)."""
    if kind_code != CHAT_TYPE_DM:
        return set()
    from origin.services.undelivered import differs_by_reader_q  # noqa: PLC0415

    return set(
        Message.all_rows.filter(differs_by_reader_q(), channel_id__in=channel_ids).values_list(
            "channel_id", flat=True
        )
    )


def _emit_per_reader(channel: Channel, label: str, readers: list[str]) -> Iterator[EntityChunks]:
    """The chat once for each of its people: a chunk carries the words of the messages around it,
    so a shared one would hand one person's to the other. The entities are the usual ones, and
    each chunk is readable by one person and named after them. Always whole, never a `_Scope`."""
    # Every entity of the chat, so that one nobody reads any more loses its chunks.
    everything = _live_messages(Message.all_rows.filter(channel_id=channel.id))
    entities: dict[str, list[Chunk]] = {
        entity.entity_id: [] for entity in _tombstone_channel(label, channel, everything)
    }
    for reader in readers:
        messages = _live_messages(Message.seen_by(reader).filter(channel_id=channel.id))
        for entity in _emit_channel_chunks(
            channel=channel,
            label=label,
            team_id=str(channel.team_id),
            acl_user_ids=[reader],
            messages=messages,
            project_id=None,
            sender_names=_load_sender_names({m.sender_id for m in messages if m.sender_id}),
            # The digest of a thread is made for everyone, so the window chunk stays.
            summarized=set(),
        ):
            for chunk in entity.chunks:
                chunk.chunk_id = own_chunk_id(reader, chunk.chunk_id)
            entities.setdefault(entity.entity_id, []).extend(entity.chunks)
    for entity_id, chunks in entities.items():
        yield EntityChunks(entity_type="chat", entity_id=entity_id, chunks=chunks)


class _Scope:
    """What changed in one channel since `since` (MIP-2383).

    `roots`: thread roots to rebuild. `main`: rebuild the main timeline."""

    __slots__ = ("roots", "main")

    def __init__(self) -> None:
        self.roots: set = set()
        self.main = False


def _incremental_scopes(kind_code: int, since: datetime, acl_channel_ids: set) -> dict:
    """channel id -> `_Scope`, for the channels with changed messages that are not
    ACL-dirty (those re-chunk whole and are left out).

    The main timeline is rebuilt when a top-level message changed (its text, and the
    context of the two plain messages after it), or when a changed reply's thread has
    no live reply older than `since`: then the root may just have gained its first
    reply (it leaves the main timeline) or lost its last (it returns). A thread that
    already had an untouched live reply keeps its root where it was."""
    scopes: dict = {}
    reply_roots: dict = defaultdict(set)
    rows = Message.objects.filter(channel__kind=kind_code, ts_updated_at__gte=since).values_list(
        "channel_id", "id", "is_thread_reply", "thread_root_id"
    )
    for channel_id, msg_id, is_reply, root_id in rows:
        if str(channel_id) in acl_channel_ids:
            continue
        scope = scopes.setdefault(channel_id, _Scope())
        if is_reply and root_id:
            scope.roots.add(root_id)
            reply_roots[channel_id].add(root_id)
        elif not is_reply:
            scope.main = True
            scope.roots.add(msg_id)  # its anchor chunk lives in its thread, if it has one
    for channel_id, roots in reply_roots.items():
        stable = set(
            Message.objects.filter(
                channel_id=channel_id,
                thread_root_id__in=roots,
                is_thread_reply=True,
                deleted_at__isnull=True,
                ts_updated_at__lt=since,
            ).values_list("thread_root_id", flat=True)
        )
        if roots - stable:
            scopes[channel_id].main = True
    return scopes


def _live_thread_roots(channel_id) -> set:
    return set(
        Message.objects.filter(channel_id=channel_id, is_thread_reply=True, deleted_at__isnull=True)
        .exclude(thread_root_id__isnull=True)
        .values_list("thread_root_id", flat=True)
        .distinct()
    )


def _load_scope_messages(channel_id, scope: _Scope) -> list[Message]:
    """The live messages `_emit_channel_chunks` needs for a `_Scope`: the replies of
    the rebuilt threads and their anchors, plus every top-level message when the main
    timeline is rebuilt. Same columns and order as `_load_channel_messages`."""
    cond = Q(thread_root_id__in=scope.roots) | Q(id__in=scope.roots)
    if scope.main:
        cond |= Q(is_thread_reply=False)
    return _live_messages(Message.objects.filter(cond, channel_id=channel_id))


def _load_channel_messages(channel_id) -> list[Message]:
    """A channel's live messages, oldest first by the monotonic seq so the
    context window and thread window read chronologically. Streamed from the
    database in pages instead of one result set; no join, because the chunker
    reads only `sender_id` and `task_id`."""
    return _live_messages(Message.objects.filter(channel_id=channel_id))


def _live_messages(qs) -> list[Message]:
    # A queryset for one reader is loaded in one go: `iterator` would leave their words out.
    rows = (
        qs.filter(deleted_at__isnull=True)
        .only(
            "id",
            "channel_id",
            "seq",
            "body",
            "metadata",
            "sender_id",
            "task_id",
            "thread_root_id",
            "is_thread_reply",
            "ts_sent_at",
            "ts_updated_at",
            "body_text",
            "edited_at",
            "reply_count",
            "undelivered",
        )
        .order_by("seq")
    )
    return list(rows if rows._reader_id else rows.iterator(chunk_size=500))


def _tombstone_channel(label: str, channel: Channel, msgs: list[Message]) -> Iterator[EntityChunks]:
    """Empty entities for a channel's main timeline and every thread, so
    ingestion deletes their chunks. The same entity ids
    `_emit_channel_chunks` would have written."""
    channel_uuid = str(channel.id)
    yield EntityChunks(entity_type="chat", entity_id=chat_entity_id(label, channel_uuid), chunks=[])
    for root_id in {m.thread_root_id for m in msgs if m.is_thread_reply and m.thread_root_id}:
        yield EntityChunks(
            entity_type="chat",
            entity_id=chat_entity_id(label, channel_uuid, str(root_id)),
            chunks=[],
        )


# --------------------------------------------------------------------------- #
# Emission                                                                    #
# --------------------------------------------------------------------------- #


def _emit_channel_chunks(
    *,
    channel: Channel,
    label: str,
    team_id: str,
    acl_user_ids: list[str],
    messages: list[Message],
    project_id: Optional[str],
    sender_names: dict[str, str],
    summarized: set[tuple[str, str, str]],
    scope: Optional[_Scope] = None,
) -> Iterator[EntityChunks]:
    """One EntityChunks per (channel main timeline) + per thread.

    With a `scope` (MIP-2383) `messages` holds only what that scope needs, and only
    the main timeline (if `scope.main`) and the scoped threads are emitted."""
    channel_uuid = str(channel.id)
    chat_title = channel.title or _placeholder_title(label, channel)

    top_level = [m for m in messages if not m.is_thread_reply]
    replies_by_root: dict[object, list[Message]] = defaultdict(list)
    for m in messages:
        if m.is_thread_reply and m.thread_root_id:
            replies_by_root[m.thread_root_id].append(m)
    root_ids = set(replies_by_root.keys())
    top_by_id = {m.id: m for m in top_level}

    # 1) Main channel: top-level messages that do NOT root a thread.
    if scope is None or scope.main:
        # A partial load only holds the scoped threads' replies; the main timeline
        # needs every root that still has a live reply.
        main_roots = root_ids if scope is None else _live_thread_roots(channel.id)
        plain_main = [m for m in top_level if m.id not in main_roots]
        main_entity_id = chat_entity_id(label, channel_uuid)
        main_chunks = _build_message_chunks(
            label=label,
            channel_uuid=channel_uuid,
            thread_id=None,
            team_id=team_id,
            acl_user_ids=acl_user_ids,
            chat_title=chat_title,
            entity_id=main_entity_id,
            messages=plain_main,
            project_id=project_id,
            sender_names=sender_names,
        )
        # Yielded even when empty: an entity whose live messages are all gone
        # (deleted / edited to empty) must reach ingestion as a tombstone so
        # `_delete_stale` purges its previously-indexed chunks. Skipping it
        # here would leave the dead chunks searchable forever.
        yield EntityChunks(entity_type="chat", entity_id=main_entity_id, chunks=main_chunks)

    # A thread that lost its last live reply is no entity any more and is not emitted,
    # as in the full pass: the orphan sweep in `search_engine.purge` reaps its chunks.

    # 2) One entity per thread (rooted at a top-level message).
    for root_id in root_ids:
        anchor = top_by_id.get(root_id)  # None if the root was soft-deleted
        replies = replies_by_root[root_id]
        root_uuid = str(root_id)
        thread_entity_id = chat_entity_id(label, channel_uuid, root_uuid)
        skip_window = (label, channel_uuid, root_uuid) in summarized
        chunks = _build_thread_chunks(
            label=label,
            channel_uuid=channel_uuid,
            root_uuid=root_uuid,
            team_id=team_id,
            acl_user_ids=acl_user_ids,
            chat_title=chat_title,
            entity_id=thread_entity_id,
            anchor=anchor,
            replies=replies,
            project_id=project_id,
            sender_names=sender_names,
            skip_window=skip_window,
        )
        # Same tombstone rule as the main entity above.
        yield EntityChunks(entity_type="chat", entity_id=thread_entity_id, chunks=chunks)


def _build_message_chunks(
    *,
    label: str,
    channel_uuid: str,
    thread_id: Optional[str],
    team_id: str,
    acl_user_ids: list[str],
    chat_title: str,
    entity_id: str,
    messages: list[Message],
    project_id: Optional[str],
    sender_names: dict[str, str],
) -> list[Chunk]:
    out: list[Chunk] = []
    context_size = _context_window_size()
    recent_texts: list[str] = []
    for m in messages:
        text = extract_text(m.body)
        if not text:
            continue
        related = [f"task:{m.task_id}"] if m.task_id else []
        msg_uuid = str(m.id)
        prior = recent_texts[-context_size:] if context_size else []
        sid = str(m.sender_id) if m.sender_id else None
        out.append(
            Chunk(
                chunk_id=f"chat:{label}:{channel_uuid}:msg:{msg_uuid}",
                entity_type="chat",
                entity_id=entity_id,
                chunk_type="chat_message",
                team_id=team_id,
                acl_user_ids=acl_user_ids,
                title=chat_title,
                search_text=_search_text_with_context(text, prior),
                snippet_text=make_snippet(text),
                related_entity_ids=related,
                chat_type=label,
                chat_id=channel_uuid,
                thread_id=thread_id,
                project_id=project_id,
                author_id=sid,
                author_name=sender_names.get(sid) if sid else None,
                chat_message_id=msg_uuid,
                created_at=iso(m.ts_sent_at),
                updated_at=iso(m.ts_updated_at),
            )
        )
        recent_texts.append(text)
    return out


def _is_task_comment_mirror(m: Message) -> bool:
    """A task comment copied into its task's project-chat thread
    (`unified_writer.write_task_comment_as_thread_reply`). The comment is
    indexed from the task already, so indexing the copy too made Spotlight
    show the same text twice, and the chat copy (chunk weight 1.0) ranked
    above the comment itself (0.7). Same marker as `v3_activity`."""
    return m.task_id is not None and (m.metadata or {}).get("taskCommentId") is not None


def _build_thread_chunks(
    *,
    label: str,
    channel_uuid: str,
    root_uuid: str,
    team_id: str,
    acl_user_ids: list[str],
    chat_title: str,
    entity_id: str,
    anchor: Optional[Message],
    replies: list[Message],
    project_id: Optional[str],
    sender_names: dict[str, str],
    skip_window: bool,
) -> list[Chunk]:
    out: list[Chunk] = []
    window_parts: list[str] = []
    related: set[str] = set()
    latest_ts = None
    context_size = _context_window_size()
    recent_texts: list[str] = []
    # Left out of the window and the next replies' context too: either one
    # would still carry the comment's text into this thread's chunks.
    replies = [r for r in replies if not _is_task_comment_mirror(r)]

    if anchor is not None:
        text = extract_text(anchor.body)
        if text:
            window_parts.append(text)
            sid = str(anchor.sender_id) if anchor.sender_id else None
            # The anchor's chat_message_id == the thread root id.
            out.append(
                Chunk(
                    chunk_id=f"chat:{label}:{channel_uuid}:thread:{root_uuid}:anchor:{root_uuid}",
                    entity_type="chat",
                    entity_id=entity_id,
                    chunk_type="chat_message",
                    team_id=team_id,
                    acl_user_ids=acl_user_ids,
                    title=chat_title,
                    search_text=text,
                    snippet_text=make_snippet(text),
                    related_entity_ids=[f"task:{anchor.task_id}"] if anchor.task_id else [],
                    chat_type=label,
                    chat_id=channel_uuid,
                    thread_id=root_uuid,
                    project_id=project_id,
                    author_id=sid,
                    author_name=sender_names.get(sid) if sid else None,
                    chat_message_id=root_uuid,
                    created_at=iso(anchor.ts_sent_at),
                    updated_at=iso(anchor.ts_updated_at),
                )
            )
            if anchor.task_id:
                related.add(f"task:{anchor.task_id}")
            latest_ts = anchor.ts_updated_at
            recent_texts.append(text)

    for r in replies:
        text = extract_text(r.body)
        if not text:
            continue
        window_parts.append(text)
        prior = recent_texts[-context_size:] if context_size else []
        sid = str(r.sender_id) if r.sender_id else None
        reply_uuid = str(r.id)
        out.append(
            Chunk(
                chunk_id=f"chat:{label}:{channel_uuid}:thread:{root_uuid}:msg:{reply_uuid}",
                entity_type="chat",
                entity_id=entity_id,
                chunk_type="chat_message",
                team_id=team_id,
                acl_user_ids=acl_user_ids,
                title=chat_title,
                search_text=_search_text_with_context(text, prior),
                snippet_text=make_snippet(text),
                related_entity_ids=[],
                chat_type=label,
                chat_id=channel_uuid,
                thread_id=root_uuid,
                project_id=project_id,
                author_id=sid,
                author_name=sender_names.get(sid) if sid else None,
                chat_message_id=reply_uuid,
                created_at=iso(r.ts_sent_at),
                updated_at=iso(r.ts_updated_at),
            )
        )
        recent_texts.append(text)
        if r.ts_updated_at and (latest_ts is None or r.ts_updated_at > latest_ts):
            latest_ts = r.ts_updated_at

    # Thread-window chunk: concatenated text for semantic search.
    # Suppressed for threads that already have a `ThreadSummary` row; the
    # LLM abstract supersedes raw concatenation for vector recall.
    if window_parts and not skip_window:
        window_text = "\n".join(window_parts)
        out.append(
            Chunk(
                chunk_id=f"chat:{label}:{channel_uuid}:thread:{root_uuid}:window",
                entity_type="chat",
                entity_id=entity_id,
                chunk_type="chat_thread_window",
                team_id=team_id,
                acl_user_ids=acl_user_ids,
                title=chat_title,
                search_text=window_text,
                snippet_text=make_snippet(window_text),
                related_entity_ids=sorted(related),
                chat_type=label,
                chat_id=channel_uuid,
                thread_id=root_uuid,
                project_id=project_id,
                created_at=iso(anchor.ts_sent_at) if anchor else None,
                updated_at=iso(latest_ts),
            )
        )
    return out


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #


def _placeholder_title(label: str, channel: Channel) -> str:
    """Viewer-agnostic fallback title; `friendly_titles` resolves the real
    DM-partner / GM / MDM / PM name at query time."""
    if label == "pm":
        project = getattr(channel, "project", None)
        if project is not None and project.project_name:
            return project.project_name
        return "Project chat"
    if label == "dm":
        return "Direct message"
    return "Group chat"


def _context_window_size() -> int:
    """How many preceding messages to fold into each chat_message chunk."""
    try:
        return max(0, int(settings.SEARCH_ENGINE.get("RAG_CHAT_CONTEXT_WINDOW", 2)))
    except (ValueError, TypeError):
        return 2


def _search_text_with_context(focal_text: str, prior_texts: list[str]) -> str:
    """Build the `search_text` for a chat_message chunk.

    With context disabled (`RAG_CHAT_CONTEXT_WINDOW=0`) or no prior
    messages (first message in a channel/thread), returns the focal text
    unchanged so the hash-diff in `ingestion.py` stays stable.
    """
    if not prior_texts:
        return focal_text
    prior = "\n".join(prior_texts)
    return f"Previously:\n{prior}\n\nMessage:\n{focal_text}"


def _load_sender_names(sender_ids: set) -> dict[str, str]:
    """Batch-resolve sender_id → display name for the `author_name`
    denormalization. Missing/deleted users fall back to ""."""
    out: dict[str, str] = {}
    clean = [s for s in sender_ids if s]
    if not clean:
        return out
    for u in CustomUser.objects.filter(id__in=clean).values("id", "username"):
        out[str(u["id"])] = u["username"] or ""
    return out


def _load_summarized_threads() -> set[tuple[str, str, str]]:
    """Return {(chat_label, chat_id, thread_id)} (UUID strings) that already
    have a `ThreadSummary` row, so the chunker can skip emitting a
    `chat_thread_window` chunk for them — the indexed abstract
    (entity_type="thread_summary") is strictly better for vector recall."""
    out: set[tuple[str, str, str]] = set()
    for row in ThreadSummary.objects.all().values("chat_type", "chat_id", "thread_id"):
        label = CHAT_TYPE_LABEL.get(row["chat_type"])
        if not label:
            continue
        out.add((label, str(row["chat_id"]), str(row["thread_id"])))
    return out
