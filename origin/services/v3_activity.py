"""Activity-feed producer for the unified messaging schema.

Called from `message_views.MessagesView.post` and
`reaction_views_v3.MessageReactionsView.post` after the underlying row
(Message / MessageReaction) is committed. Writes `Activity` rows for
every user who should see a sidebar entry — direct @-mentions on a new
message, the message sender when someone reacts to it, and the thread
root's sender on a thread reply.

Returned `Activity` rows are picked up by the WS layer
(`socketio_events_v3/message_handlers` and `reaction_handlers`) and
broadcast as `activity.created` to each recipient's `user:{id}` room
so their sidebar updates without a refresh.

## Recipients who are already looking

A conversational activity tells someone about a conversation they are not
in. When they ARE in it — the DM open on screen right now, the message
they would be told about already rendered a few pixels away — the row is
noise, and the feed it lands in is the one place the product uses to say
"here is what you missed". So every conversational producer here drops
recipients whom `services/presence` reports as viewing that message's
surface: plain messages, thread replies, task comments, @-mentions and
reactions alike. Being @-mentioned or reacted to in a chat you are
reading is the same non-event as being messaged in it — you watched it
happen.

The surface is the message's own (`message_surface`), never the
recipient's whereabouts in general, so a mention inside a thread is
suppressed only for someone reading THAT thread — having the channel
open behind the pane still earns the row.

The one @-mention that survives is a system-user one: a task-assignment
card is a bot handing you work, not a conversation, and PM channels write
no plain-message row, so that feed entry is the only durable trace of it.

Suppression is per-recipient, which `Activity` already is — the other
members of the same channel still get their row.
"""

from __future__ import annotations

import logging
import uuid
from typing import Iterable, List, Optional

from django.db.models import Q
from django.utils import timezone

from origin.models.chat.unified_models import (
    Activity,
    ActivityType,
    Channel,
    ChannelKind,
    Message,
)
from origin.models.common.user_models import CustomUser
from origin.services import block_effects, inbox_via
from origin.services.channel_scope import can_read_chat, chat_member_rows

logger = logging.getLogger(__name__)

# Fixed namespace for deterministic surface-activity ids. A surface
# @-mention has no natural unique key (Activity has a uuid4 PK), and
# task/note bodies are edited repeatedly, so a naive create-per-save
# piles up duplicate rows. Deriving the PK from (surface, entity,
# recipient) makes re-mentioning the same user on a re-save collapse to
# the existing row (idempotent), and lets a removed mention be deleted
# by the same key.
_SURFACE_ACTIVITY_NS = uuid.UUID("6f9619ff-8b86-d011-b42d-00cf4fc964ff")

# Legacy chat_type namespace for channel-less mention surfaces. Mirrors
# the frontend `chatListItemForActivity` routing + the legacy
# `activity_views` docstring.
SURFACE_TASK_BODY = 5
SURFACE_PERSONAL_NOTE = 6
SURFACE_TASK_NOTE = 7
SURFACE_CHAT_NOTE = 8
# What the member's own AI app did over MCP (MIP-1432): an `ActivityType.AI_APP` row.
SURFACE_AI_APP = 10

# Channel kinds whose plain (non-mention / non-thread) top-level messages
# produce a per-recipient MESSAGE activity. PM (kind=3) is deliberately
# excluded: a project channel's feed is driven by task cards / mentions /
# comments, and a per-member row on every PM message would be noise (the
# product decision behind the chat-activity feedback round).
_MESSAGE_ACTIVITY_KINDS = (ChannelKind.DM, ChannelKind.GM, ChannelKind.MDM)


def channel_surface(channel_id) -> str:
    """Viewing token for a channel's main timeline.

    These three builders are the backend half of a contract with the
    frontend, which mints the same strings from its notification "active
    surface" (`services/notifications/viewingSurface.ts`). Both sides have
    a test pinning the literal format; change one and the other stops
    matching, which fails open (the row gets written) rather than loudly.
    """
    return f"channel:{channel_id}"


def thread_surface(thread_root_message_id) -> str:
    """Viewing token for an open thread pane, keyed on the thread root."""
    return f"thread:{thread_root_message_id}"


def task_surface(task_id) -> str:
    """Viewing token for an open task preview, whose comment stream is the
    conversation surface for that task."""
    return f"task:{task_id}"


def is_task_comment(message: Message) -> bool:
    """Whether `message` is a task comment, mirrored into the project chat: `metadata
    .taskCommentId` marks the mirror (a task's own card carries `task_id` too, and so may a
    reply typed under it; those are the chat's)."""
    return message.task_id is not None and (message.metadata or {}).get("taskCommentId") is not None


def message_surface(message: Message) -> str:
    """The one surface that shows `message` to a reader.

    Each branch picks the place the message is actually *read*, which is
    not always the channel it is stored in:

      - A task comment is mirrored into the project channel, but people
        read it in the task preview's comment stream (`is_task_comment`;
        a task's own card is read in the channel).
      - A thread reply lives behind a pane, so the channel timeline does
        NOT show it — hence thread before channel, and why someone
        reading the main timeline still hears about replies.

    Kept single-valued to agree exactly with the surface each fan-out
    producer already picks for the same message. If a mention were judged
    against a wider set than the thread-reply fan-out that follows it,
    suppressing the mention would just re-file the recipient under the
    other type — a moved row, not a silenced one.
    """
    if is_task_comment(message):
        return task_surface(message.task_id)
    if message.thread_root_id:
        return thread_surface(message.thread_root_id)
    if message.channel_id:
        return channel_surface(message.channel_id)
    return ""


