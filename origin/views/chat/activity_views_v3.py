"""
v3 activity feed endpoints.

  GET    /api/v3/activities/?since=ISO&team_id=   — list activities for the
                                                    requesting user, newest
                                                    first. `since` is an
                                                    optional ISO 8601 cutoff;
                                                    omitted ⇒ last 30 days.
                                                    `team_id` narrows to one
                                                    team — a user in two teams
                                                    must not see one team's
                                                    feed while in the other.
  GET    /api/v3/activities/unread/?team_id=       — the raw unread data and its
                                                    stats (MIP-1375), grouped by
                                                    chat / thread / task / note.
  PUT    /api/v3/activities/{id}/read/             — mark one entry read, or with
                                                    `{"is_read": false}` unread again.
  PUT    /api/v3/activities/read-all/              — mark every entry the
                                                    user can see read
                                                    (optionally scoped to
                                                    one channel).
  PUT    /api/v3/activities/read-batch/            — mark a specific set of
                                                    activity ids read.

Replaces the legacy `/api/v2/chat/activity/...` surface that lived on
the `ActivityFact` model (now deleted). FE reads from this directly
and also receives live `activity.created` events over the v3 WS.
"""

import base64
import binascii
import json
import uuid
from datetime import datetime, timedelta

from django.db.models import Count, Exists, OuterRef, Prefetch, Q, Subquery, TextField, Value
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from origin.models.chat.unified_models import Activity, ActivityType, Channel, Message
from origin.models.common.user_models import CustomUser
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.task.task_models import TaskMaster
from origin.serializers.chat.unified_serializers import (
    USER_LITE_FIELDS,
    ActivitySerializer,
    attachments_prefetch,
)
from origin.services import block_effects, realtime_push, undelivered
from origin.services.activity_minimal_card import (
    activities_wire,
    task_links_failing_open,
    task_readable_row_ids,
)
from origin.services.activity_surface_access import (
    COVERED_SURFACES,
    unreadable_surface_activity_ids,
    unreadable_surface_activity_ids_of,
)
from origin.services.channel_scope import (
    chat_member_q,
    team_activity_of_reader_q,
    team_activity_q,
)
from origin.services.unread_badge import reader_ref
from origin.services.v3_activity import (
    LINE_EDITED_TS,
    SURFACE_CHAT_NOTE,
    SURFACE_PERSONAL_NOTE,
    SURFACE_TASK_BODY,
    SURFACE_TASK_NOTE,
)
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.incremental import capture_server_time
from origin.views.utils.note_role import ROLE_EDITOR, ROLE_OWNER, get_effective_role
from origin.views.utils.request_validators import (
    as_int,
    as_uuid,
    body_object,
    refuse_non_object_body,
)
from origin.views.utils.scope_guards import is_live_team_member, readable_tasks_q

_DEFAULT_SINCE_DAYS = 30
_MAX_ROWS = 200
# The most comments one delete may name: a thread's worth, with room to spare.
_MAX_DELETED_COMMENTS = 200
# The longest first line a comment edit may put on a row: a feed row shows one line.
_MAX_EDITED_LINE = 2000
# The most ids one response lists as tombstones (newest first). Ids only, so this is ~80 KB; a
# member with more rows than this in chats they lost gets the rest on the next full reload.
_MAX_TOMBSTONES = 2000
# The most ids `read_state=1` lists: the client's own ceiling for a full load (50 pages of
# `_MAX_ROWS`). Past it the lists are left out and the client reloads the window instead.
_MAX_LISTED_IDS = 10_000
# The large columns of a PM message's task that the feed never serializes. Read per row, they were
# fetched and JSON-decoded for every task message on the page.
_UNSENT_TASK_FIELDS = (
    "content",
    "links",
    "tags",
    "custom_field_values",
    "mentioned_user_ids",
)


def _sent_people():
    """The queryset a row's people are prefetched with: the columns the feed sends, no others.
    `_base_manager`, as a join is: no default-manager filter may hide an actor or a sender."""
    return CustomUser._base_manager.only(*USER_LITE_FIELDS)


# The surfaces a client may file an activity on: a task body and the three note types (the sockets
# handlers only ever send these, and the producers below only know them).
CLIENT_SURFACES = frozenset(
    {SURFACE_TASK_BODY, SURFACE_PERSONAL_NOTE, SURFACE_TASK_NOTE, SURFACE_CHAT_NOTE}
)

# surface chat_type (6/7/8) -> note_type (1/2/3), as the sockets emitters key it.
_SURFACE_NOTE_TYPE = {6: 1, 7: 2, 8: 3}

# The keys of a client's `meta` that a surface row may hold: what genos-sockets sends
# (`utils/activity_emitter.py`, `_build_meta`). Every other key of a row is written by the
# server. A new field of a client goes here too. `displayId` is left out: the producer reads it
# from the task.
_CLIENT_META_KEYS = frozenset(
    {
        "firstLineContent",
        "tsSent",
        "isComment",
        "taskId",
        "projectId",
        "projectName",
        "noteId",
        "noteType",
        "noteTitle",
        "chatType",
        "chatId",
        "threadId",
    }
)