def _drop_deleted_accounts(recipient_ids: Iterable[str]) -> List[str]:
    """`recipient_ids` minus accounts that are deleted (MIP-1542).

    A deleted account is anonymised, not removed: it is still a channel member, still the
    sender of its old messages and still the assignee of its tasks, so every fan-out below
    would otherwise write a fresh feed row for it, with a preview of the message, after
    `account_deletion` removed the feed. Its feed is gone for good, so nothing is written.
    """
    ids = [str(uid) for uid in recipient_ids]
    if not ids:
        return ids
    gone = {
        str(uid)
        for uid in CustomUser.objects.filter(id__in=ids, is_deleted=True).values_list(
            "id", flat=True
        )
    }
    return [uid for uid in ids if uid not in gone] if gone else ids


def _tellable(recipient_ids: Iterable[str], actor: Optional[CustomUser]) -> List[str]:
    """Who of `recipient_ids` is told what `actor` did: not a deleted account, and not a person
    who blocks `actor` (`block_effects`). Every producer here asks this before it writes a row,
    and push, email and the digest all start from the rows."""
    return block_effects.without_blockers(
        _drop_deleted_accounts(recipient_ids), getattr(actor, "id", None)
    )


def _drop_active_viewers(recipient_ids: Iterable[str], surface: str, *, kind: str) -> List[str]:
    """`recipient_ids` minus whoever is looking at `surface` right now."""
    from origin.services import presence

    ids = list(recipient_ids)
    if not ids or not surface:
        return ids
    viewers = presence.viewers_of(surface, ids)
    if not viewers:
        return ids
    logger.info(
        "[v3_activity] %s: skipped %s of %s recipient(s) viewing %s",
        kind,
        len(viewers),
        len(ids),
        surface,
    )
    return [uid for uid in ids if uid not in viewers]


def surface_activity_id(*, surface_type: int, entity_key: str, recipient_id: str) -> uuid.UUID:
    """Deterministic Activity PK for a surface @-mention so re-saves are
    idempotent and removed mentions can be deleted by key."""
    return uuid.uuid5(_SURFACE_ACTIVITY_NS, f"{surface_type}:{entity_key}:{recipient_id}")


def _backfill_task_routing_meta(meta: dict) -> None:
    """Fill the task routing fields the emit path couldn't compute from the
    task FK alone, mutating `meta` in place. Shared by every surface
    producer (mention + comment) so the deep-link + chip resolve the same
    way regardless of which one wrote the row.

    Guarded on `taskId`, so the task-less note surfaces (personal=6 /
    chat=8) are untouched; task body (5) and task note (7) get it.
      - `displayId` ("<code>-<n>", e.g. "PRG-123"): the note/comment save
        knows the task, not its project code, so the chip would otherwise
        show the bare "#<task_id>" fallback.
      - `projectId`: a comment on the TASK BODY only knows its task id (that
        editor has no project in scope), but the task-body deep-link needs
        the project id. Fill it from the task's project FK when absent.
    Both are skipped when the caller already supplied them.
    """
    surface_task_id = meta.get("taskId")
    if surface_task_id and not (meta.get("displayId") and meta.get("projectId")):
        from origin.models.task.task_models import TaskMaster

        task = TaskMaster.objects.select_related("project").filter(task_id=surface_task_id).first()
        if task is not None:
            if not meta.get("displayId"):
                meta["displayId"] = task.display_id
            if not meta.get("projectId") and task.project_id is not None:
                meta["projectId"] = task.project_id


#: In the `meta` of a row, or the `metadata` of a task's card, that nothing announces
#: (`webpush_dispatch.no_push`). The open app hears of every one live, and would show a message for
#: it (MIP-4152).
QUIET = "quiet"


def with_quiet(meta: dict | None) -> dict:
    """`meta` of a row or a message, marked when it is written inside `no_push`."""
    # Lazy: the push stack imports the activity helpers.
    from origin.services.webpush_dispatch import is_quiet  # noqa: PLC0415

    return {**(meta or {}), QUIET: True} if is_quiet() else meta or {}


def _row_meta(meta: dict) -> dict:
    """`meta` with how the write in progress was made: through a connected app, and quietly."""
    return inbox_via.stamped(with_quiet(meta))


def _client_meta(meta: dict | None) -> dict:
    """`meta` from a client, without what only the server may say."""
    return {k: v for k, v in inbox_via.without_via(meta or {}).items() if k != QUIET}


def _delete_removed_mentions(*, team_id, actor, ids) -> None:
    """Delete the surface MENTION rows among `ids` that `actor` may take back (MIP-2685).

    The ids are guessable (a uuid5 of surface, entity key and recipient), so the id alone proves
    nothing. A row goes only when it belongs to `team_id` and the actor can open the task / note
    the STORED row is about (the feed's own rule): the request's `meta` is the caller's words.
    Anyone who can open the surface may clear it, so a second editor's removal still works.
    """
    # Imported here: `activity_surface_access` imports this module's surface constants.
    from origin.services.activity_surface_access import unreadable_surface_activity_ids

    rows = list(
        Activity.objects.filter(
            id__in=ids, team_id=team_id, activity_type=ActivityType.MENTION
        ).values_list("id", "surface_type", "meta")
    )
    if not rows:
        return
    unreadable = unreadable_surface_activity_ids(actor.id if actor is not None else None, rows)
    Activity.objects.filter(id__in=[i for i, _, _ in rows if i not in unreadable]).delete()


# When a row's first line was last rewritten, in epoch seconds: the feed re-serves such a row to
# a client that synced before then (a row has no update time of its own).
LINE_EDITED_TS = "lineEditedTs"


def _surface_comment_rows(
    *,
    team_id,
    surface_type: int,
    object_id: int,
    comment_ids: Iterable[str],
    author_id=None,
) -> List[Activity]:
    """The rows that announced `comment_ids` on one task body or note: the participant rows and
    the comment's mention rows. `author_id` keeps it to the comments that person wrote.

    A row does not store its comment's id, but its primary key is derived from it, so each row
    of the object is matched against the keys its recipient could have for those comments."""
    name = "taskId" if surface_type == SURFACE_TASK_BODY else "noteId"
    rows = Activity.objects.filter(
        Q(**{f"meta__{name}": object_id}) | Q(**{f"meta__{name}": str(object_id)}),
        team_id=team_id,
        surface_type=surface_type,
    )
    if author_id is not None:
        rows = rows.filter(actor_id=author_id)
    keys = [
        f"{kind}:{comment_id}"
        for comment_id in set(comment_ids)
        for kind in ("comment", "comment-participant")
    ]
    ids_of: dict = {}
    found = []
    for row in rows.only("id", "recipient_id", "meta"):
        if row.recipient_id not in ids_of:
            ids_of[row.recipient_id] = {
                surface_activity_id(
                    surface_type=surface_type,
                    entity_key=key,
                    recipient_id=str(row.recipient_id),
                )
                for key in keys
            }
        if row.id in ids_of[row.recipient_id]:
            found.append(row)
    return found


def delete_surface_comment_activities(
    *,
    team_id,
    surface_type: int,
    object_id: int,
    comment_ids: Iterable[str],
    author_id=None,
) -> int:
    """Delete the rows that announced `comment_ids` (`_surface_comment_rows`): they hold the
    comment's first line. Returns how many rows went."""
    gone = [
        row.id
        for row in _surface_comment_rows(
            team_id=team_id,
            surface_type=surface_type,
            object_id=object_id,
            comment_ids=comment_ids,
            author_id=author_id,
        )
    ]
    if gone:
        Activity.objects.filter(id__in=gone).delete()
    return len(gone)


def rewrite_surface_comment_line(
    *,
    team_id,
    surface_type: int,
    object_id: int,
    comment_id: str,
    author_id,
    line: str,
) -> int:
    """Set the first line on the rows that announced a comment `author_id` wrote. Nothing is
    created, pushed or marked unread. Returns how many rows changed."""
    changed = []
    for row in _surface_comment_rows(
        team_id=team_id,
        surface_type=surface_type,
        object_id=object_id,
        comment_ids=(comment_id,),
        author_id=author_id,
    ):
        if row.meta.get("firstLineContent") == line:
            continue
        row.meta = {**row.meta, "firstLineContent": line}
        changed.append(row)
    if changed:
        # Stamped next to the write: a sync that started before it asks again from earlier.
        stamp = timezone.now().timestamp()
        for row in changed:
            row.meta[LINE_EDITED_TS] = stamp
        Activity.objects.bulk_update(changed, ["meta"])
    return len(changed)


def create_surface_mention_activities(
    *,
    team_id,
    actor: Optional[CustomUser],
    surface_type: int,
    entity_key: str,
    newly_mentioned_user_ids: Iterable[str],
    removed_user_ids: Iterable[str] = (),
    meta: Optional[dict] = None,
) -> List[Activity]:
    """Create / delete channel-less surface MENTION activities (task body
    + the three note types). Delta-driven so repeated body edits don't
    pile up rows: `newly_mentioned_user_ids` get a row,
    `removed_user_ids` have theirs deleted (`_delete_removed_mentions`
    says which rows the actor may delete).

    Unlike `create_mention_activities`, this does NOT skip the actor —
    tagging yourself in a task body / note is a deliberate reminder, and
    is exactly what the user reported wanting.

    Recipient ids arrive from a JSON column with no FK, so they're
    validated against active team membership before insert (an
    `Activity.recipient` FK violation would otherwise 500 the whole
    request — `bulk_create(ignore_conflicts=True)` suppresses only
    UNIQUE, not FK, violations).
    """
    from origin.models.common.team_models import TeamMembers

    # A client's `meta` (REST, or the sockets handlers that proxy it) never carries a `via`: it
    # would draw an official app's icon on something a person typed (MIP-1573). The one stamped
    # here is the write's own source, when a connected app made it (an agent tool run over MCP).
    meta = _row_meta(_client_meta(meta))

    # Backfill task routing fields the emit path couldn't compute from the
    # task FK alone — resolved at the single convergence point for every
    # surface producer.
    _backfill_task_routing_meta(meta)

    removed = [str(u) for u in removed_user_ids if u]
    if removed:
        del_ids = [
            surface_activity_id(surface_type=surface_type, entity_key=entity_key, recipient_id=r)
            for r in removed
        ]
        _delete_removed_mentions(team_id=team_id, actor=actor, ids=del_ids)

    targets = [str(u) for u in newly_mentioned_user_ids if u]
    if not targets:
        return []
    valid = {
        str(uid)
        for uid in TeamMembers.objects.filter(
            team_id=team_id, attendee_id__in=targets, is_deleted=False
        ).values_list("attendee_id", flat=True)
    }
    valid = set(block_effects.without_blockers(valid, getattr(actor, "id", None)))
    rows = [
        Activity(
            id=surface_activity_id(
                surface_type=surface_type, entity_key=entity_key, recipient_id=uid
            ),
            team_id=team_id,
            recipient_id=uid,
            actor=actor,
            activity_type=ActivityType.MENTION,
            channel=None,
            message=None,
            surface_type=surface_type,
            meta=meta,
        )
        for uid in targets
        if uid in valid
    ]
    if not rows:
        return []
    # Which deterministic PKs already exist? `ignore_conflicts=True` makes
    # bulk_create silently skip them, but it can't tell the caller which
    # rows were genuinely inserted vs collapsed onto an existing row. A
    # task/note body is re-saved repeatedly, so without this distinction
    # every save would re-broadcast + re-PUSH an unchanged mention. We
    # diff against the pre-existing ids and return ONLY the new rows, so
    # callers (WS broadcast + web push) act on first-mention only.
    existing_ids = set(
        Activity.objects.filter(id__in=[r.id for r in rows]).values_list("id", flat=True)
    )
    # `ignore_conflicts=True`: a re-save re-mentioning the same user
    # collapses onto the existing deterministic PK rather than raising.
    Activity.objects.bulk_create(rows, ignore_conflicts=True)
    new_rows = [r for r in rows if r.id not in existing_ids]
    logger.info(
        "[v3_activity] surface mentions: surface=%s entity=%s new=%s existing=%s removed=%s",
        surface_type,
        entity_key,
        len(new_rows),
        len(existing_ids),
        len(removed),
    )
    return new_rows