def _surface_refusal() -> Response:
    """400 for any other surface (MIP-1571).

    Until now any integer was accepted, including 10, the "your AI app did X" notice that only
    `mcp_notice` writes: a team member could file one, with `meta` of their own, in a colleague's
    feed. The client now draws the official Claude / ChatGPT icon on such a row from
    `meta.appFamily`, so a notice a client could forge would carry an icon it did not earn."""
    return Response(
        {"error": "surface_type must be 5 (task body) or 6, 7, 8 (a note)."},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _unreadable_note(user, team_id, surface_type, meta) -> Response | None:
    """A 404 when `surface_type` is a note surface the caller cannot read, else None.

    The surface routes need team membership, but a note's activity names its owner, its
    members and its id, so the caller must also be able to open the note: personal (6), task
    (7) and chat (8) notes, by `get_effective_role`, the one note rule (MIP-1484, MIP-1498). A
    note the caller cannot read answers as a note that does not exist (the same 404 body), so
    neither its existence nor its roster can be probed, and nothing is written into another
    member's feed on its behalf. Other surfaces are not gated here.
    """
    from origin.services.v3_activity import (
        SURFACE_CHAT_NOTE,
        SURFACE_PERSONAL_NOTE,
        SURFACE_TASK_NOTE,
    )
    from origin.views.utils.note_role import (
        NOTE_TYPE_CHAT,
        NOTE_TYPE_PERSONAL,
        NOTE_TYPE_TASK,
        get_effective_role,
    )

    note_surfaces = {
        SURFACE_PERSONAL_NOTE: (NOTE_TYPE_PERSONAL, PersonalNoteMaster),
        SURFACE_TASK_NOTE: (NOTE_TYPE_TASK, TaskNoteMaster),
        SURFACE_CHAT_NOTE: (NOTE_TYPE_CHAT, ChatNoteMaster),
    }
    if surface_type not in note_surfaces:
        return None
    note_type, master = note_surfaces[surface_type]
    note_id = as_int((meta or {}).get("noteId")) if isinstance(meta, dict) else None
    if (
        note_id is None
        or not master.objects.filter(note_id=note_id, team_id=team_id).exists()
        or get_effective_role(user.id, note_type, note_id, team_id) is None
    ):
        return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)
    return None


def _refused_entity_key(user, team_id, surface_type, entity_key, meta) -> Response | None:
    """A refusal when `entity_key` does not name what the caller may file under, else None.

    The key must name the same thing as `meta`, and the caller must be able to open it
    (MIP-2704). Keys the emitters send:
    `task:<id>` (surface 5), `note:<type>:<id>` (6/7/8, type 1/2/3), and `comment:<id>` /
    `comment-participant:<id>` for a comment on either (the id is the comment's, so `meta`
    names the host). A key of another shape, or of another kind than the surface, is a 400;
    a task or note the caller cannot open, or that `meta` does not name, answers as missing.
    Whether the person MENTIONED may open it is not asked here (MIP-1593).
    """
    from origin.views.utils.scope_guards import can_name_task

    meta = meta if isinstance(meta, dict) else {}
    parts = str(entity_key).split(":")
    kind = parts[0]
    bad_key = Response(
        {"error": "entity_key does not match the surface."},
        status=status.HTTP_400_BAD_REQUEST,
    )
    if kind in ("comment", "comment-participant"):
        key_ref = None
    elif kind == "task" and len(parts) == 2 and surface_type == 5:
        key_ref = as_int(parts[1])
    elif (
        kind == "note"
        and len(parts) == 3
        and surface_type in _SURFACE_NOTE_TYPE
        and as_int(parts[1]) == _SURFACE_NOTE_TYPE[surface_type]
    ):
        key_ref = as_int(parts[2])
    else:
        return bad_key
    if kind in ("task", "note") and key_ref is None:
        return bad_key

    if surface_type == 5:
        meta_task = as_int(meta.get("taskId"))
        task_id = key_ref if kind == "task" else meta_task
        if task_id is None or (meta.get("taskId") is not None and meta_task != task_id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_name_task(task_id, user.id, team_id):
            return Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        return None

    # Notes: `_unreadable_note` checks the note `meta` names; a note key must name that one.
    if kind == "note" and as_int(meta.get("noteId")) != key_ref:
        return Response({"error": "Note not found."}, status=status.HTTP_404_NOT_FOUND)
    return None


def _checked_row_meta(user, team_id, surface_type, entity_key, meta) -> dict:
    """The caller's `meta` as a surface row may carry it: the keys of `_CLIENT_META_KEYS`, and a
    task the caller may name.

    A task body row filed under `task:<id>` names that task, whether or not `meta` does.

    `taskId` stays when `user` may name the task (`can_name_task`), or when it is the task of the
    task note the row is about: a note can be shared with someone who is not on its task's
    project, and its rows still lead to the task. A refused `taskId` takes `projectId` with it;
    with no `taskId`, `projectId` stays (the route to a project note that has no task). The
    producer reads `displayId`, and `projectId`, from the task. A task note row names the note's
    own task or none. The names and the chat route come from the task or note (`_set_stored_fields`).

    Call it only after `_unreadable_note`: the note exception trusts that `user` reads the note.
    """
    from origin.views.utils.scope_guards import can_name_task, is_task_of_team

    meta = meta if isinstance(meta, dict) else {}
    meta = {key: value for key, value in meta.items() if key in _CLIENT_META_KEYS}
    if surface_type == SURFACE_TASK_BODY and meta.get("taskId") is None:
        kind, _, ref = str(entity_key).partition(":")
        if kind == "task":
            meta["taskId"] = ref
    note = _row_note(team_id, surface_type, meta)
    if meta.get("taskId") is not None:
        task_id = as_int(meta.pop("taskId"))
        meta.pop("projectId", None)
        if task_id is not None and surface_type == SURFACE_TASK_NOTE:
            task_id = task_id if note and task_id == note.task_id else None
        if task_id is not None:
            allowed = can_name_task(task_id, user.id, team_id)
            if not allowed and surface_type == SURFACE_TASK_NOTE:
                allowed = is_task_of_team(task_id, team_id)
            if allowed:
                # Stored as the number that was checked, however it was written.
                meta["taskId"] = task_id
    elif "projectId" in meta and note is not None:
        meta.pop("projectId")
        if surface_type == SURFACE_TASK_NOTE and note.project_id is not None:
            meta["projectId"] = note.project_id
    _set_stored_fields(team_id, surface_type, note, meta)
    return meta


# `meta` keys that describe a note, and the parent chat of a chat note.
_NOTE_META_KEYS = ("noteId", "noteType", "noteTitle")
_CHAT_ROUTE_META_KEYS = ("chatType", "chatId", "threadId")


def _row_note(team_id, surface_type, meta):
    """The note a note surface row is about (`_unreadable_note` found it), else None."""
    if surface_type == SURFACE_TASK_BODY:
        return None
    master = {SURFACE_PERSONAL_NOTE: PersonalNoteMaster, SURFACE_TASK_NOTE: TaskNoteMaster}.get(
        surface_type, ChatNoteMaster
    )
    return master.objects.filter(note_id=as_int(meta.get("noteId")), team_id=team_id).first()


def _set_stored_fields(team_id, surface_type, note, meta) -> None:
    """Give the project name, note fields and chat route that `meta` carries the values of the
    task or note, mutating it. A field with no stored value is left out, and none is added."""
    had_project_name = meta.pop("projectName", None) is not None
    had_route = [meta.pop(key) for key in _CHAT_ROUTE_META_KEYS if key in meta]
    if note is None:
        for key in _NOTE_META_KEYS:
            meta.pop(key, None)
        if surface_type == SURFACE_TASK_BODY and had_project_name and meta.get("taskId"):
            name = (
                TaskMaster.objects.filter(task_id=meta["taskId"])
                .values_list("project__project_name", flat=True)
                .first()
            )
            if name:
                meta["projectName"] = name
        return
    stored = {
        "noteId": note.note_id,
        "noteType": _SURFACE_NOTE_TYPE[surface_type],
        "noteTitle": note.title,
    }
    meta.update({key: value for key, value in stored.items() if key in meta})
    if had_route and surface_type == SURFACE_CHAT_NOTE and note.channel_id is not None:
        meta["chatType"] = note.chat_type
        meta["chatId"] = str(note.channel_id)
        # The app sends 0 for a note outside a thread.
        meta["threadId"] = str(note.thread_root_id) if note.thread_root_id else 0


def _parse_since(raw):
    """`since` accepts an ISO 8601 datetime (`?since=2026-05-30T00:00Z`)
    or a date (`?since=2026-05-30`). Returns a tz-aware datetime or
    `None` if the param was absent/blank — callers fall back to a
    default lookback window when None."""
    if not raw:
        return None
    cleaned = str(raw).strip().replace("Z", "+00:00")
    try:
        from datetime import datetime

        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def _encode_cursor(row) -> str:
    """An opaque position in the newest-first order: the last row returned.

    `ts_created_at` alone is not enough: rows can share a timestamp, and a
    cursor on it would skip or repeat the ones at the boundary. `id` breaks
    the tie, so `(ts_created_at, id)` is a total order. Opaque (base64 JSON)
    so a client doesn't depend on its shape.
    """
    raw = json.dumps({"t": row.ts_created_at.isoformat(), "i": str(row.id)})
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(raw):
    """`(datetime, uuid string)` or `None` for absent OR unreadable input.

    A cursor that doesn't decode is treated as no cursor: the first page,
    never a 500 and never a page that silently starts somewhere else.
    """
    if not raw:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(str(raw).encode()))
        when = datetime.fromisoformat(data["t"])
        if timezone.is_naive(when):
            when = timezone.make_aware(when)
        return when, str(uuid.UUID(str(data["i"])))
    except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError):
        return None