def _task_stakeholders(task_id) -> set:
    """The task's holders (assignee, reporter, collaborators, and for a milestone all of its
    assignees: `task_holder_ids`, MIP-3054) who can open it — who to tell about a comment left
    on the task BODY (surface 5) even without an @-mention. Anyone who cannot open the task is
    not told: a collaborator (MIP-1567), or an assignee who left the team (MIP-1592).

    Prior *task-comment* senders (the separate legacy task-comment feature)
    are intentionally NOT included: a BlockNote inline comment's own prior
    authors live in the collab Yjs doc, invisible to Django, so the durable
    server-side stakeholder set for a task is its holders — "the task's assigned user plus
    stakeholders", exactly the report's ask.
    """
    from origin.services.task_collaborators import task_holder_ids, task_readers_among

    if task_id is None:
        return set()
    # Only those who can open the task (MIP-1567): the assignee too, since one who has left the
    # team no longer can (MIP-1592). The reporter passes by the same rule.
    return task_readers_among(task_id, task_holder_ids(task_id))


def _note_grant_user_ids(note_type: int, note_id) -> set:
    """Explicit per-note permission grantees (NotePermissionMaster). Shared
    tail for task-note (note_type=2) and chat-note (note_type=3) recipient
    resolution — a note shared with someone via the note-sharing dialog is a
    stakeholder in comments left on it."""
    from origin.models.note.common_note_models import NotePermissionMaster

    return {
        str(uid)
        for uid in NotePermissionMaster.objects.filter(
            note_type=note_type, note_id=note_id
        ).values_list("user_id", flat=True)
        if uid is not None
    }


def _comment_recipients(surface_type: int, meta: dict) -> set:
    """Owner + stakeholders to notify about a comment on a surface, resolved
    ENTIRELY server-side from the authoritative id on the row.

    For task/chat notes (surfaces 7/8) the routing FKs (`project_id`,
    `channel_id`) that decide who can reach the note live on the note row
    itself — so we resolve them from `noteId` alone and never trust the
    frontend-forwarded `taskId`/`projectId`/`chatId`, which are only carried
    for the deep-link. That is both cleaner (one source of truth) and safer
    (a client can't redirect a comment's fan-out to an arbitrary project).

      - 5 task body   -> task assignee + collaborators
      - 6 personal    -> note owner + explicit grants + its team folder's readers
      - 7 task note   -> its project's members + explicit grants
      - 8 chat note   -> the people who can read it: explicit grants (the owner
                         holds one) + its chat's readers (`chat_acl_user_ids`)
    """
    from origin.views.utils.mention_membership import (
        _grantees_of_personal_note,
        _members_of_project,
    )

    meta = meta or {}

    if surface_type == SURFACE_TASK_BODY:
        return _task_stakeholders(meta.get("taskId"))

    note_id = meta.get("noteId")
    if note_id is None:
        return set()

    if surface_type == SURFACE_PERSONAL_NOTE:
        # owner + explicit grants, plus the readers of the TEAM folder the note is filed in
        # (MIP-1523): the comment gate honours the folder's role (`get_effective_role`), so the
        # fan-out must reach the people that role lets open it. A personal folder or none adds
        # nobody: there the note has no implicit access path.
        from origin.views.utils.note_folder_role import (
            effective_folder_id,
            team_folder_reader_user_ids,
        )

        folder_id = effective_folder_id(note_id)
        return _grantees_of_personal_note(note_id) | team_folder_reader_user_ids(folder_id)

    if surface_type == SURFACE_TASK_NOTE:
        from origin.models.note.task_note_models import TaskNoteMaster

        row = TaskNoteMaster.objects.filter(note_id=note_id).values("project_id").first()
        if row is None:
            return set()
        # No author exception (MIP-1511): an author who left the project is not told of comments
        # on a note they can no longer open. One who is still a member is in the project's set.
        out: set = set()
        out |= _members_of_project(row["project_id"])
        out |= _note_grant_user_ids(2, note_id)
        return out

    if surface_type == SURFACE_CHAT_NOTE:
        from origin.models.note.chat_note_models import ChatNoteMaster
        from origin.search_engine.agent.acl import chat_acl_user_ids
        from origin.services.channel_scope import left_the_notes_team

        row = (
            ChatNoteMaster.objects.filter(note_id=note_id)
            .values("channel_id", "chat_type", "team_id")
            .first()
        )
        if row is None:
            return set()
        # The note's readers: explicit grants (the owner's own row is among them) plus the
        # people its chat opens it to, by the ONE chat-note rule in its set form (MIP-1484):
        # a live channel of the kind the note was filed under, a project chat read by the
        # project's people, any other by its live members. A stray row or a deleted channel
        # opens nothing, so it notifies no one.
        out = _note_grant_user_ids(3, note_id)
        if row["channel_id"] is not None:
            readers = chat_acl_user_ids(row["chat_type"], row["channel_id"])
            out |= readers - left_the_notes_team(row["team_id"], row["chat_type"], readers)
        return out

    return set()


def create_surface_comment_activities(
    *,
    team_id,
    actor: Optional[CustomUser],
    surface_type: int,
    entity_key: str,
    meta: Optional[dict] = None,
    mentioned_user_ids: Iterable[str] = (),
) -> List[Activity]:
    """Notify a surface's owner + stakeholders that a comment was left on it,
    even when the comment @-mentions no one — the general-comment fan-out the
    report asked for (the note owner / task assignee + stakeholders must hear
    about a comment the same way they'd hear about a mention).

    The twin of `create_surface_mention_activities`, with three differences:

      - **Recipients are resolved server-side** from the authoritative id on
        the surface (`_comment_recipients`) rather than passed in — a comment
        has no explicit target list the way a mention does.
      - **`activity_type = THREAD_REPLY`**, not MENTION: this is "someone
        commented", and THREAD_REPLY is the type the FE feed + notification
        router already render for comment-shaped events (a bespoke type
        wouldn't surface today — see `create_self_assign_activity`). It rides
        the host `surface_type` + `meta.isComment` so the FE routes it to the
        note/task it was left on and reads "commented", not "replied".
      - **@-mentioned users are excluded**: they receive the more-specific
        MENTION row from `create_surface_mention_activities`, so a
        participant row for them would double-notify (the same "mention beats
        the plain fan-out" rule the task-comment and thread-reply producers
        apply).

    Idempotent on a distinct per-comment `entity_key`
    (`comment-participant:{id}`), so the deterministic PK never collides with
    the mention producer's `comment:{id}` for the same comment, and a retried
    emit collapses onto the existing row instead of duplicating.
    """
    from origin.models.common.team_models import TeamMembers

    # Never a client's `via` (MIP-1573); no stamp either: this producer is only the client's
    # forward of a person's own comment, never a connected app's write.
    meta = _client_meta(meta)
    # Tags the row for the "commented" FE render + the comment push wording,
    # and (with surface_type) routes it to the host note/task. Rides the host
    # surface exactly like a comment mention.
    meta["isComment"] = True
    meta["isCommentParticipant"] = True
    _backfill_task_routing_meta(meta)

    actor_id = str(actor.id) if actor is not None else None
    mentioned = {str(u) for u in (mentioned_user_ids or []) if u}

    recipients = _comment_recipients(surface_type, meta)
    if actor_id:
        recipients.discard(actor_id)
    recipients -= mentioned
    if not recipients:
        return []

    # Recipient ids come from membership/permission tables with no FK to
    # Activity.recipient, and a since-removed member would 500 the insert —
    # validate against active team membership first (bulk_create's
    # ignore_conflicts suppresses only UNIQUE, not FK, violations).
    valid = {
        str(uid)
        for uid in TeamMembers.objects.filter(
            team_id=team_id, attendee_id__in=list(recipients), is_deleted=False
        ).values_list("attendee_id", flat=True)
    }
    targets = block_effects.without_blockers((uid for uid in recipients if uid in valid), actor_id)
    if not targets:
        return []

    rows = [
        Activity(
            id=surface_activity_id(
                surface_type=surface_type, entity_key=entity_key, recipient_id=uid
            ),
            team_id=team_id,
            recipient_id=uid,
            actor=actor,
            activity_type=ActivityType.THREAD_REPLY,
            channel=None,
            message=None,
            surface_type=surface_type,
            meta=meta,
        )
        for uid in targets
    ]
    # Return only genuinely-new rows so a retried emit (same comment_id)
    # doesn't re-broadcast / re-push — same idempotency the mention producer
    # relies on.
    existing_ids = set(
        Activity.objects.filter(id__in=[r.id for r in rows]).values_list("id", flat=True)
    )
    Activity.objects.bulk_create(rows, ignore_conflicts=True)
    new_rows = [r for r in rows if r.id not in existing_ids]
    logger.info(
        "[v3_activity] surface comment participants: surface=%s entity=%s new=%s existing=%s",
        surface_type,
        entity_key,
        len(new_rows),
        len(existing_ids),
    )
    return new_rows


def create_task_closed_activities(
    *,
    task,
    actor: Optional[CustomUser],
    closing_activity_id,
    recipient_ids: Iterable[str],
    by_pr_merge: bool = False,
) -> List[Activity]:
    """Tell `recipient_ids` that `task` was closed (MIP-3057).

    A channel-less row on the task-body surface (5), the way a comment on the task is told
    (`create_surface_comment_activities`), and for the same reasons: it needs no card in the
    project chat (a sub-task, or a task that predates cards, has none), it does not depend on
    the recipient being a member of that chat, and the app already routes a surface-5 row to the
    task. `THREAD_REPLY` is the type the feed renders for such a row (a bespoke type would not
    surface); `meta.taskClosed` is what tells the feed to read "closed" and the push to say so.
    It is NOT a mention: it must not be counted as one, so nobody is "mentioned" by a close.

    Who is told is decided by the caller (`task_closed_notice.closed_audience`: the read rule).
    Left out here, as in every producer: the person who closed it, and a recipient who is not an
    active member of the team (a row for them would break the foreign key).

    Idempotent on the closing status row: a retried emit collapses onto the same row, while a
    task that is reopened and closed again has a new status row, so it is new news.
    Returns only the rows this call made, so a retry never pushes twice.
    """
    from origin.models.common.team_models import TeamMembers

    actor_id = str(actor.id) if actor is not None else None
    recipients = {str(u) for u in recipient_ids if u}
    if actor_id:
        recipients.discard(actor_id)
    if not recipients:
        return []
    valid = {
        str(uid)
        for uid in TeamMembers.objects.filter(
            team_id=task.team_id, attendee_id__in=list(recipients), is_deleted=False
        ).values_list("attendee_id", flat=True)
    }
    targets = block_effects.without_blockers((uid for uid in recipients if uid in valid), actor_id)
    if not targets:
        return []

    meta: dict = {
        "taskClosed": True,
        "taskId": task.task_id,
        "projectId": task.project_id,
        "displayId": task.display_id,
        "firstLineContent": task.title,
    }
    if by_pr_merge:
        meta["closedByPrMerge"] = True
    # A close made through a connected AI app says so, as every write that app makes does.
    meta = _row_meta(meta)

    entity_key = f"task-closed:{task.task_id}:{closing_activity_id}"
    rows = [
        Activity(
            id=surface_activity_id(
                surface_type=SURFACE_TASK_BODY, entity_key=entity_key, recipient_id=uid
            ),
            team_id=task.team_id,
            recipient_id=uid,
            actor=actor,
            activity_type=ActivityType.THREAD_REPLY,
            channel=None,
            message=None,
            surface_type=SURFACE_TASK_BODY,
            meta=meta,
        )
        for uid in targets
    ]
    existing_ids = set(
        Activity.objects.filter(id__in=[r.id for r in rows]).values_list("id", flat=True)
    )
    Activity.objects.bulk_create(rows, ignore_conflicts=True)
    new_rows = [r for r in rows if r.id not in existing_ids]
    logger.info(
        "[v3_activity] task closed: task=%s new=%s existing=%s",
        task.task_id,
        len(new_rows),
        len(existing_ids),
    )
    return new_rows