def _readable_channel_ids(user_id):
    """The chats `user_id` may read now, as a subquery."""
    return Channel.objects.filter(chat_member_q(user_id), is_deleted=False).values("id")


def _open_to_reader_q(readable, task_kept) -> Q:
    """A row of no chat, of a chat its reader may read, or of a task they may open."""
    return Q(channel_id__isnull=True) | Q(channel_id__in=readable) | Q(id__in=task_kept)


def _held_rows(user_id, narrowing, *, readable, task_kept, lost_ids, blocked, start):
    """Every row the feed lists from `start` on, under its access rules."""
    return block_effects.not_from(
        Activity.objects.filter(
            narrowing,
            _open_to_reader_q(readable, task_kept),
            recipient_id=user_id,
            ts_created_at__gte=start,
        ),
        blocked,
        "actor_id",
    ).exclude(id__in=lost_ids)


def unread_feed_counts(user_ids, team_id: str, *, blocks: bool) -> dict[str, int]:
    """The unread rows of each user's feed for `team_id` as the phone app counts them: the
    `unread_ids` of `?read_state=1`, without the plain chat messages (the app drops them, its chat
    list counts those). The access rules are judged over the unread rows only. (The list names no
    ids above `_MAX_LISTED_IDS`; this still counts.) `blocks`: whether any of them blocks
    somebody.

    The number of queries does not depend on the number of rows or people."""
    start = timezone.now() - timedelta(days=_DEFAULT_SINCE_DAYS)
    # What is lost or kept is looked for first, over everybody's unread rows; the count below
    # narrows them to the team's feed (`team_activity_q`).
    unread = Activity.objects.filter(
        recipient_id__in=user_ids, is_read=False, ts_created_at__gte=start
    )
    # An activity row has one recipient, so what is lost or kept can be one set for everybody.
    lost_ids = unreadable_surface_activity_ids_of(
        # A row of a task or a note has no chat, so it is of the team it is filed under.
        unread.filter(team_id=team_id, surface_type__in=COVERED_SURFACES).values_list(
            "id", "recipient_id", "surface_type", "meta"
        )
    )
    in_readable_chat = Exists(
        _readable_channel_ids(OuterRef(OuterRef("recipient_id"))).filter(pk=OuterRef("channel_id"))
    )
    task_kept = task_readable_row_ids(
        user_ids,
        # Task rows are of project chats, which are listed by the team they are filed under.
        unread.filter(~in_readable_chat, team_id=team_id, channel_id__isnull=False),
        limit=_MAX_TOMBSTONES,
    )
    # `_held_rows`, of the user of the query around it.
    rows = Activity.objects.filter(
        team_activity_of_reader_q(team_id, reader_ref(2)),
        _open_to_reader_q(_readable_channel_ids(reader_ref(3)), task_kept),
        recipient_id=reader_ref(1),
        is_read=False,
        ts_created_at__gte=start,
    ).exclude(id__in=lost_ids)
    if blocks:
        rows = rows.exclude(block_effects.blocked_by(reader_ref(2), "actor_id"))
    total = (
        rows.exclude(activity_type=ActivityType.MESSAGE)
        .order_by()
        .values(_all=Value(1))
        .annotate(_total=Count("pk"))
        .values("_total")
    )
    counts = (
        CustomUser.objects.filter(id__in=user_ids)
        .annotate(_feed=Coalesce(Subquery(total), 0))
        .order_by()
        .values_list("id", "_feed")
    )
    return {str(user_id): n for user_id, n in counts}


def _add_task_titles(user_id, rows, data) -> None:
    """`taskTitle` on each listed row about a task the reader can open, so that a client can
    name the task by its title and not by its number alone (MIP-4365). One query for the page;
    a task the reader cannot open keeps what the row already says."""
    ids = []
    for row, out in zip(rows, data):
        meta = out.get("meta")
        task_id = as_int((meta or {}).get("taskId")) if row.surface_type else None
        if task_id is None and row.message_id:
            task_id = row.message.task_id
        ids.append(task_id)
    wanted = {task_id for task_id in ids if task_id is not None}
    if not wanted:
        return
    titles = dict(
        TaskMaster.objects.filter(
            readable_tasks_q(user_id), task_id__in=wanted, is_deleted=False
        ).values_list("task_id", "title")
    )
    for task_id, out in zip(ids, data):
        if title := titles.get(task_id):
            # Beside `meta`, which is what was stored with the row.
            out["taskTitle"] = title


class ActivityListView(AuthenticatedAPIView):
    """GET /api/v3/activities/?since=ISO&team_id=UUID

    `?team_id=` narrows to one team, and the sidebar now sends it. A team's feed also has the
    rows of the direct chats it lists that were started in another team (MIP-3721), and says of
    each that it is this team's (`teamId`).

    It used to pass nothing, which meant a user who belongs to two teams
    got both teams' entries in one list — team A's mentions and replies
    showed up while team B was on screen. An `Activity` is filed under
    one team (`Activity.team` is non-null, surface mentions included).
    Same reasoning as `ChannelListView`, which the chat list already
    relies on; unnarrowed is the compatibility path rather than the
    intended one.

    **A page is the `_MAX_ROWS` newest rows, and the response says so.** It
    used to cut at 200 silently, and the client stores `server_time` as its
    next `since`, so a user with more than 200 entries lost the rest for good
    (on a full load it wiped the store first). `has_more` says there is an
    older page; `next_cursor` is the position to pass back as `?cursor=` to
    get it. A request with no `cursor` is unchanged, so an old client keeps
    working and still gets the newest page (MIP-740).

    **A row of a chat the caller can no longer read carries no content (MIP-1513).** An
    activity row embeds the message (body, sender, attachments). Once the recipient has left
    the chat, been taken off a project's chat, or the chat was deleted, that is content of a
    chat they cannot open, so such a row is not listed. Dropping it alone would break the
    client's incremental sync (`since` only returns newer rows and the client never re-fetches
    an older one, so a row it already cached would stay on screen), so the response also says
    `tombstones`: the ids of the caller's rows in lost chats within the 30-day window,
    whatever `since` is, newest first, capped at `_MAX_TOMBSTONES`. Ids only, no content. They
    ride on a request with no `cursor` (the first page of a sync); a `cursor` page is a later
    page of the same sync and carries `[]`. The rule is the chat-membership one
    (`channel_scope.chat_member_q`, the rule `can_read_chat` applies, on a live chat): an
    `Activity.team` is its channel's team, and a direct chat of another team is in the narrowing
    only where `can_read_chat` allows it, so its team scoping is always met.
    One exception (MIP-1598, MIP-1599, MIP-1609, MIP-3560): a task row of a project chat (an
    @mention in a task comment, the "X commented" row of a participant, a reaction on the
    caller's comment, or a reply under a task's card: `activity_minimal_card.TASK_ROW_Q`) is
    about the TASK, so for a task the caller can open (`can_access_task`'s rule) the row is kept
    though the project chat is not theirs (an assignee or reporter who is not on the project),
    and `meta.taskUrl` says where the task is.
    Channel-less surface rows (task body, notes) are not chat rows and are unchanged.

    **`?read_state=1` lets a delta replace a full reload (MIP-2722).** `since` is on
    `ts_created_at` and a row has no update time, so a delta cannot say what was read or deleted
    since, and the client used to re-download the whole window on every boot and wake to find
    out. With it, a first page also carries `ids` (every row the feed would list for the window)
    and `unread_ids` (those still unread): ids only, both `null` above `_MAX_LISTED_IDS`. A
    cached row missing from `ids` is gone; one missing from `unread_ids` has been read. The same
    flag re-serves a cached row whose message was edited or reacted to since `since`, not only a
    deleted one. A task row kept from a chat the caller cannot read is re-served the same way.
    """

    def get(self, request):
        # BEFORE any query (views/utils/incremental.py): the client stores this
        # as its next `since`, so a row that commits while the query runs must
        # be stamped later than it. Read after the query, as this was, a row
        # landing in between is missing from this response AND older than the
        # checkpoint, so no later sync fetches it (MIP-804).
        server_time = capture_server_time()
        since = _parse_since(request.GET.get("since"))
        if since is None:
            since = timezone.now() - timedelta(days=_DEFAULT_SINCE_DAYS)
        team_id = request.GET.get("team_id")
        if team_id:
            # Parse before filtering. `Activity.team` points at a UUID
            # column, so `filter(team_id="abc")` raises ValidationError
            # out of the ORM — a 500 on request input, reachable by
            # anyone now that the sidebar sends this on every load. An
            # unparseable id names no team, which is the same answer as
            # a team you have no entries in.
            try:
                team_id = str(uuid.UUID(str(team_id)))
            except (ValueError, AttributeError, TypeError):
                return Response(
                    {
                        "activities": [],
                        "tombstones": [],
                        "since": since.isoformat(),
                        "server_time": server_time.isoformat(),
                    }
                )
        # The team narrowing has to land BEFORE the `[:_MAX_ROWS]` slice
        # below — a filter on a sliced queryset raises. The team's own rows, and those of the
        # direct chats it lists (`channel_scope.team_activity_q`).
        narrowing = team_activity_q(team_id, request.user.id) if team_id else Q()
        # The chats the caller may read now (MIP-1513): a row of any other chat is a tombstone.
        readable = _readable_channel_ids(request.user.id)
        # What a blocked person did is not listed, and is taken off the devices that hold it.
        blocked = block_effects.blocked_ids(request.user.id)
        position = _decode_cursor(request.GET.get("cursor"))
        read_state = request.GET.get("read_state") == "1"
        # Over the whole retention window: the rows the client already holds are older than
        # `since`, and they are the ones to drop, or to serve again when a comment was edited.
        feed_start = timezone.now() - timedelta(days=_DEFAULT_SINCE_DAYS)
        window = min(since, feed_start)
        # The task / note rows the caller can no longer open (MIP-1560): `{id: ts_created_at}`.
        # (A tuple, not `list(...)`: a test pins the page query by patching `list` here.)
        surface_rows = tuple(
            Activity.objects.filter(
                narrowing,
                surface_type__in=COVERED_SURFACES,
                recipient=request.user,
                ts_created_at__gte=window,
            ).values_list("id", "ts_created_at", "surface_type", "meta")
        )
        lost_ids = unreadable_surface_activity_ids(
            request.user.id, [(i, surface, meta) for i, _, surface, meta in surface_rows]
        )
        lost_surface = {i: ts for i, ts, _, _ in surface_rows if i in lost_ids}
        # A task row (`TASK_ROW_Q`) in a project chat the caller cannot read, of a task they CAN
        # open (the assignee or reporter who is not on the project), is kept: the row is about
        # the task, so the task's rule decides, the one the mention card uses. Nothing else of
        # such a chat is kept. Over the feed's whole window on every page: a delta's later page
        # re-serves rows older than `since` (below).
        task_kept = task_readable_row_ids(
            [request.user.id],
            Activity.objects.filter(
                narrowing,
                ~Q(channel_id__in=readable),
                channel_id__isnull=False,
                recipient=request.user,
                ts_created_at__gte=min(since, feed_start),
            ),
            limit=_MAX_TOMBSTONES,
        )
        # A row whose message was deleted AFTER the client cached it (MIP-1784). The feed serves
        # rows by `ts_created_at` alone, so without this the browser keeps the text it embedded
        # in the row for good; served again, the row carries the blank tombstone and overwrites
        # the copy. Driven from the few messages updated since `since` (`msg_channel_updated_idx`),
        # not from the user's rows; the window is the feed's own, the same on every page, so a
        # later page still finds them. No query on a first load (`since` is already the start).
        # With `read_state` any update counts (an edit, a reaction), not only a delete: the
        # client no longer reloads the window to pick those up (MIP-2722).
        changed = {} if read_state else {"deleted_at__isnull": False}
        changed_since: tuple = ()
        if since > feed_start:
            cached = Activity.objects.filter(
                narrowing,
                recipient=request.user,
                ts_created_at__gte=feed_start,
                ts_created_at__lt=since,
            )
            # A change only its writer reads leaves `ts_updated_at` where it was (MIP-3687);
            # their other devices still need the row again.
            ids = cached.filter(
                message_id__in=Message.objects.filter(
                    Q(ts_updated_at__gte=since) | undelivered.own_change_q(request.user.id, since),
                    channel_id__in=readable,
                    **changed,
                ).values("id"),
            ).values_list("id", flat=True)
            if task_kept:
                # The kept task rows too, and no other row of their chats. One query still.
                # (Driven from the kept ids: a join by primary key.)
                kept = cached.filter(
                    Q(message__ts_updated_at__gte=since)
                    | undelivered.own_change_q(request.user.id, since, "message__"),
                    id__in=task_kept,
                    **{f"message__{lookup}": value for lookup, value in changed.items()},
                )
                ids = ids.order_by().union(kept.values_list("id", flat=True).order_by())
            # And a task-body or note comment row whose first line was rewritten since `since`
            # (MIP-3659), read from the rows above: no query of its own.
            changed_since = tuple(ids) + tuple(
                row_id
                for row_id, created, _, meta in surface_rows
                if created < since
                and isinstance(meta, dict)
                and meta.get(LINE_EDITED_TS, 0) >= since.timestamp()
            )
        qs = (
            Activity.objects.filter(
                narrowing,
                Q(channel_id__isnull=True) | Q(channel_id__in=readable) | Q(id__in=task_kept),
                Q(ts_created_at__gte=since) | Q(id__in=changed_since),
                recipient=request.user,
            )
            .exclude(id__in=lost_ids)
            .select_related(
                "channel",
                "message",
                "message__channel",
                "message__task",
                "message__task__project",
            )
            # The row says of its task only `displayId` and `taskStatus` (MIP-2748).
            .defer(*(f"message__task__{field}" for field in _UNSENT_TASK_FIELDS))
            .prefetch_related(
                # Each person read once and shared by their rows (MIP-3071). A join built a user
                # per row and decrypted the same address 200 times for one actor.
                Prefetch("actor", queryset=_sent_people()),
                Prefetch("message__sender", queryset=_sent_people()),
                "message__reactions__user",
                "message__mentions",
                attachments_prefetch("message__attachments"),
            )
            .order_by("-ts_created_at", "-id")
        )
        qs = block_effects.not_from(qs, blocked, "actor_id")
        if position is not None:
            when, row_id = position
            # Strictly older in the (ts_created_at, id) order.
            qs = qs.filter(Q(ts_created_at__lt=when) | Q(ts_created_at=when, id__lt=row_id))
        # One past the page, to know whether there is another without a COUNT.
        rows = list(qs[: _MAX_ROWS + 1])
        has_more = len(rows) > _MAX_ROWS
        rows = rows[:_MAX_ROWS]
        tombstones = []
        if position is None:
            lost = dict(lost_surface)
            lost.update(
                Activity.objects.filter(
                    narrowing,
                    ~Q(channel_id__in=readable),
                    channel_id__isnull=False,
                    recipient=request.user,
                    ts_created_at__gte=window,
                )
                .exclude(id__in=task_kept)
                .order_by("-ts_created_at", "-id")
                .values_list("id", "ts_created_at")[:_MAX_TOMBSTONES]
            )
            if blocked:
                lost.update(
                    Activity.objects.filter(
                        narrowing,
                        actor_id__in=blocked,
                        recipient=request.user,
                        ts_created_at__gte=window,
                    )
                    .order_by("-ts_created_at", "-id")
                    .values_list("id", "ts_created_at")[:_MAX_TOMBSTONES]
                )
            newest_first = sorted(lost.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
            tombstones = [str(row_id) for row_id, _ in newest_first[:_MAX_TOMBSTONES]]
        extra = {}
        if read_state and position is None:
            # Every row the feed would list for the whole window, under the same access rules.
            held = list(
                _held_rows(
                    request.user.id,
                    narrowing,
                    readable=readable,
                    task_kept=task_kept,
                    lost_ids=lost_ids,
                    blocked=blocked,
                    start=feed_start,
                )
                .order_by("-ts_created_at", "-id")
                # As text from the database: it writes an id exactly as `str(UUID)` does, and
                # thousands of UUID objects were built only to be turned back into strings.
                .values_list(Cast("id", output_field=TextField()), "is_read")[: _MAX_LISTED_IDS + 1]
            )
            complete = len(held) <= _MAX_LISTED_IDS
            extra["ids"] = [i for i, _ in held] if complete else None
            extra["unread_ids"] = [i for i, read in held if not read] if complete else None
        data = ActivitySerializer(
            rows,
            many=True,
            context={
                "task_links": task_links_failing_open(r for r in rows if r.id in task_kept),
                # Every row here is in this team's feed, and the client keeps one team's.
                "feed_team_id": team_id,
            },
        ).data
        _add_task_titles(request.user.id, rows, data)
        return Response(
            {
                **extra,
                # Only a kept row can need a link to its task: the others are in chats the
                # caller reads.
                "activities": data,
                "tombstones": tombstones,
                "since": since.isoformat(),
                "server_time": server_time.isoformat(),
                "has_more": has_more,
                "next_cursor": _encode_cursor(rows[-1]) if has_more else None,
            }
        )


class ActivityUnreadView(AuthenticatedAPIView):
    """GET /api/v3/activities/unread/?team_id=UUID[&since=&limit=&kinds=&chat_id=&task_id=]

    What the caller has not read yet in one team, as raw data plus counts (MIP-1375): the
    same answer the `list_my_unread` tool gives (over MCP, and to the in-app agent since
    MIP-1424), from the same service
    (`services/unread_digest.py`, which documents the rules). Read-only; it marks nothing
    read and summarizes nothing.

    Unlike `ActivityListView` this is not a feed of rows: items are grouped (a chat, a
    thread, a task, a note), every item is checked against what the caller can open NOW,
    and `stats` counts all of it while `items` is capped. `team_id` is required, because
    the access rules are per team. `kinds` is comma-separated (`dm,task`).

    A caller who is not in the team simply has no rows there: the rows are
    `recipient=request.user`, and each item is re-checked.
    """

    def get(self, request):
        from origin.search_engine.agent.tools.base import ToolContext, ToolError
        from origin.services import unread_digest

        raw_team = request.GET.get("team_id")
        try:
            team_id = str(uuid.UUID(str(raw_team)))
        except (ValueError, AttributeError, TypeError):
            return Response({"error": "team_id must be a team's UUID."}, status=400)
        kinds = [k for k in (request.GET.get("kinds") or "").split(",") if k] or None
        try:
            result = unread_digest.build_unread(
                ToolContext(team_id=team_id, user_id=str(request.user.id)),
                since=request.GET.get("since"),
                limit=request.GET.get("limit"),
                kinds=kinds,
                chat_id=request.GET.get("chat_id"),
                task_id=request.GET.get("task_id"),
            )
        except ToolError as exc:
            return Response({"error": str(exc)}, status=400)
        result.pop("__summary__", None)
        return Response(result)


class ActivityReadView(AuthenticatedAPIView):
    """PUT /api/v3/activities/{id}/read/  [{"is_read": false}]

    Marks one entry done. With `is_read: false` it is not done again (MIP-3926). Scoped to the
    requesting user, so somebody else's id changes nothing and answers like an unknown one.
    A change is told to the person's other devices.
    """

    def put(self, request, activity_id):
        refusal = refuse_non_object_body(request)
        if refusal:
            return refusal
        is_read = body_object(request).get("is_read", True)
        if not isinstance(is_read, bool):
            return Response(
                {"error": "is_read must be true or false."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        updated = Activity.objects.filter(
            id=activity_id, recipient=request.user, is_read=not is_read
        ).update(is_read=is_read)
        # 0: no such row of the caller's, or it is so already. 200 either way (idempotent).
        if updated:
            realtime_push.push_activity_read(request.user.id, [activity_id], is_read)
        return Response({"updated": updated}, status=status.HTTP_200_OK)


class ActivityReadAllView(AuthenticatedAPIView):
    """Bulk mark-as-read.

    Defaults to "every unread entry the user owns" — the sidebar's
    catch-all button. Pass `?channel_id=<uuid>` to scope to a single
    channel (replaces the legacy `/chat/activity/read/all/` endpoint's
    `chat_type` + `chat_id` body).
    """

    def put(self, request):
        qs = Activity.objects.filter(recipient=request.user, is_read=False)
        if "channel_id" in request.GET:
            # With `?channel_id=` the body is never read, as before.
            channel_id = request.GET.get("channel_id")
        else:
            # An empty body is a request here (mark everything read), so a body that is not
            # an object is refused, not read as an empty one.
            refusal = refuse_non_object_body(request)
            if refusal:
                return refusal
            channel_id = body_object(request).get("channel_id")
        if channel_id is not None:
            # A channel id that is not one is refused (MIP-1014). It used to be a 500 when
            # it was text, and when it was falsy (`?channel_id=`, `""`, `0`) it was read as
            # no channel at all, so a request about ONE channel marked everything read.
            channel_uuid = as_uuid(channel_id)
            if channel_uuid is None:
                return Response(
                    {"error": "channel_id must be a UUID."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            qs = qs.filter(channel_id=channel_uuid)
        # A row a block hides was not on screen: it is unread when it is back.
        qs = block_effects.not_from(qs, block_effects.blocked_ids(request.user.id), "actor_id")
        updated = qs.update(is_read=True)
        return Response({"updated": updated}, status=status.HTTP_200_OK)


class ActivityReadBatchView(AuthenticatedAPIView):
    """Mark a specific SET of activities read in one request.

    Powers the sidebar's "mark all *currently-filtered* activities read"
    action, where the visible set is a client-side filter (chip / instance
    / mention-group / unread) that spans multiple channels — and
    channel-less surfaces like note mentions — so neither the per-id
    `read/` nor the per-channel `read-all/` endpoint can express it.

    Requires a non-empty `activity_ids` list and 400s otherwise, so it can
    never silently degrade into the "mark every unread entry" default of
    `read-all/`. Scoped to the requesting user so a stray id can't flip
    someone else's row.
    """

    def put(self, request):
        activity_ids = body_object(request).get("activity_ids")
        if not activity_ids or not isinstance(activity_ids, list):
            return Response(
                {"error": "activity_ids must be a non-empty list."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Activity ids are UUIDs; one that is not was a 500 from the filter (MIP-1014).
        parsed = [as_uuid(activity_id) for activity_id in activity_ids]
        if None in parsed:
            return Response(
                {"error": "activity_ids must be a list of UUIDs."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        updated = Activity.objects.filter(
            id__in=parsed, recipient=request.user, is_read=False
        ).update(is_read=True)
        return Response({"updated": updated}, status=status.HTTP_200_OK)


class ActivitySurfaceView(AuthenticatedAPIView):
    """Create / delete channel-less "surface" mention activities — task
    body + note @-mentions (legacy chat_type 5=task body, 6=personal
    note, 7=task note, 8=chat note).

    Replaces the deleted `PUT /api/v2/chat/activity/` persist that the
    Flask `task_body_mention` / `note_mention` handlers used to call
    (which wrote the now-dropped `ActivityFact`). This writes v3
    `Activity` rows instead and returns the created rows so the WS layer
    can broadcast `activity.created`.

    Delta-driven: `newly_mentioned_user_ids` each get a row;
    `removed_user_ids` have theirs deleted (so clearing a mention from a
    body removes the recipient's feed entry). The mentioner is the
    authenticated `request.user`.

    Body:
      surface_type:             5|6|7|8
      team_id:                  uuid
      entity_key:               stable per-entity key, e.g. "task:123" / "note:2:45"
      newly_mentioned_user_ids: [uuid]
      removed_user_ids:         [uuid]
      meta:                     routing fields the FE reads (taskId/projectId/noteId/chatId/…)
    """

    def post(self, request):
        from origin.services import v3_activity

        data = body_object(request)
        surface_type = data.get("surface_type")
        team_id = data.get("team_id")
        entity_key = data.get("entity_key")
        if surface_type is None or not team_id or not entity_key:
            return Response(
                {"error": "surface_type, team_id and entity_key are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # `int(surface_type)` below was a 500 for anything but an integer (MIP-1014).
        surface_type = as_int(surface_type)
        if surface_type is None:
            return Response(
                {"error": "surface_type must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if surface_type not in CLIENT_SURFACES:
            return _surface_refusal()
        # The caller (the mentioner / `actor`) must belong to the team
        # they're creating activities in — otherwise an authenticated user
        # could fabricate sidebar entries for any member of any team whose
        # id they know. (Recipient ids are separately validated against
        # team membership inside the producer.) `is_team_member`, not a
        # bare TeamMembers query, so a team owner without a member row
        # isn't refused in their own team.
        if not is_live_team_member(team_id, request.user.id):
            return Response(
                {"error": "Not a member of this team."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if refusal := _unreadable_note(request.user, team_id, surface_type, data.get("meta")):
            return refusal
        # Only a request that FILES a mention is checked against the key: a removal is already
        # scoped to the stored row (`_delete_removed_mentions`) and files nothing.
        if data.get("newly_mentioned_user_ids") and (
            refusal := _refused_entity_key(
                request.user, team_id, surface_type, entity_key, data.get("meta")
            )
        ):
            return refusal
        rows = v3_activity.create_surface_mention_activities(
            team_id=team_id,
            actor=request.user,
            surface_type=surface_type,
            entity_key=str(entity_key),
            newly_mentioned_user_ids=data.get("newly_mentioned_user_ids") or [],
            removed_user_ids=data.get("removed_user_ids") or [],
            meta=_checked_row_meta(
                request.user, team_id, surface_type, entity_key, data.get("meta")
            ),
        )
        # Web Push for the away recipients of these surface (task-body /
        # note) mentions. `rows` is only the genuinely-new mentions, so a
        # repeated body save doesn't re-push.
        from origin.services.webpush_dispatch import schedule_push_for_activities

        schedule_push_for_activities(rows)
        return Response(
            {"activities": activities_wire(block_effects.rows_for_response(request, rows))},
            status=status.HTTP_201_CREATED,
        )


def _commented_object(user, team_id, surface_type, data) -> tuple[int | None, Response | None]:
    """`(object_id, None)` for the task or note whose comments `meta` names, when `user` is in
    the team and can open it; else `(None, refusal)`."""
    if not is_live_team_member(team_id, user.id):
        return None, Response(
            {"error": "Not a member of this team."},
            status=status.HTTP_403_FORBIDDEN,
        )
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    if surface_type == SURFACE_TASK_BODY:
        from origin.views.utils.scope_guards import can_name_task

        object_id = as_int(meta.get("taskId"))
        if object_id is None or not can_name_task(object_id, user.id, team_id):
            return None, Response({"error": "Task not found."}, status=status.HTTP_404_NOT_FOUND)
        return object_id, None
    if refusal := _unreadable_note(user, team_id, surface_type, meta):
        return None, refusal
    return as_int(meta.get("noteId")), None


class ActivityCommentSurfaceView(AuthenticatedAPIView):
    """Create "someone commented" surface activities for a comment left on a
    task body / note — the general-comment fan-out (surface owner +
    stakeholders hear about a comment even when it @-mentions no one).

    The comment-participant twin of `ActivitySurfaceView`. Where that one
    takes an explicit recipient delta (the mention set), this one resolves
    recipients server-side from the authoritative id on the surface, so the
    body carries no recipient list — only the surface coordinates in `meta`
    and the `mentioned_user_ids` to EXCLUDE (they get the more-specific
    MENTION row from the mention endpoint).

    Body:
      surface_type:        5|6|7|8
      team_id:             uuid
      entity_key:          per-comment key, e.g. "comment-participant:<id>"
      meta:                routing fields (taskId/projectId/noteId/chatId/…)
      mentioned_user_ids:  [uuid]  — excluded from the participant fan-out
    """

    def post(self, request):
        from origin.services import v3_activity

        data = body_object(request)
        surface_type = data.get("surface_type")
        team_id = data.get("team_id")
        entity_key = data.get("entity_key")
        if surface_type is None or not team_id or not entity_key:
            return Response(
                {"error": "surface_type, team_id and entity_key are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # `int(surface_type)` below was a 500 for anything but an integer (MIP-1014).
        surface_type = as_int(surface_type)
        if surface_type is None:
            return Response(
                {"error": "surface_type must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if surface_type not in CLIENT_SURFACES:
            return _surface_refusal()
        # Same actor-membership guard as the mention endpoint: the commenter
        # must belong to the team, so an authenticated user can't fabricate
        # activities in a team they're not in. (Recipients are separately
        # validated against team membership inside the producer.)
        if not is_live_team_member(team_id, request.user.id):
            return Response(
                {"error": "Not a member of this team."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if refusal := _unreadable_note(request.user, team_id, surface_type, data.get("meta")):
            return refusal
        if refusal := _refused_entity_key(
            request.user, team_id, surface_type, entity_key, data.get("meta")
        ):
            return refusal
        rows = v3_activity.create_surface_comment_activities(
            team_id=team_id,
            actor=request.user,
            surface_type=surface_type,
            entity_key=str(entity_key),
            meta=_checked_row_meta(
                request.user, team_id, surface_type, entity_key, data.get("meta")
            ),
            mentioned_user_ids=data.get("mentioned_user_ids") or [],
        )
        from origin.services.webpush_dispatch import schedule_push_for_activities

        schedule_push_for_activities(rows)
        return Response(
            {"activities": activities_wire(block_effects.rows_for_response(request, rows))},
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request):
        """Comments were deleted: the rows that announced them, and their words, go.

        Body:
          surface_type:  5|6|7|8
          team_id:       uuid
          meta:          {taskId} for surface 5, else {noteId}
          comment_ids:   [str]  — the deleted comments

        The caller must be able to open the task or note. Everyone who can may clear the rows of
        their own comments; an editor or the owner of a note, and anyone who can open a task, may
        clear any comment's, as in the editor. Answers 204 whether or not a row matched.
        """
        from origin.services import v3_activity

        data = body_object(request)
        surface_type = as_int(data.get("surface_type"))
        if surface_type not in CLIENT_SURFACES:
            return _surface_refusal()
        team_id = as_uuid(data.get("team_id"))
        comment_ids = data.get("comment_ids")
        if (
            team_id is None
            or not isinstance(comment_ids, list)
            or not 0 < len(comment_ids) <= _MAX_DELETED_COMMENTS
            or not all(isinstance(c, str) and c for c in comment_ids)
        ):
            return Response(
                {"error": "team_id and comment_ids are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        object_id, refusal = _commented_object(request.user, team_id, surface_type, data)
        if refusal:
            return refusal
        any_author = surface_type == SURFACE_TASK_BODY or get_effective_role(
            request.user.id, _SURFACE_NOTE_TYPE[surface_type], object_id, team_id
        ) in (ROLE_OWNER, ROLE_EDITOR)
        v3_activity.delete_surface_comment_activities(
            team_id=team_id,
            surface_type=surface_type,
            object_id=object_id,
            comment_ids=comment_ids,
            author_id=None if any_author else request.user.id,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def patch(self, request):
        """A comment was edited: the rows that announced it take its new first line.

        Body:
          surface_type:  5|6|7|8
          team_id:       uuid
          meta:          {taskId} for surface 5, else {noteId}
          comment_id:    str
          first_line:    str, the comment's first line now (may be empty)

        The caller must be able to open the task or note, and only the rows of comments they
        wrote change, as in the editor. It tells nobody: no new row, no push, and a read row
        stays read. Answers 204 whether or not a row matched.
        """
        from origin.services import v3_activity

        data = body_object(request)
        surface_type = as_int(data.get("surface_type"))
        if surface_type not in CLIENT_SURFACES:
            return _surface_refusal()
        team_id = as_uuid(data.get("team_id"))
        comment_id = data.get("comment_id")
        line = data.get("first_line")
        if (
            team_id is None
            or not isinstance(comment_id, str)
            or not comment_id
            or not comment_id.isprintable()
            or not isinstance(line, str)
        ):
            return Response(
                {"error": "team_id, comment_id and first_line are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        object_id, refusal = _commented_object(request.user, team_id, surface_type, data)
        if refusal:
            return refusal
        v3_activity.rewrite_surface_comment_line(
            team_id=team_id,
            surface_type=surface_type,
            object_id=object_id,
            comment_id=comment_id,
            author_id=request.user.id,
            # Without NUL and lone surrogates, which the database cannot keep.
            line=line.encode("utf-8", "ignore").decode().replace("\x00", "")[:_MAX_EDITED_LINE],
        )
        return Response(status=status.HTTP_204_NO_CONTENT)