def _team_id_for_channel(channel: Channel):
    """`Activity.team` mirrors the channel's team. Cheap accessor that
    works whether `channel` was prefetched via select_related or not."""
    return channel.team_id


def create_mention_activities(
    *,
    message: Message,
    mentioned_user_ids: Iterable[str],
    actor: CustomUser,
    skip_actor: bool = True,
) -> List[Activity]:
    """One `Activity(type=MENTION)` per directly @-mentioned user.

    Skips:
      - the actor themselves when `skip_actor` (the default — mentioning
        yourself in a normal chat message doesn't ping). Task-comment
        mentions pass `skip_actor=False` so tagging yourself in a comment
        still produces a feed entry (consistent with the task-body / note
        surfaces, and verifiable in a single-account demo).
      - empty / falsy ids
      - users that don't exist (silent skip — the mention row was already
        rejected at the MessageMention.bulk_create boundary if the id
        wasn't valid).
      - anyone reading the surface the mention was written on: they saw it
        arrive (module docstring).

    Callers that treat "was mentioned" as beating another activity type
    must key that on the ids they PASSED IN, not on the rows returned —
    otherwise a mention suppressed here reappears as a thread-reply row.
    """
    actor_id = str(actor.id)
    targets = [
        str(uid) for uid in mentioned_user_ids if uid and (not skip_actor or str(uid) != actor_id)
    ]
    targets = _tellable(targets, actor)
    if not targets:
        return []
    # A bot @-mention is an assignment, not a conversation — see the
    # module docstring. Same guard `create_message_activities` uses to keep
    # task-create / status cards out of the plain-message fan-out.
    if not getattr(message.sender, "is_system_user", False):
        targets = _drop_active_viewers(targets, message_surface(message), kind="mention")
        if not targets:
            return []
    channel = message.channel
    # The connected app that made this write, if one did (MIP-1573): its kind and family only.
    meta = _row_meta({})
    rows = [
        Activity(
            team_id=_team_id_for_channel(channel),
            recipient_id=uid,
            actor=actor,
            activity_type=ActivityType.MENTION,
            channel=channel,
            message=message,
            meta=dict(meta),
        )
        for uid in targets
    ]
    Activity.objects.bulk_create(rows)
    return rows


def create_self_assign_activity(*, message: Message, actor: CustomUser) -> List[Activity]:
    """Surface a self-assigned task as a MENTION activity.

    A task-create posts a task-card header `Message` whose body
    @-mentions the assignee. `create_mention_activities` skips the actor,
    so assigning a task to *yourself* produced no sidebar entry at all —
    the user reported exactly this. Assigning the task to someone else is
    already covered by the normal mention fan-out, so this only fires the
    self case (assignee == actor) to avoid a duplicate row.

    Scoped to the top-level task-card message (`task_id` set,
    `is_thread_reply` false) so task comments don't re-trigger it. Uses
    `ActivityType.MENTION` rather than `TASK_ASSIGN` because the legacy
    activity feed + notification router only render mention/reaction/
    thread-reply types — a `TASK_ASSIGN` row wouldn't surface today.
    """
    if message.is_thread_reply or message.task_id is None:
        return []
    from origin.models.task.task_models import TaskMaster

    assignee_id = (
        TaskMaster.objects.filter(task_id=message.task_id)
        .values_list("assignee_id", flat=True)
        .first()
    )
    if assignee_id is None or str(assignee_id) != str(actor.id):
        return []
    channel = message.channel
    row = Activity.objects.create(
        team_id=_team_id_for_channel(channel),
        recipient_id=str(assignee_id),
        actor=actor,
        activity_type=ActivityType.MENTION,
        channel=channel,
        message=message,
        meta={"taskAssign": True},
    )
    logger.info(
        "[v3_activity] self-assign mention created: id=%s recipient=%s task=%s",
        row.id,
        assignee_id,
        message.task_id,
    )
    return [row]


def create_task_assign_activity(
    *, message: Message, recipient_id, actor: CustomUser, extra: dict | None = None
) -> List[Activity]:
    """Tell `recipient_id` that `actor` assigned them an EXISTING task (MIP-1461).

    The same row `create_self_assign_activity` writes for a task made for yourself: an
    `ActivityType.MENTION` on the task's card `Message`, flagged `taskAssign` (the legacy
    feed renders mention rows, and the unread digest already reads this flag as "assigned").
    At creation the card's own `@`-mention does this; a later reassignment has no new card,
    so this is that mention.

    Skips, as every mention does:
      - assigning yourself (you know);
      - someone who is not a member of the card's channel (they could not open it);
      - someone reading the card's surface right now, unless a bot posted the card.

    Scoped to the top-level task card (`task_id` set, not a thread reply).
    """
    if message.is_thread_reply or message.task_id is None:
        return []
    recipient_id = str(recipient_id)
    if recipient_id == str(actor.id):
        return []
    channel = message.channel
    # Whoever the chat's own rule says may read it, in its team: a project chat is the project's
    # people (a stray channel-member row is not told, MIP-1495), and a deleted chat is nobody's
    # (MIP-1513).
    if not can_read_chat(channel, _team_id_for_channel(channel), recipient_id):
        return []
    if not _tellable([recipient_id], actor):
        return []
    if not getattr(message.sender, "is_system_user", False):
        if not _drop_active_viewers([recipient_id], message_surface(message), kind="mention"):
            return []
    row = Activity.objects.create(
        team_id=_team_id_for_channel(channel),
        recipient_id=recipient_id,
        actor=actor,
        activity_type=ActivityType.MENTION,
        channel=channel,
        message=message,
        meta=_row_meta({"taskAssign": True, **(extra or {})}),
    )
    logger.info(
        "[v3_activity] task-assign mention created: id=%s recipient=%s task=%s",
        row.id,
        recipient_id,
        message.task_id,
    )
    return [row]


def thread_participant_ids(*, reply: Message, parent: Message, actor: CustomUser) -> set[str]:
    """Who a reply is "for": the people `create_thread_reply_activity` tells, before anyone is
    left out for being mentioned or for reading the thread. Also used by the send path to keep
    them out of the plain-message notification of a reply also sent to the chat (MIP-2486)."""
    root_id = reply.thread_root_id or parent.id
    actor_id = str(actor.id)
    channel = reply.channel
    # DM / MDM: notify every non-actor channel member, regardless of whether
    # they have sent a message in the thread yet.  The participant-tracking
    # approach (sender-based lookup below) silently produces an empty set when
    # the actor is also the only prior sender — e.g. User A sends a DM, then
    # User A replies to their own message before User B has written anything.
    # In a two-person DM that means nobody is notified.  Using the member list
    # directly is both correct (the other party must always be told) and cheap
    # (DM/MDM channels are small).
    if channel.kind in (ChannelKind.DM, ChannelKind.MDM):
        member_ids = (
            chat_member_rows(channel).exclude(user_id=actor_id).values_list("user_id", flat=True)
        )
        return {str(uid) for uid in member_ids}
    # Whoever has written in the thread and is on the chat's roster. The holders added below are
    # judged by the task's rule instead: they may open the task without being on the project.
    participant_ids = (
        Message.objects.filter(Q(id=root_id) | Q(thread_root_id=root_id))
        .filter(sender_id__in=chat_member_rows(channel).values("user_id"))
        .values_list("sender_id", flat=True)
        .distinct()
    )
    participants = {str(s) for s in participant_ids}
    # A reply under a task's card in the project chat is a comment on that task: the people
    # who hold the task are told as they are of a task comment, not only whoever happens to
    # have written in the thread (MIP-3054). The card's sender is whoever CREATED the task, so
    # a reporter who is someone else, or an assignee who never replied, was told of nothing.
    # Holders outside the chat are told under the card of a live task of the chat's own project:
    # their rows are the ones the feed, the push and the email link to the task
    # (`activity_minimal_card.CARD_REPLY_Q`). Under another card (one that stayed behind when its
    # task moved) only the holders who read the chat are told.
    if channel.kind == ChannelKind.PM:
        task_id, project_id = Message.objects.filter(
            id=root_id, task__is_deleted=False
        ).values_list("task_id", "task__project_id").first() or (None, None)
        holders = _task_stakeholders(task_id)
        if holders and project_id != channel.project_id:
            readers = chat_member_rows(channel).filter(user_id__in=holders)
            holders = {str(u) for u in readers.values_list("user_id", flat=True)}
        participants |= holders
    participants.discard(actor_id)
    return participants


def create_thread_reply_activity(
    *,
    reply: Message,
    parent: Optional[Message],
    actor: CustomUser,
    exclude_recipient_ids: Iterable[str] = (),
) -> List[Activity]:
    """`Activity(type=THREAD_REPLY)` for every prior participant of the
    thread when a user posts a reply — the thread root's author plus
    everyone who already replied (a "thread participant" fan-out, matching
    the task-comment participant fan-out). Previously only the immediate
    parent's author was notified, so earlier repliers were silently
    dropped from their own threads.

    Recipients = distinct senders of the thread root + all its replies who
    are on the chat's roster (`thread_participant_ids`, which also adds the
    holders of the task under a task card), minus the actor (no self-ping)
    and `exclude_recipient_ids`. The exclude set is how the caller enforces
    "mention beats reply": a thread reply that also @-mentions a
    participant produces a MENTION activity for them, so they're excluded
    here to avoid a duplicate THREAD_REPLY row in the same feed (the
    user-reported double-activity on thread mentions). Mirrors the
    already-@mentioned exclusion the plain-message push and the
    task-comment participant fan-out already apply.

    Returns `[]` when `parent` is null or the actor is the only
    remaining participant.
    """
    if parent is None:
        logger.info("[v3_activity] thread_reply skipped: parent is None")
        return []
    # The reply is already persisted with `thread_root` set; fall back to
    # the parent id for a direct reply to a top-level message.
    root_id = reply.thread_root_id or parent.id
    excluded = {str(u) for u in exclude_recipient_ids if u}
    channel = reply.channel

    recipients = thread_participant_ids(reply=reply, parent=parent, actor=actor) - excluded
    recipients = set(_tellable(recipients, actor))
    if not recipients:
        logger.info("[v3_activity] thread_reply skipped: no other participants")
        return []
    # Keyed on the thread root, not the channel: someone reading the main
    # timeline is NOT reading this thread (replies live behind a pane), so
    # they still get told.
    recipients = _drop_active_viewers(recipients, thread_surface(root_id), kind="thread_reply")
    if not recipients:
        return []
    rows = [
        Activity(
            team_id=_team_id_for_channel(channel),
            recipient_id=uid,
            actor=actor,
            activity_type=ActivityType.THREAD_REPLY,
            channel=channel,
            message=reply,
            meta={"parent_message_id": str(parent.id)},
        )
        for uid in recipients
    ]
    Activity.objects.bulk_create(rows)
    logger.info(
        "[v3_activity] thread_reply created: count=%s root=%s channel_kind=%s",
        len(rows),
        root_id,
        channel.kind,
    )
    return rows


def create_message_activities(
    *,
    message: Message,
    recipient_ids: Iterable[str],
    actor: CustomUser,
) -> List[Activity]:
    """`Activity(type=MESSAGE)` per recipient for a plain TOP-LEVEL message
    so a DM/GM/MDM message appears in the recipient's activity feed instead
    of being a web-push only.

    Scoped and de-duped:
      - Only DM/GM/MDM channels (`_MESSAGE_ACTIVITY_KINDS`); PM is excluded.
      - System-user (project bot) senders produce nothing — task-create /
        status cards aren't user "messages" (mirrors the bot-suppression in
        the FE notification router).
      - The actor and falsy ids are skipped; the caller is expected to pass
        `recipient_ids` already minus anyone who got a more-specific MENTION
        activity for this message (mention beats a plain-message row).
      - Recipients with this channel open on screen are skipped — they are
        reading the message, not missing it (module docstring).

    The caller appends the returned rows to the broadcast list so each
    recipient's sidebar updates live via `activity.created`. These rows are
    intentionally NOT routed through `schedule_push_for_activities` — the
    plain-message web push is sent separately via `schedule_push_for_message`,
    so pushing here too would double-notify. (`_push_spec` also returns None
    for the MESSAGE type, so it's a no-op there as defense-in-depth.)
    """
    channel = message.channel
    if channel is None or channel.kind not in _MESSAGE_ACTIVITY_KINDS:
        return []
    if getattr(message.sender, "is_system_user", False):
        return []
    actor_id = str(actor.id)
    seen = set()
    targets = []
    for uid in recipient_ids:
        s = str(uid) if uid is not None else ""
        if not s or s == actor_id or s in seen:
            continue
        seen.add(s)
        targets.append(s)
    targets = _tellable(targets, actor)
    targets = _drop_active_viewers(targets, channel_surface(channel.id), kind="message")
    if not targets:
        return []
    rows = [
        Activity(
            team_id=_team_id_for_channel(channel),
            recipient_id=uid,
            actor=actor,
            activity_type=ActivityType.MESSAGE,
            channel=channel,
            message=message,
            meta={},
        )
        for uid in targets
    ]
    Activity.objects.bulk_create(rows)
    logger.info(
        "[v3_activity] message activities created: count=%s channel_kind=%s",
        len(rows),
        channel.kind,
    )
    return rows


def create_comment_participant_activities(
    *,
    message: Message,
    recipient_ids: Iterable[str],
    actor: CustomUser,
) -> List[Activity]:
    """`Activity(type=THREAD_REPLY)` per task-comment participant.

    A plain (no-@mention) task comment otherwise notifies nobody — only
    `create_mention_activities` runs on the comment mirror. This fans the
    comment out to the resolved participant set (the caller passes the
    task's assignee + prior commenters). The recipients ride the normal
    THREAD_REPLY activity path; because the mirror message carries
    `metadata.taskCommentId`, the web client routes them to the
    `task_comments` notification category.

    Skips the actor and falsy ids and dedupes. The caller is responsible
    for excluding @-mentioned users (they receive the more specific
    MENTION activity instead).
    """
    actor_id = str(actor.id)
    seen = set()
    targets = []
    for uid in recipient_ids:
        s = str(uid) if uid is not None else ""
        if not s or s == actor_id or s in seen:
            continue
        seen.add(s)
        targets.append(s)
    targets = _tellable(targets, actor)
    # The comment's own surface is the task preview it renders in, so the
    # token is the task rather than the PM mirror channel — a project
    # member with the PM chat open is not reading this task's comments.
    if message.task_id is not None:
        targets = _drop_active_viewers(targets, task_surface(message.task_id), kind="task_comment")
    if not targets:
        return []
    channel = message.channel
    meta = _row_meta({})  # the connected app that made this write, if any (MIP-1573)
    rows = [
        Activity(
            team_id=_team_id_for_channel(channel),
            recipient_id=uid,
            actor=actor,
            activity_type=ActivityType.THREAD_REPLY,
            channel=channel,
            message=message,
            meta=dict(meta),
        )
        for uid in targets
    ]
    Activity.objects.bulk_create(rows)
    return rows


def _sender_hears_of_reactions(message: Message) -> bool:
    """Whether a reaction on `message` is told to its sender: they are on the chat's roster, or
    the message is a task comment and they can open the task (its assignee or reporter need not
    be on the project, MIP-1609)."""
    if chat_member_rows(message.channel).filter(user_id=message.sender_id).exists():
        return True
    if not is_task_comment(message):
        return False
    from origin.services.task_collaborators import task_readers_among

    return bool(task_readers_among(message.task_id, [message.sender_id]))


def create_reaction_activity(*, message: Message, emoji: str, actor: CustomUser) -> List[Activity]:
    """Single `Activity(type=REACTION)` for the message sender when
    someone else reacts. Self-reactions produce no row, nor does a sender
    `_sender_hears_of_reactions` leaves out.

    Nothing is written when the sender is reading the surface their
    message is on — the emoji appears under it live, and a feed row saying
    so is a second copy of something already on screen. Reactions on a
    task comment are judged against the task, so this covers the
    comment-reaction case too (`message_surface`).
    """
    if message.sender_id is None:
        return []
    actor_id = str(actor.id)
    sender_id = str(message.sender_id)
    if sender_id == actor_id:
        return []
    if not _sender_hears_of_reactions(message):
        return []
    if not _tellable([sender_id], actor):
        return []
    still_unaware = _drop_active_viewers([sender_id], message_surface(message), kind="reaction")
    if not still_unaware:
        return []
    channel = message.channel
    row = Activity.objects.create(
        team_id=_team_id_for_channel(channel),
        recipient_id=sender_id,
        actor=actor,
        activity_type=ActivityType.REACTION,
        channel=channel,
        message=message,
        meta={"emoji": emoji},
    )
    return [row]
