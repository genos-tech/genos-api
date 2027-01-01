"""
Channel-level REST endpoints for the unified messaging schema.

`/api/v3/channels/` — list user's channels (chat list).
`/api/v3/channels/{id}/` — single channel detail.

Message-level endpoints (delta sync, send, edit, react) live in
`message_views.py`. Channel creation (DM/GM/MDM-specific create flows)
will live here in a follow-up commit.

Permissions model: every read/write is scoped to channels the requesting
user is an active ChannelMember of. The `_get_channel_for_user` helper
both fetches the channel AND verifies membership in one indexed query —
if the user isn't a member, the response is 404 (not 403) so we don't
leak channel existence.
"""

import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import (
    Count,
    Exists,
    IntegerField,
    Max,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce, Lower
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response

from origin.models.chat.unified_models import (
    Channel,
    ChannelDirectPair,
    ChannelKind,
    ChannelMember,
    Message,
    MessageMention,
    MessageReaction,
    ReadCursor,
    main_timeline_q,
)
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import ExternalGrant, TeamMaster
from origin.models.project.prj_models import ProjectMaster
from origin.serializers.chat.unified_serializers import (
    ChannelMemberSerializer,
    ChannelSerializer,
    MessageSerializer,
    attachments_prefetch,
)
from origin.services import block_effects, group_links, huddles, stored_files, undelivered
from origin.services.archive import archived_channel_response
from origin.services.channel_delete import MODES, SOFT, ChannelDeleteError, delete_group_chat
from origin.services.channel_scope import (
    chat_member_counts,
    chat_member_rows,
    is_chat_member,
    team_scope_of_reader_q,
    team_scope_q,
    user_channels_qs,
)
from origin.services.chat_note_access import revoke_membership_roles
from origin.services.deleted_account_channel_owners import (
    actor_gm_role,
    host_side_member,
    owner_is_gone,
    reassign_owner_after_leave,
)
from origin.services.external_grants import (
    ExternalGrantError,
    active_grants_for_object,
    add_external_participants,
    belongs_without_a_share,
    grant_admitting,
    lock_shares,
    offer_grant,
    remove_external_participants,
    visible_shares_for_object,
)
from origin.services.hidden_scope import channel_hidden_from
from origin.services.mdm_members import (
    MDM_LIMIT_CODE,
    MDM_LIMIT_MESSAGE,
    MDM_MAX_MEMBERS,
    has_room_for,
)
from origin.services.member_removal import withdraw_group_join_requests
from origin.services.member_roles import (
    ASSIGNABLE_ROLES,
    OWNER,
    can_manage,
    can_remove_member,
    is_assignable,
    member_role_to_channel_role,
    resolve_gm_role,
    resolve_project_role,
    resolve_team_role,
)
from origin.services.mention_group_access import links_enabled
from origin.services.project_manage import ProjectRefused, set_project_name
from origin.services.realtime_push import (
    announced_by_sockets,
    push_channel_appeared,
    push_membership_removed,
    signed_by_sockets,
)
from origin.services.security_events import record_security_event, user_label
from origin.services.share_roles import is_view_only_channel, view_only_channel_response
from origin.services.team_connection import normalize_team_pair
from origin.services.unread_badge import by_history_window, reader_ref
from origin.views.chat.message_views import _retention_cutoff
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import (
    as_int,
    body_object,
    refuse_non_object_body,
    refuse_non_string_fields,
)
from origin.views.utils.scope_guards import (
    is_guest,
    is_team_member,
    is_team_participant,
    require_team_member_or_response,
)
from origin.views.utils.upload_validation import check_attachment_upload, check_image_upload

User = get_user_model()


def _mdm_full_response():
    return Response(
        {"error": MDM_LIMIT_MESSAGE, "code": MDM_LIMIT_CODE},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _canonical_dm_pair(user_a_id, user_b_id):
    """Return (user_lo, user_hi) in canonical order for ChannelDirectPair.

    The pair is order-insensitive: a DM between A and B is the same
    channel regardless of which user the request came from. We sort the
    UUIDs as strings so the canonicalization is deterministic.
    """
    a, b = str(user_a_id), str(user_b_id)
    return (a, b) if a < b else (b, a)


def _grant_error_status(exc):
    """Map an `ExternalGrantError` code onto a status code.

    Same 404-never-403 convention as the rest of this module: a caller who
    named an object or team they have no business with is told it is not
    there. `not_a_manager` is a genuine 403 because the caller has already
    proved they belong — hiding that would just be confusing.
    """
    if exc.code in ("not_found", "bad_object", "not_owned", "team_unavailable"):
        return status.HTTP_404_NOT_FOUND
    if exc.code == "not_a_manager":
        return status.HTTP_403_FORBIDDEN
    return status.HTTP_400_BAD_REQUEST


def _channel_admissible(user_id, team_id, channel=None):
    """May this person be a member of this channel?

    Deliberately STRICTER than `is_team_participant`, and the difference
    is the cross-team security boundary. `is_team_participant` says two
    people may be in a room together at all, and now includes members of
    a connected team that shares *something* with this one — right for a
    DM counterparty, far too broad here. Channel membership must be
    grant-bound to THIS channel, or one share would quietly become
    access to every group chat the host owns.

    So: members, the owner and guests the team let in itself always; anyone
    else, a guest through a shared project included, only with an active
    `ExternalGrant` naming this exact channel.
    """
    if belongs_without_a_share(team_id, user_id):
        return True
    if channel is None:
        return False
    return grant_admitting(ExternalGrant.ObjectType.CHANNEL, channel.id, user_id) is not None


def _users_in_team(user_ids, team_id, channel=None):
    """Resolve `user_ids` to users, or `None` if any may not be admitted.

    All-or-nothing on purpose. Silently dropping the ids that don't
    belong would create a channel whose member list quietly differs from
    what the caller asked for — and would leak, by omission, which ids
    were rejected. One 404 for "unknown", "malformed", and "not in this
    team" alike means the endpoint answers nothing about who exists.

    Malformed ids are filtered before the query rather than caught after:
    `id` is a UUIDField, so a bad value raises `ValidationError` out of
    `to_python` and would otherwise be a 500 on attacker-supplied input.

    Pass `channel` when adding to an existing channel: an external chat
    also admits members of a guest team holding an active grant on that
    channel. Without it the check is host-team-only, which is what every
    internal channel wants.
    """
    wanted = {str(uid) for uid in user_ids if uid}
    if not wanted:
        return []
    valid = set()
    for uid in wanted:
        try:
            valid.add(str(uuid.UUID(uid)))
        except (ValueError, AttributeError, TypeError):
            return None
    if len(valid) != len(wanted):
        # Two spellings of the same UUID (case, hyphenation) collapsed —
        # treat as a malformed request rather than silently deduplicating.
        return None

    # A deleted account is "unknown" here, like an id that never existed (MIP-1546): it cannot
    # be put into a chat, whatever rows of its are left.
    users = list(User.objects.filter(id__in=valid, is_deleted=False))
    if len(users) != len(valid):
        return None
    if not all(_channel_admissible(u.id, team_id, channel) for u in users):
        return None
    return users


# The scoping now lives in `origin/services/channel_scope.py`, shared with the
# agent's chat tools; the old name stays for the callers in this module.
_user_channels_qs = user_channels_qs


def _get_channel_for_user(channel_id, user):
    """Fetch one channel by id, scoped to the user's membership.

    Returns the Channel or raises Http404 — never 403, so we don't leak
    the existence of channels the user can't see.
    """
    try:
        return _user_channels_qs(user).get(id=channel_id)
    except Channel.DoesNotExist:
        raise Http404("Channel not found.")


def _get_channel_for_roster_admin(channel_id, user):
    """Like `_get_channel_for_user`, plus the guest team's administrators.

    Needed because of the order things happen in a cross-team share. When
    a guest team accepts a grant, NOBODY from that team is in the channel
    yet — their managers admit their own people afterwards. Scoping the
    roster endpoints to membership alone would leave the guest side with a
    channel they have consented to and cannot staff, and the only way out
    would be the host adding the first person, which is precisely the
    delegation this design removes.

    Widened for *reaching the roster endpoint* only. Who may actually be
    admitted is still `_channel_admissible` plus the grant service, and a
    guest manager still cannot touch the host's own members.
    """
    try:
        return _get_channel_for_user(channel_id, user)
    except Http404:
        pass
    channel = Channel.objects.filter(id=channel_id, is_deleted=False, is_external=True).first()
    if channel is None:
        raise Http404("Channel not found.")
    for grant in active_grants_for_object(ExternalGrant.ObjectType.CHANNEL, channel.id):
        team = TeamMaster.objects.filter(team_id=grant.guest_team_id, is_deleted=False).first()
        if team is not None and can_manage(resolve_team_role(team, user.id)):
            return channel
    raise Http404("Channel not found.")


# A list badge reads "99+" from here on, so nothing past it is counted.
UNREAD_COUNT_CAP = 100
# How far back `unreadMentionSeq` looks: the reader's newest mentions, however long the history.
RECENT_MENTIONS_READ = 1000


class _RowCount(Subquery):
    """How many rows a subquery returns. `Count` cannot wrap a sliced queryset."""

    template = "(SELECT COUNT(*) FROM (%(subquery)s) _capped)"
    output_field = IntegerField()


def _main_cursor_seq(user, channel_ref):
    """The `seq` of the message `user`'s main-timeline read cursor is on, in the chat `channel_ref`."""
    return ReadCursor.objects.filter(
        user=user,
        channel=channel_ref,
        thread_root__isnull=True,
    ).values("last_read_message__seq")[:1]


def _marked_unread(user, channel_ref):
    """Whether `user` marked the chat `channel_ref` unread by hand."""
    return Exists(
        ReadCursor.objects.filter(
            user=user,
            channel=channel_ref,
            thread_root__isnull=True,
            marked_unread_at__isnull=False,
        )
    )


def _history_cutoff(user):
    """When the reader's history window starts (`_retention_cutoff`), or None for no window.
    Asked once a request. While no plan has a window at all there is nothing to ask about the
    reader, and no query for it."""
    plans = (settings.SEARCH_ENGINE.get("TIER_QUOTAS") or {}).values()
    if all(plan.get("message_retention_days") is None for plan in plans):
        return None
    _days, cutoff = _retention_cutoff(user)
    return cutoff


def _inside_window(cutoff) -> Q:
    """The messages inside the reader's history window, which starts at `cutoff`
    (`_history_cutoff`); every message when there is none. A list row never stands for a message the
    reader cannot open in the chat (MIP-3607)."""
    return Q() if cutoff is None else Q(ts_sent_at__gte=cutoff)


def _annotate_unread(qs, user, cutoff, blocked=frozenset()):
    """Attach `_unread_count` to each channel in qs: the count, capped at `UNREAD_COUNT_CAP`, of
    main-timeline (`main_timeline_q`), non-deleted messages inside the reader's history window
    whose seq is beyond the user's main-timeline read cursor. A single correlated COUNT subquery (NOT
    N+1). `seq` is allocated per channel across thread replies AND
    soft-deleted rows, so a `latest_seq - read_seq` difference would
    over-count — hence the explicit COUNT.

    `blocked`: the people `user` blocks, whose messages are not counted.

    The client shows 100 or more as "99+" (MIP-2729), so at most that many rows are read per
    channel: the cost no longer grows with the number of unread messages.
    """
    unread = _unread_messages(user, cutoff, blocked).order_by().values("id")[:UNREAD_COUNT_CAP]
    return qs.annotate(_unread_count=_RowCount(unread))


def _unread_messages(user, cutoff, blocked=frozenset(), *, cursor_user=None):
    """The messages `_annotate_unread` counts, as a subquery of a `Channel` query. `cursor_user`:
    for a count over many readers, where `user` is an `OuterRef` and the cursor, one query
    deeper, needs its own."""
    # The user's main-timeline read cursor seq for THE CHANNEL: `OuterRef(OuterRef("pk"))` is the Channel
    # (two levels out), so the cursor is read once per channel. It used to be correlated to the unread
    # subquery's Message row (`OuterRef("channel")`), which made Postgres look the cursor up again for
    # every message it counted: 200 chats of 5,000 messages took 3.1 s here and 0.29 s now (MIP-2729).
    read_cursor_seq = _main_cursor_seq(cursor_user or user, OuterRef(OuterRef("pk")))

    return block_effects.not_from(
        _shown_messages(user, cutoff).filter(seq__gt=Coalesce(Subquery(read_cursor_seq), 0)),
        blocked,
    )


def _shown_messages(user, cutoff):
    """The main-timeline messages `user` is shown of a chat, as a subquery of a `Channel` query.
    A list row's `latestMessage` is the newest of them."""
    return Message.seen_by(getattr(user, "id", user)).filter(
        main_timeline_q(),
        _inside_window(cutoff),
        channel=OuterRef("pk"),
        deleted_at__isnull=True,
    )


def unread_chat_counts(user_ids, team_id: str, *, blocks: bool) -> dict[str, int]:
    """The chats the phone app counts on its icon, for each of `user_ids` signed in to `team_id`:
    the rows `ChannelListView` lists for them with an `unreadCount` above 0 and a newest message
    that is not the reader's own (the app reads those as seen: `fromServer` in genos-mobile
    `shared/chats.ts`), and the rows the reader marked unread by hand that have a message
    (`isUnread` there). `blocks`: whether any of them blocks somebody.

    One query for the people who share a history window, and none more for more chats or people:
    every condition is a correlated subquery."""
    scope = team_scope_of_reader_q(team_id, reader_ref(2))
    totals: dict[str, int] = {}
    for days, users in by_history_window(user_ids).items():
        cutoff = None if days is None else timezone.now() - timedelta(days=days)
        chats = _counted_chats(team_id, scope, cutoff, blocks)
        totals |= {
            str(user_id): n
            for user_id, n in User.objects.filter(id__in=users)
            .annotate(_chats=Coalesce(Subquery(chats), 0))
            .order_by()
            .values_list("id", "_chats")
        }
    return totals


def _counted_chats(team_id, scope: Q, cutoff, blocks: bool):
    """`unread_chat_counts` of the user of the query around this one (`reader_ref`): a subquery of
    one row. The depth of each part: 1 the chats, 2 their messages, 3 what is asked of a
    message."""
    shown = _shown_messages(reader_ref(2), cutoff)
    unread = _unread_messages(reader_ref(2), cutoff, cursor_user=reader_ref(3))
    if blocks:
        unread = unread.exclude(block_effects.blocked_by(reader_ref(3), "sender_id"))
    newest_sender = shown.order_by("-seq").values("sender_id")[:1]
    mine = _user_channels_qs(reader_ref(2)).select_related(None)
    # The sender test sits in the aggregate, so the newest message is looked up only for the
    # chats that have something new.
    not_mine = Q(_newest_sender__isnull=True) | ~Q(_newest_sender=reader_ref(1))
    return (
        _narrow_to_listed(mine, reader_ref(2), team_id, scope=scope)
        .annotate(_marked=_marked_unread(reader_ref(2), OuterRef("pk")))
        .filter(Exists(unread) | (Q(_marked=True) & Q(Exists(shown))))
        .annotate(_newest_sender=Subquery(newest_sender))
        .order_by()
        .values(_all=Value(1))
        .annotate(_total=Count("pk", filter=Q(_marked=True) | not_mine))
        .values("_total")
    )


def _reader_fields(channels, user, cutoff, blocked=frozenset()) -> dict:
    """`{channel_id: {...}}`, what only a chat list row says about its reader and the room
    (MIP-3585), in two queries however many chats there are. The channels carry `_unread_count`,
    `_last_read_seq` and `_marked_unread`.

    * `lastReadSeq`: the `seq` of the last message read in the main timeline, or null.
    * `unreadMentionSeq`: the `seq` of the newest unread message that names the reader, or null.
      "Unread" is what `unreadCount` counts, without the reader's own messages. Looked for
      among the reader's newest `RECENT_MENTIONS_READ` mentions.
    * `memberCount`: how many people the roster lists. Null for a direct message.
    * `markedUnread`: whether the reader marked the chat unread by hand.
    """
    # The newest mention per chat, compared with the cursor here: a cursor lookup inside this
    # query would run once per mention (see `_annotate_unread`).
    unread_ids = [c.id for c in channels if c._unread_count]
    newest_mention = {}
    if unread_ids:
        # The mentions come first and their number is bounded, so this costs the same however
        # long the chats' history is.
        recent_mentions = (
            MessageMention.objects.filter(mentioned_user=user)
            .order_by("-ts_created_at")
            .values("message_id")[:RECENT_MENTIONS_READ]
        )
        newest_mention = dict(
            block_effects.not_from(
                Message.objects.filter(
                    main_timeline_q(),
                    _inside_window(cutoff),
                    id__in=recent_mentions,
                    channel_id__in=unread_ids,
                    deleted_at__isnull=True,
                ),
                blocked,
            )
            .exclude(sender=user)
            .values("channel_id")
            .annotate(newest=Max("seq"))
            .order_by()
            .values_list("channel_id", "newest")
        )
    counted = [c.id for c in channels if c.kind != ChannelKind.DM]
    member_counts = chat_member_counts(counted) if counted else {}

    fields = {}
    for c in channels:
        mention = newest_mention.get(c.id)
        if mention is not None and mention <= (c._last_read_seq or 0):
            mention = None
        fields[c.id] = {
            "lastReadSeq": c._last_read_seq,
            "unreadMentionSeq": mention,
            "memberCount": None if c.kind == ChannelKind.DM else member_counts.get(c.id, 0),
            "markedUnread": c._marked_unread,
        }
    return fields


def _annotate_latest_and_unread(qs, user, cutoff, blocked=frozenset()):
    """`_annotate_unread` + `_latest_seq` (the highest main-timeline non-deleted seq per channel
    inside the reader's history window, used to resolve `latestMessage`).

    Only ChannelDetailView needs `_latest_seq`. The LIST view resolves
    `latestMessage` via a single Postgres DISTINCT ON query (see
    ChannelListView.get) and so calls `_annotate_unread` directly,
    skipping this per-channel correlated `_latest_seq` subquery.
    """
    latest_seq = (
        Message.seen_by(user.id)
        .filter(
            main_timeline_q(),
            _inside_window(cutoff),
            channel=OuterRef("pk"),
            deleted_at__isnull=True,
        )
        .order_by("-seq")
        .values("seq")[:1]
    )
    return _annotate_unread(qs, user, cutoff, blocked).annotate(_latest_seq=Subquery(latest_seq))


# A page of the chat list. Opt-in: a request with no `cursor` and no `limit`
# returns every channel, exactly as before (MIP-808).
_CHANNEL_PAGE_DEFAULT = 200
_CHANNEL_PAGE_MAX = 500


def _channel_cursor(raw):
    """The channel id to continue after, or `None` for absent OR unreadable
    input. A channel id is a UUID: unique and totally ordered, so the cursor is
    exact with no ties to break. An unreadable cursor is the first page, never
    a 500 and never a page that silently starts somewhere else."""
    if not raw:
        return None
    try:
        return str(uuid.UUID(str(raw)))
    except (ValueError, AttributeError, TypeError):
        return None


def _channel_page_size(request) -> int:
    try:
        wanted = int(request.GET.get("limit", _CHANNEL_PAGE_DEFAULT))
    except (TypeError, ValueError):
        return _CHANNEL_PAGE_DEFAULT
    return max(1, min(wanted, _CHANNEL_PAGE_MAX))


def _listed_channels(request, qs):
    """Narrow the caller's own channels to the ones their chat list shows.

    The one rule for `ChannelListView` and `ChannelIdsView`. `qs` is already limited to the
    caller's memberships. Returns `(queryset, team_id)`, or `(None, None)` when `?team_id=` is
    not an id, which names no team and so lists nothing.
    """
    team_id = request.GET.get("team_id")
    if team_id:
        # Parse before filtering. `Channel.team` points at a UUID
        # column, so `filter(team_id="abc")` raises ValidationError
        # out of the ORM — a 500 on request input, and reachable by
        # anyone now that the sidebar sends this parameter on every
        # load. An unparseable id names no team, which is the same
        # answer as a team you are not in.
        try:
            team_id = str(uuid.UUID(str(team_id)))
        except (ValueError, AttributeError, TypeError):
            return None, None

    qs = _narrow_to_listed(
        qs,
        request.user,
        team_id,
        include_archived=request.GET.get("include_archived") in ("1", "true", "True"),
        include_hidden=request.GET.get("include_hidden") in ("1", "true", "True"),
    )
    return qs, team_id


def _narrow_to_listed(
    qs, user, team_id, *, include_archived=False, include_hidden=False, scope=None
):
    """`_listed_channels` without the request: `team_id` is a parsed team id, or empty. A count
    over many readers passes their `OuterRef` as `user` and its own `scope`
    (`team_scope_of_reader_q`)."""
    if team_id:
        # Narrowing only — `_user_channels_qs` has already restricted
        # this to the caller's own memberships, so naming a team you
        # are not in yields nothing rather than anything new. The scope
        # (the team's own chats, chats shared with it, a shared
        # project's PM chat) is `channel_scope.team_scope_q`.
        qs = qs.filter(team_scope_q(team_id, user.id) if scope is None else scope)

    # Archived group chats, and the chats of archived projects, leave the list unless the caller
    # asks for them (MIP-1693).
    if not include_archived:
        qs = qs.filter(archived_at__isnull=True).exclude(
            project_id__in=ProjectMaster.objects.filter(archived_at__isnull=False).values(
                "project_id"
            )
        )

    # A DM / multi-person DM the caller removed from their sidebar leaves the list (MIP-1414),
    # for the caller only; `include_hidden=1` lists it anyway. A display preference: the chat
    # stays readable and reachable by id.
    if not include_hidden:
        qs = qs.exclude(
            Exists(
                ChannelMember.objects.filter(
                    channel=OuterRef("pk"), user=user, hidden_at__isnull=False
                )
            ),
            kind__in=(ChannelKind.DM, ChannelKind.MDM),
        )

    return qs


class ChannelListView(AuthenticatedAPIView):
    """GET /api/v3/channels/

    Returns the requesting user's chat list (all kinds: DM/GM/PM/MDM
    mixed). The client sorts by `latestMessage.tsSent` desc in-memory;
    the API returns them in deterministic id order for cache stability.

    Each row carries a denormalized `latestMessage` and `unreadCount` so
    the chat-list sidebar renders in a single round-trip, and `lastReadSeq`,
    `unreadMentionSeq`, `memberCount` and `markedUnread` (see `_reader_fields`).

    `?team_id=` narrows to one team, and the chat sidebar now sends it.

    It used to pass nothing, on the reasoning that the sidebar "wants
    every team at once". That was wrong as a product decision: a channel
    belongs to exactly one team (`Channel.team` is non-null, DMs
    included), so switching teams left the previous team's chats on
    screen. Only the webhook scope picker relied on the narrowing before;
    now both callers do, and unnarrowed is the compatibility path rather
    than the intended one.
    """

    def get(self, request):
        user = request.user
        # Only the unread COUNT subquery is needed here — `latestMessage`
        # is resolved below by a single DISTINCT ON query, so we skip the
        # per-channel `_latest_seq` correlated subquery entirely.
        # `user_channels_qs` joins `project` and `owner` for its other callers.
        # This serializer reads neither (`projectId` and `ownerId` are the id
        # columns), and the owner join decrypts the owner's personal fields for
        # every row, so both are dropped here; `team` stays because
        # `hostTeamName` reads it.
        channels_qs = _user_channels_qs(user).select_related(None).select_related("team")
        # The reader's history window, asked once for the whole list.
        cutoff = _history_cutoff(user)
        blocked = block_effects.blocked_ids(user.id)
        qs = _annotate_unread(channels_qs, user, cutoff, blocked).annotate(
            _last_read_seq=Subquery(_main_cursor_seq(user, OuterRef("pk"))),
            _marked_unread=_marked_unread(user, OuterRef("pk")),
        )
        qs, team_id = _listed_channels(request, qs)
        if qs is None:
            return Response({"channels": []})

        # Paging is opt-in: with neither `cursor` nor `limit` this is every
        # channel, as it has always been (MIP-808). Applied to the queryset
        # BEFORE it is evaluated, so the latest-message, member and unread work
        # below covers only the page. Ordered by id, which the docstring already
        # promised ("deterministic id order") but the query never enforced.
        paged = "cursor" in request.GET or "limit" in request.GET
        page_size = _channel_page_size(request)
        if paged:
            qs = qs.order_by("id")
            after = _channel_cursor(request.GET.get("cursor"))
            if after is not None:
                qs = qs.filter(id__gt=after)
            # One past the page, to know whether another follows without a COUNT.
            qs = qs[: page_size + 1]

        channels = list(qs)
        has_more = paged and len(channels) > page_size
        if has_more:
            channels = channels[:page_size]
        if not channels:
            empty = {"channels": []}
            if paged:
                empty.update({"has_more": False, "next_cursor": None})
            return Response(empty)

        # Latest main-timeline, non-deleted message per channel: its id by one index probe per channel
        # (`uniq_channel_seq`, newest first, stopping at the first match), then the rows by id, in the same
        # query.
        # It was a DISTINCT ON (channel_id) over every message of every listed channel, which Postgres
        # answered by reading and sorting all of them to keep one per channel: 900,000 rows for 200 chats of
        # 5,000 messages, 1.3 s here and 2.4 ms by probe (MIP-2729). The (channel, seq) unique constraint
        # means one row per channel, and the filters mirror `_latest_seq` exactly (main timeline,
        # non-deleted), so the message is the same one.
        ids = [c.id for c in channels]
        readable = _shown_messages(request.user, cutoff)
        probed = Channel.objects.filter(id__in=ids)
        if cutoff is not None:
            # A chat with nothing inside the window is left out first, by the (channel, ts_sent_at)
            # index: the probe by number would read its whole history to find nothing.
            probed = probed.filter(Exists(readable))
        latest_message_ids = (
            probed.annotate(_latest_id=Subquery(readable.order_by("-seq").values("id")[:1]))
            .order_by()
            .values("_latest_id")
        )
        latest_messages = MessageSerializer.annotate_task_comment_count(
            Message.seen_by(request.user.id)
            .filter(id__in=latest_message_ids)
            .select_related("sender", "channel", "task", "task__project")
            .prefetch_related(
                # The serializer reads each reaction's user and each
                # attachment's uploader; joining them here is one query per
                # relation instead of one per attachment.
                Prefetch("reactions", queryset=MessageReaction.objects.select_related("user")),
                "mentions",
                attachments_prefetch(reader_id=request.user.id),
            )
        )
        latest_by_channel = {m.channel_id: m for m in latest_messages}

        # Attach the latest message. `_unread_count` is annotated by
        # `_annotate_unread` (correlated COUNT subquery), so the serializer
        # reads it directly — no per-row computation here.
        for c in channels:
            c._latest_message = latest_by_channel.get(c.id)

        # Attach members for DM/MDM rows only (DM partner identity + MDM
        # avatars are resolved client-side from this roster). One batched
        # query for all such channels — NOT a blanket prefetch, so large
        # GM rosters never ride this hot path. GM/PM rows render from
        # `title` and get an empty roster.
        dm_mdm_ids = [c.id for c in channels if c.kind in (ChannelKind.DM, ChannelKind.MDM)]
        members_by_channel: dict = {}
        if dm_mdm_ids:
            for m in (
                ChannelMember.objects.filter(channel_id__in=dm_mdm_ids, is_deleted=False)
                .select_related("user")
                .order_by("ts_joined_at")
            ):
                members_by_channel.setdefault(m.channel_id, []).append(m)
        for c in channels:
            c.active_members = members_by_channel.get(c.id, [])

        # `viewer_team_id` decides whether a row gets a "shared by" label:
        # the host's own external chat is external too, and only the guest
        # side needs to be told whose room it is.
        data = ChannelSerializer(
            channels,
            many=True,
            context={
                "request": request,
                "viewer_team_id": team_id,
                "mention_viewer_id": request.user.id,
                "mention_cache": {},
                "blocked_mark": block_effects.BlockedMark(user.id, blocked),
            },
        ).data
        # Added here and not in the serializer: they are one reader's, and its other rows go to
        # a whole room.
        reader_fields = _reader_fields(channels, user, cutoff, blocked)
        for row, channel in zip(data, channels):
            row.update(reader_fields[channel.id])
        body = {"channels": data}
        if paged:
            # Additive keys; absent on an unpaged request, which is unchanged.
            body["has_more"] = has_more
            body["next_cursor"] = str(channels[-1].id) if has_more else None
        return Response(body)

    def post(self, request):
        """POST /api/v3/channels/

        Create a new DM/GM/MDM channel. PM channel creation is NOT
        exposed here — PM channels are 1:1 with ProjectMaster and get
        auto-created by a Django signal when a project is created.

        Request body:
            {
              "kind": 1|2|4,                     # DM=1, GM=2, MDM=4
              "team_id": "<team_uuid>",
              "title": "<str>" (GM/MDM only),
              "is_private": <bool> (GM only, default false),
              "profile_image_url": "<str>" (GM only, optional),
              "other_user_id": "<uuid>" (DM only — the other party),
              "member_user_ids": ["<uuid>", ...] (GM/MDM only — initial members
                                                 excluding the creator)
            }

        For DM: if a channel already exists between the requester and
        `other_user_id`, returns it instead of creating a duplicate
        (idempotent — important because the FE can hit this endpoint
        before knowing whether the DM already exists).
        """
        user = request.user
        body = body_object(request)
        kind = body.get("kind")
        team_id = body.get("team_id")

        if kind not in (ChannelKind.DM, ChannelKind.GM, ChannelKind.MDM):
            return Response(
                {"error": "kind must be 1 (DM), 2 (GM), or 4 (MDM)."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if refused := require_team_member_or_response(user, team_id):
            return refused
        team = TeamMaster.objects.get(team_id=team_id)

        if kind == ChannelKind.DM:
            return self._create_dm(request, team, body)
        else:
            return self._create_group(request, team, kind, body)

    @staticmethod
    def _create_dm(request, team, body):
        """DM-specific create. Idempotent via ChannelDirectPair.

        Supports the **self-DM** (``other_user_id == requester``): the
        personal scratch channel that backs the todo / calendar panes. It
        is normally created on team join, but this path must return /
        recreate it idempotently so that searching your own name in the
        chat search opens it — the frontend can't reliably locate a
        single-member channel in its snapshot. A self-DM has one
        ``ChannelMember`` and a ``ChannelDirectPair`` with
        ``user_lo == user_hi``.

        Note the deliberate asymmetry between the pair and the team: a
        ``ChannelDirectPair`` is globally unique, so two people who share
        *two* teams have one DM channel between them, and it is returned
        whichever team was named in the request. That is intended — a DM
        is between people, not tenants. What both callers must satisfy is
        that they belong to the team named NOW, which is what the caller
        check above and the counterparty check below enforce; someone
        removed from the team can no longer open or re-open the DM.
        """
        other_user_id = body.get("other_user_id")
        if not other_user_id:
            return Response(
                {"error": "other_user_id is required for DM creation."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # A self-DM is allowed (not rejected). `_canonical_dm_pair(self,
        # self)` collapses to (self, self), so the idempotent lookup below
        # finds the existing self-DM, and the create branch makes a
        # single-member channel.
        is_self_dm = str(other_user_id) == str(request.user.id)
        try:
            other = User.objects.get(id=other_user_id, is_deleted=False)
        except (User.DoesNotExist, DjangoValidationError):
            # ValidationError, not ValueError: `id` is a UUIDField, and a
            # malformed one raises out of `to_python` — uncaught, that is
            # a 500 on attacker-supplied input.
            return Response(
                {"error": "other_user_id not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # The counterparty must belong to this team. Without this, any
        # authenticated user could open a DM with ANY user in the install
        # by id — creating a real channel, with a real ChannelMember row
        # for someone in a different tenant, and a message surface into
        # it. `require_team_member_or_response` above gates only the *caller*.
        #
        # Same 404 as an unknown id, so "no such user" and "not in your
        # team" are indistinguishable and this cannot be used to probe
        # which user ids exist.
        if not is_team_participant(team.team_id, other.id):
            return Response(
                {"error": "other_user_id not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        user_lo, user_hi = _canonical_dm_pair(request.user.id, other.id)
        # A chat started by somebody they block is not in their list until a message arrives or
        # they start it themselves.
        withheld = not block_effects.without_blockers([other.id], request.user.id)

        # For genos-sockets, which announces the chat itself when the call is its own.
        only_requester = (
            {undelivered.ONLY_TO: [str(request.user.id)]}
            if withheld and signed_by_sockets(request)
            else {}
        )

        # Idempotent lookup — if a DM already exists for this pair AND
        # the requester is a current member, return it.
        with transaction.atomic():
            existing = (
                ChannelDirectPair.objects.select_related("channel")
                .filter(user_lo=user_lo, user_hi=user_hi)
                .first()
            )
            if existing:
                # `uniq_dm_pair` makes (user_lo, user_hi) map to exactly
                # ONE channel for the pair's lifetime. Reuse it — REGARDLESS
                # of `is_deleted` — instead of creating a second channel: a
                # `ChannelDirectPair.create` for the same pair would violate
                # the unique constraint (→ 500), and even without it the DM
                # history would split across two channel UUIDs. Reactivating
                # the existing channel preserves the conversation.
                channel = existing.channel
                revived = channel.is_deleted
                if revived:
                    if withheld:
                        ChannelMember.objects.filter(channel=channel, user=other).update(
                            hidden_at=timezone.now(), ts_updated_at=timezone.now()
                        )
                    channel.is_deleted = False
                    channel.save(update_fields=["is_deleted"])
                # Re-activate the requester's membership if they had
                # left/been removed. The other side's membership is left
                # as-is; if they removed themselves it stays removed.
                had_live_row = ChannelMember.objects.filter(
                    channel=channel, user=request.user, is_deleted=False
                ).exists()
                # Starting the DM again shows a chat the caller had removed from their sidebar
                # (MIP-1414); their other devices re-read the list.
                was_hidden = ChannelMember.objects.filter(
                    channel=channel, user=request.user, hidden_at__isnull=False
                ).exists()
                ChannelMember.objects.update_or_create(
                    channel=channel,
                    user=request.user,
                    defaults={"is_deleted": False, "role": "member", "hidden_at": None},
                )
                # MIP-1722: a plain re-open of a live DM changes nothing for anyone, so it
                # announces nothing. A DM that was deleted comes back for everyone still in it;
                # a requester who had left gets it back on their other devices only.
                if revived:
                    ChannelListView._announce_dm(request, team, channel, everyone=not withheld)
                elif not had_live_row or was_hidden:
                    ChannelListView._announce_dm(request, team, channel, everyone=False)
                return Response(
                    {
                        "channel": ChannelSerializer(channel, context={"request": request}).data,
                        **only_requester,
                    },
                    status=status.HTTP_200_OK,
                )

            channel = Channel.objects.create(team=team, kind=ChannelKind.DM, title="")
            ChannelDirectPair.objects.create(channel=channel, user_lo=user_lo, user_hi=user_hi)
            ChannelMember.objects.create(channel=channel, user=request.user, role="member")
            # Self-DM has a single member — a second
            # ChannelMember(channel, request.user) would duplicate the
            # requester's row (and trip the per-channel member uniqueness).
            if not is_self_dm:
                ChannelMember.objects.create(
                    channel=channel,
                    user=other,
                    role="member",
                    hidden_at=timezone.now() if withheld else None,
                )
            # MIP-1722: the other side (and the requester's other devices) learn of the new DM
            # now. Inside the transaction, so a rollback announces nothing.
            ChannelListView._announce_dm(request, team, channel, everyone=not withheld)

        return Response(
            {
                "channel": ChannelSerializer(channel, context={"request": request}).data,
                **only_requester,
            },
            status=status.HTTP_201_CREATED,
        )

    @staticmethod
    def _announce_dm(request, team, channel, *, everyone):
        """Tell the open apps of the people who gained this DM (MIP-1722): both sides, or only
        the requester when they alone got it back. Not when the call is the one genos-sockets'
        own `channel.create` handler makes: that handler broadcasts `channel.created` itself."""
        if announced_by_sockets(request):
            return
        people = chat_member_rows(channel)
        if not everyone:
            people = people.filter(user_id=request.user.id)
        push_channel_appeared(
            user_ids=people.values_list("user_id", flat=True),
            team_id=team.team_id,
            channel_id=channel.id,
            kind=ChannelKind.DM,
        )

    @staticmethod
    def _create_group(request, team, kind, body):
        """GM/MDM create. Accepts an arbitrary member list.

        `is_external: true` (GM only) makes a cross-team chat. It forces
        `is_private` on and takes `guest_team_ids`: connected teams that
        are offered access in the same call, so creating an external chat
        is one round trip rather than create-then-share. Offering is
        owner/editor-only and requires an active connection, both enforced
        by `offer_grant` — creating the empty channel is not, because an
        external chat with no grants shares nothing with anybody.

        `member_user_ids` stays host-side either way. The host puts its own
        people in; each guest team's managers then admit their own, which
        is the whole point of the delegation model and is deliberately not
        something the host can do on their behalf.
        """
        # `.strip()` below is an AttributeError for a title that is not text.
        refusal = refuse_non_string_fields(body, "title")
        if refusal:
            return refusal
        title = (body.get("title") or "").strip()
        is_external = bool(body.get("is_external", False))
        is_private = bool(body.get("is_private", False))
        is_hidden = body.get("is_hidden", False)
        if not isinstance(is_hidden, bool):
            return Response(
                {"error": "is_hidden must be true or false."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        profile_image_url = body.get("profile_image_url") or ""
        member_user_ids = body.get("member_user_ids") or []
        guest_team_ids = body.get("guest_team_ids") or []

        if kind == ChannelKind.GM and not title:
            return Response(
                {"error": "title is required for GM."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(member_user_ids, list):
            return Response(
                {"error": "member_user_ids must be a list."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if is_external:
            if kind != ChannelKind.GM:
                return Response(
                    {"error": "Only a group message can be external."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not isinstance(guest_team_ids, list):
                return Response(
                    {"error": "guest_team_ids must be a list."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # Never optional. A public external channel could be
            # self-joined by every member of the host team
            # (`ChannelJoinView`), which is access no grant approved — and
            # the guest side would have no way to know it happened.
            is_private = True
        if is_hidden and (kind != ChannelKind.GM or not is_private):
            return Response(
                {"error": "Only a private group message can be hidden."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Validate member ids exist; collapse duplicates and drop the
        # creator if accidentally included (we add them separately as
        # owner).
        unique_member_ids = {str(m) for m in member_user_ids if m} - {str(request.user.id)}
        # A mention group picked for a multi-person DM is expanded ONCE, here: no link is kept
        # (MIP-2939, decision C). Ignored while the links switch is off for the team.
        group_ids = body.get("member_group_ids") or []
        if (
            kind == ChannelKind.MDM
            and isinstance(group_ids, list)
            and group_ids
            and links_enabled(team.team_id)
            and not is_guest(team.team_id, request.user.id)
        ):
            unique_member_ids, refusal_text = group_links.expand_for_mdm(
                team.team_id,
                [g for g in (as_int(x) for x in group_ids) if g is not None],
                request.user.id,
                unique_member_ids,
                limit=MDM_MAX_MEMBERS,
            )
            if refusal_text:
                return Response(
                    {"error": refusal_text, "code": MDM_LIMIT_CODE},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            unique_member_ids = unique_member_ids - {str(request.user.id)}
        members = _users_in_team(unique_member_ids, team.team_id)
        if members is None:
            # One or more ids were unknown, malformed, or named somebody
            # outside this team — all the same 404, so the endpoint can't
            # be used to test whether a user id exists.
            return Response(
                {"error": "One or more member_user_ids not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        # The creator counts towards the limit (MIP-2549).
        if kind == ChannelKind.MDM and len(unique_member_ids) + 1 > MDM_MAX_MEMBERS:
            return _mdm_full_response()

        try:
            with transaction.atomic():
                channel = Channel.objects.create(
                    team=team,
                    kind=kind,
                    title=title,
                    is_private=is_private,
                    is_hidden=is_hidden,
                    is_external=is_external,
                    profile_image_url=profile_image_url,
                    owner=request.user,
                )
                ChannelMember.objects.create(channel=channel, user=request.user, role="owner")
                for m in members:
                    ChannelMember.objects.create(channel=channel, user=m, role="member")
                # Each offer locks a connection; one order for everyone who takes several.
                for guest_team_id in sorted(
                    {str(g) for g in guest_team_ids if g},
                    key=lambda g: normalize_team_pair(team.team_id, g),
                ):
                    # Each offer also puts an invitation in that team
                    # owner's inbox — inside `offer_grant`, so a chat can
                    # never name a team that was never told about it.
                    offer_grant(
                        owner_team_id=team.team_id,
                        guest_team_id=guest_team_id,
                        object_type=ExternalGrant.ObjectType.CHANNEL,
                        object_id=channel.id,
                        role_ceiling=body.get("role_ceiling") or "editor",
                        actor=request.user,
                    )
                # MIP-1719: tell the members' open apps. The app's own create goes through the
                # sockets `channel.create` handler, which broadcasts `channel.created` itself and
                # says so with a header; any other caller (a plain REST client) has no handler to
                # announce its chat, so this does. Inside the transaction, so a rollback (the
                # grant error below) announces nothing.
                if not announced_by_sockets(request):
                    push_channel_appeared(
                        user_ids=chat_member_rows(channel).values_list("user_id", flat=True),
                        team_id=team.team_id,
                        channel_id=channel.id,
                        kind=kind,
                    )
        except ExternalGrantError as exc:
            # Rolled back with the channel: a half-created external chat
            # that named a team it never actually offered access to would
            # look shared and be nothing of the kind.
            return Response({"error": exc.code}, status=_grant_error_status(exc))

        return Response(
            {"channel": ChannelSerializer(channel, context={"request": request}).data},
            status=status.HTTP_201_CREATED,
        )


class ChannelIdsView(AuthenticatedAPIView):
    """GET /api/v3/channels/ids/

    The id and kind of every chat `GET /api/v3/channels/` would list, and nothing else
    (MIP-2884). genos-sockets asks for this at connect, only to join one room per chat: the full
    list also resolves unread counts, latest messages and rosters, which it threw away.
    Takes the same `team_id`, `include_archived` and `include_hidden` parameters; not paged.
    """

    def get(self, request):
        qs, _team_id = _listed_channels(
            request, user_channels_qs(request.user).select_related(None)
        )
        if qs is None:
            return Response({"channels": []})
        rows = qs.order_by("id").values_list("id", "kind")
        return Response({"channels": [{"id": str(pk), "kind": kind} for pk, kind in rows]})


class ChannelDetailView(AuthenticatedAPIView):
    """GET /api/v3/channels/{channel_id}/

    Returns a single channel's metadata + member list. Used when the
    frontend opens a specific channel and needs the title/avatar/member
    list to render the header. Messages are fetched separately via the
    messages-delta endpoint.
    """

    def get(self, request, channel_id):
        channel = _get_channel_for_user(channel_id, request.user)

        # Attach the latest message + unread count for parity with list.
        cutoff = _history_cutoff(request.user)
        qs = _annotate_latest_and_unread(
            Channel.objects.filter(id=channel.id),
            request.user,
            cutoff,
            block_effects.blocked_ids(request.user.id),
        )
        annotated = qs.first()
        if annotated and annotated._latest_seq is not None:
            latest = MessageSerializer.annotate_task_comment_count(
                Message.seen_by(request.user.id)
                .filter(
                    channel_id=channel.id,
                    seq=annotated._latest_seq,
                )
                .select_related("sender", "channel", "task", "task__project")
                .prefetch_related(
                    "reactions__user", "mentions", attachments_prefetch(reader_id=request.user.id)
                )
            ).first()
            channel._latest_message = latest
            # `_unread_count` is the exact correlated-COUNT annotation from
            # `_annotate_latest_and_unread` (no longer a seq difference).
            channel._unread_count = annotated._unread_count
        else:
            channel._latest_message = None
            channel._unread_count = 0

        members = chat_member_rows(channel).select_related("user")

        return Response(
            {
                "channel": ChannelSerializer(
                    channel,
                    context={"request": request, "mention_viewer_id": request.user.id},
                ).data,
                "members": ChannelMemberSerializer(members, many=True).data,
            }
        )

    def patch(self, request, channel_id):
        """Update channel metadata (title, profile image, visibility, owner).

        Authorization: only the channel owner can change metadata.
        DM channels cannot be renamed/customized (their identity is
        the user pair). PM channels have their title/avatar mirrored
        from the underlying ProjectMaster, so a direct channel write
        would desync; a `title`-only PM patch instead DELEGATES to the
        project rename (same owner + collision rules as
        `ProjectMasterView.put`) and lets the
        `_ensure_pm_channel_for_project` signal mirror it back. This
        gives PM renames the same live `channel.updated` broadcast
        path as GM renames (the sockets `channel.update` proxy calls
        this view) — without it, other members' sidebars kept the old
        project name until a full reload. Any other field on a PM
        channel is still rejected with "edit the project instead".

        Body (any subset, all optional):
            {
              "title": "<str>",              # max 80 chars
              "profile_image_url": "<str>",  # max 512 chars
              "is_private": <bool>,
              "is_hidden": <bool>,           # needs is_private; making the
                                             # chat public clears it.
              "owner_user_id": "<uuid>"      # transfer ownership; the
                                             # target must be a current
                                             # non-deleted member.
            }

        Unknown fields are silently ignored. Empty body returns the
        existing channel unchanged.

        Owner-transfer semantics: setting `owner_user_id` updates the
        channel's `owner` FK AND demotes the requester's
        `ChannelMember.role` to "member" while promoting the target's
        to "owner". The change is atomic — if any step fails the whole
        patch rolls back.
        """
        channel = _get_channel_for_user(channel_id, request.user)
        if res := archived_channel_response(channel):
            return res
        if channel.kind == ChannelKind.DM:
            return Response(
                {"error": "DM channels cannot be renamed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if channel.kind == ChannelKind.PM:
            return self._patch_pm_title(request, channel)
        # Owner OR editor for ordinary metadata (title / image /
        # visibility). Ownership transfer, handled further down, stays
        # owner-only.
        # `actor_gm_role`: a group with no live owner is run by any host-side member (MIP-1550).
        actor_role = actor_gm_role(channel, request.user.id)
        if not can_manage(actor_role):
            return Response(
                {"error": "Only the channel owner or an editor can edit metadata."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Whitelist patchable fields so a misbehaving client can't write
        # arbitrary columns. `metadata` JSON pass-through would be next
        # to support if a feature ever needs it; punt for now.
        # An empty body is a valid patch (the channel comes back unchanged), so a body that
        # is not an object is refused rather than read as an empty one.
        refusal = refuse_non_object_body(request)
        if refusal:
            return refusal
        body = body_object(request)
        update_fields = []
        if "title" in body:
            refusal = refuse_non_string_fields(body, "title")
            if refusal:
                return refusal
            title = (body.get("title") or "").strip()
            if not title:
                return Response(
                    {"error": "title must be a non-empty string."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if len(title) > 80:
                return Response(
                    {"error": "title exceeds 80 chars."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            channel.title = title
            update_fields.append("title")
        if "profile_image_url" in body:
            refusal = refuse_non_string_fields(body, "profile_image_url")
            if refusal:
                return refusal
            url = body.get("profile_image_url") or ""
            if len(url) > 512:
                return Response(
                    {"error": "profile_image_url exceeds 512 chars."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            channel.profile_image_url = url
            update_fields.append("profile_image_url")
        if "description" in body:
            if channel.kind != ChannelKind.GM:
                return Response(
                    {"error": "Only group chats have a description."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            refusal = refuse_non_string_fields(body, "description")
            if refusal:
                return refusal
            description = (body.get("description") or "").strip()
            if len(description) > 280:
                return Response(
                    {"error": "description exceeds 280 chars."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            channel.description = description
            update_fields.append("description")
        if "is_private" in body:
            next_private = bool(body.get("is_private"))
            if channel.is_external and not next_private:
                # A public external chat would be self-joinable by the
                # whole host team (`ChannelJoinView`), handing out access
                # no grant ever approved — and the guest side would never
                # see it happen.
                return Response(
                    {"error": "An external chat must stay private."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            channel.is_private = next_private
            update_fields.append("is_private")
            if not next_private and channel.is_hidden:
                # Making a chat public also unhides it (MIP-1699).
                channel.is_hidden = False
                update_fields.append("is_hidden")
        if "is_hidden" in body:
            next_hidden = body.get("is_hidden")
            if not isinstance(next_hidden, bool):
                return Response(
                    {"error": "is_hidden must be true or false."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if next_hidden and not channel.is_private:
                return Response(
                    {"error": "Only a private group can be hidden."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if channel.is_hidden != next_hidden:
                channel.is_hidden = next_hidden
                if "is_hidden" not in update_fields:
                    update_fields.append("is_hidden")
        new_owner_user_id = body.get("owner_user_id") if "owner_user_id" in body else None
        if "owner_user_id" in body:
            # The outer gate now admits editors; ownership itself must
            # not. Without this an editor could hand the channel away.
            if actor_role != OWNER:
                return Response(
                    {"error": "Only the channel owner can transfer ownership."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if not new_owner_user_id:
                return Response(
                    {"error": "owner_user_id must be a non-empty user id."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # A member running a group with no live owner may take it (MIP-1550); only the real
            # owner "transfers" to themselves for nothing.
            if str(new_owner_user_id) == str(request.user.id) and (
                str(channel.owner_id) == str(request.user.id)
            ):
                return Response(
                    {"error": "owner_user_id matches the current owner — no transfer needed."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                new_owner = User.objects.get(id=new_owner_user_id)
            # DjangoValidationError, not ValueError, is what a malformed
            # UUID actually raises — the `ValueError` here never fired.
            # (No ACL change needed: the incoming owner is separately
            # required to be an active ChannelMember just below.)
            except (User.DoesNotExist, DjangoValidationError):
                return Response(
                    {"error": "owner_user_id not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            # The incoming owner must be a current (non-deleted) member.
            # We don't auto-add them — the caller should run add-member
            # first if needed.
            new_owner_membership = ChannelMember.objects.filter(
                channel=channel,
                user=new_owner,
                is_deleted=False,
            ).first()
            if not new_owner_membership:
                return Response(
                    {"error": "owner_user_id is not a current member of this channel."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            channel.owner = new_owner
            update_fields.append("owner")

        with transaction.atomic():
            if update_fields:
                update_fields.append("ts_updated_at")
                channel.save(update_fields=update_fields)
            # Role swap happens inside the same transaction so the
            # roster never has two owners (or zero) between writes.
            if new_owner_user_id and "owner_user_id" in body:
                ChannelMember.objects.filter(
                    channel=channel,
                    user_id=request.user.id,
                    is_deleted=False,
                ).update(role="member")
                ChannelMember.objects.filter(
                    channel=channel,
                    user_id=new_owner_user_id,
                    is_deleted=False,
                ).update(role="owner")

        return Response({"channel": ChannelSerializer(channel, context={"request": request}).data})

    def _patch_pm_title(self, request, channel):
        """Title-only PM patch: rename the backing PROJECT, not the channel.

        The PM channel's title mirrors `ProjectMaster.project_name` (kept
        in sync by `_ensure_pm_channel_for_project`), so the rename is
        applied to the project with the same rules as
        `ProjectMasterView.put`: owner or editor, non-empty, unique
        within the team, not archived. The signal mirrors the new name back onto the
        channel, and the refreshed channel is returned in the standard
        `{channel}` shape so the sockets proxy broadcasts
        `channel.updated` exactly as it does for a GM rename.
        """
        from origin.models.project.prj_models import ProjectMaster  # noqa: PLC0415

        body = body_object(request)
        extra_fields = set(body.keys()) - {"title"}
        if extra_fields or "title" not in body:
            return Response(
                {
                    "error": (
                        "PM channels mirror the project's metadata; only `title` "
                        "can be patched (it renames the project). Edit the "
                        "project for anything else."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        refusal = refuse_non_string_fields(body, "title")
        if refusal:
            return refusal
        title = (body.get("title") or "").strip()
        if not title:
            return Response(
                {"error": "title must be a non-empty string."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project = ProjectMaster.objects.filter(project_id=channel.project_id).first()
        if project is None:
            return Response(
                {"error": "Backing project not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not can_manage(resolve_project_role(project, request.user.id)):
            return Response(
                {"error": "Only the project owner or an editor can edit the project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            # post_save → _ensure_pm_channel_for_project mirrors the name onto Channel.title.
            set_project_name(project, title, request.user.id)
        except ProjectRefused as refused:
            return Response({"error": refused.message}, status=refused.status)
        channel.refresh_from_db()
        return Response({"channel": ChannelSerializer(channel, context={"request": request}).data})

    def delete(self, request, channel_id):
        """DELETE /api/v3/channels/{channel_id}/?mode=soft|hard  (MIP-1705)

        Delete a GROUP chat. Only its owner may (an editor cannot, and a group with no live owner
        is not run by "any member" here: deleting is the one act that must have a name behind
        it). Someone outside the chat gets the same 404 as for a chat that does not exist.

        `mode=soft` (the default) hides the chat everywhere and keeps every row, so it can be put
        back; `mode=hard` removes the messages, files and the chat for good. What each takes, and
        what stays (the chat's notes) in both, is in `services/channel_delete.py`.
        """
        channel = _get_channel_for_user(channel_id, request.user)
        if channel.kind != ChannelKind.GM:
            return Response(
                {"error": "Only a group chat can be deleted.", "code": "not_a_group"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Strictly the owner: `resolve_gm_role`, not `actor_gm_role`, which would let any host
        # member act on a group whose owner is gone.
        if resolve_gm_role(channel, request.user.id) != OWNER:
            return Response(
                {"error": "Only the channel owner can delete it.", "code": "not_owner"},
                status=status.HTTP_403_FORBIDDEN,
            )
        mode = (request.query_params.get("mode") or SOFT).lower()
        if mode not in MODES:
            return Response(
                {"error": f"mode must be one of {', '.join(MODES)}.", "code": "bad_mode"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            report = delete_group_chat(channel, mode=mode, request=request)
        except ChannelDeleteError as exc:
            return Response(
                {"error": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST
            )
        return Response(
            {
                "deleted": True,
                "mode": report.mode,
                "messagesDeleted": report.messages_deleted,
            },
            status=status.HTTP_200_OK,
        )


class ChannelMembersView(AuthenticatedAPIView):
    """GET /api/v3/channels/{channel_id}/members/      member roster
    POST /api/v3/channels/{channel_id}/members/      add member(s)

    Per-member removal uses the sibling `ChannelMemberDetailView` at
    `/{channel_id}/members/{user_id}/`. DM channels cannot grow beyond
    the original pair, so POST is rejected for kind=1.
    """

    def get(self, request, channel_id):
        # Membership check + 404 leak prevention via _get_channel_for_user.
        channel = _get_channel_for_user(channel_id, request.user)
        members = chat_member_rows(channel).select_related("user")
        return Response({"members": ChannelMemberSerializer(members, many=True).data})

    def post(self, request, channel_id):
        """Add one or more members to a GM/MDM channel.

        Request body: {"user_ids": ["<uuid>", ...]}.

        Idempotent: a user already in the channel (active or soft-deleted)
        gets their row re-activated, not duplicated. DM channels return
        400 because their member set is fixed by ChannelDirectPair.
        """
        channel = _get_channel_for_roster_admin(channel_id, request.user)
        if channel.kind == ChannelKind.DM:
            return Response(
                {"error": "Cannot add members to a DM channel."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if channel.kind == ChannelKind.PM:
            # PM membership mirrors ProjectMembers via a signal — direct
            # adds are not supported. Keep the 400 explicit so the FE
            # gets a clear error rather than a silent no-op.
            return Response(
                {"error": "PM channel membership is managed via the project."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not channel.is_external and (
            res := view_only_channel_response(channel, request.user.id)
        ):
            return res

        body = body_object(request)
        user_ids = body.get("user_ids") or []
        if not isinstance(user_ids, list) or not user_ids:
            return Response(
                {"error": "user_ids must be a non-empty list."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        unique_ids = {str(u) for u in user_ids if u}
        # Scoped to the CHANNEL's team, not the caller's: the caller is
        # already verified as a member of this channel, and the channel
        # is what the new members are being added to. Passing the channel
        # also admits guest-team people holding a grant on it.
        users = _users_in_team(
            unique_ids, channel.team_id, channel if channel.is_external else None
        )
        if users is None:
            return Response(
                {"error": "One or more user_ids not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            with transaction.atomic():
                # All or nothing: a list that would pass the limit adds nobody (MIP-2549).
                if not has_room_for(channel, [u.id for u in users]):
                    return _mdm_full_response()
                # Who is in the chat NOW: of the people this call writes, only those who are
                # not are gaining it (a re-add of a live member changes nothing for them).
                already_in = set(chat_member_rows(channel).values_list("user_id", flat=True))
                added = self._add_members(channel, users, request.user)
                # Invited by hand: a group link keeps them and may re-add them (MIP-2939).
                for m in added:
                    group_links.mark_by_hand("channel", channel.id, m.user_id)
        except ExternalGrantError as exc:
            return Response({"error": exc.code}, status=_grant_error_status(exc))
        except PermissionError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_403_FORBIDDEN)

        # MIP-1722: tell ONLY the people who gained the chat. A refused add returned above and
        # announces nothing. Not when genos-sockets' own `channel.member.add` handler made this
        # call: it sends `channel.created` to each added person itself.
        if not announced_by_sockets(request):
            push_channel_appeared(
                user_ids=[m.user_id for m in added if m.user_id not in already_in],
                team_id=channel.team_id,
                channel_id=channel.id,
                kind=channel.kind,
            )

        return Response(
            {"members": ChannelMemberSerializer(added, many=True).data},
            status=status.HTTP_201_CREATED,
        )

    @staticmethod
    def _add_members(channel, users, actor):
        """Write the membership rows, routing external adds through the grant.

        On an external chat the two kinds of member have different rules,
        and running them through one code path is what would lose the
        distinction:

        * A **host-team** person is ordinary channel management, so the
          actor has to belong to the host team. Otherwise a guest-team
          manager could staff the host's own chat.
        * A **guest-team** person goes through
          `add_external_participants`, which is where "only a manager of
          THAT guest team, only their own members, never above the grant's
          ceiling" is enforced. Re-implementing those three checks here is
          exactly how they would drift apart.

        An internal channel keeps its original behaviour untouched: any
        member may add any teammate (a multi-person DM up to its limit, checked
        by the caller).
        """
        if not channel.is_external:
            with transaction.atomic():
                return [
                    ChannelMember.objects.update_or_create(
                        channel=channel,
                        user=u,
                        defaults={"is_deleted": False, "role": "member"},
                    )[0]
                    for u in users
                ]

        added = []
        with transaction.atomic():
            # All the chat's shares before the first row, so none can end under this add.
            lock_shares(active_grants_for_object(ExternalGrant.ObjectType.CHANNEL, channel.id))
            host_side, external = [], {}
            for u in users:
                grant = grant_admitting(ExternalGrant.ObjectType.CHANNEL, channel.id, u.id)
                if grant:
                    external.setdefault((str(grant.guest_team_id), grant), []).append(u)
                    continue
                # `_users_in_team` admitted them by a share that has since ended.
                if not belongs_without_a_share(channel.team_id, u.id):
                    raise ExternalGrantError("not_active")
                host_side.append(u)

            if host_side and not is_team_member(channel.team_id, actor.id):
                raise PermissionError("Only a member of the host team can add its people.")

            for u in host_side:
                obj, _created = ChannelMember.objects.update_or_create(
                    channel=channel,
                    user=u,
                    defaults={"is_deleted": False, "role": "member"},
                )
                added.append(obj)
            # One guest team after another, so that membership rows are locked in one order.
            for (_team_id, grant), people in sorted(external.items(), key=lambda item: item[0][0]):
                # Writes the ChannelMember rows itself, at the clamped role.
                add_external_participants(grant, [u.id for u in people], actor)
                added.extend(ChannelMember.objects.get(channel=channel, user=u) for u in people)
        return added


_DIRECTORY_PAGE_DEFAULT = 24
_DIRECTORY_PAGE_MAX = 50


class ChannelDirectoryView(AuthenticatedAPIView):
    """GET /api/v3/channels/directory/?team_id=&q=&limit=&offset= (MIP-1694)

    The team's public group chats, for browsing. "Public" is `is_private=False`; external,
    deleted and archived chats are never listed, nor is any other kind. Team members only: a
    guest or an outsider gets the 404 a missing team gets, so the list cannot be used to learn
    that a team or a chat exists. Joining stays on `ChannelJoinView`.
    """

    def get(self, request):
        team_id = request.GET.get("team_id")
        if not team_id:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if refused := require_team_member_or_response(request.user, team_id):
            return refused

        qs = Channel.objects.filter(
            team_id=team_id,
            kind=ChannelKind.GM,
            is_private=False,
            is_external=False,
            is_deleted=False,
            archived_at__isnull=True,
        )
        q = (request.GET.get("q") or "").strip()[:100]
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(description__icontains=q))
        total = qs.count()
        try:
            limit = max(
                1, min(int(request.GET.get("limit", _DIRECTORY_PAGE_DEFAULT)), _DIRECTORY_PAGE_MAX)
            )
        except (TypeError, ValueError):
            limit = _DIRECTORY_PAGE_DEFAULT
        try:
            offset = max(0, int(request.GET.get("offset", 0)))
        except (TypeError, ValueError):
            offset = 0
        live = ChannelMember.objects.filter(
            channel=OuterRef("pk"), is_deleted=False, user__is_system_user=False
        )
        rows = list(
            qs.annotate(
                _member_count=Subquery(
                    live.order_by().values("channel").annotate(n=Count("pk")).values("n")[:1],
                    output_field=IntegerField(),
                ),
                _is_joined=Exists(
                    ChannelMember.objects.filter(
                        channel=OuterRef("pk"), user=request.user, is_deleted=False
                    )
                ),
                _sort=Lower("title"),
            ).order_by("_sort", "id")[offset : offset + limit]
        )
        return Response(
            {
                "results": [
                    {
                        "id": str(c.id),
                        "title": c.title,
                        "description": c.description,
                        "profileImageUrl": c.profile_image_url or None,
                        "memberCount": c._member_count or 0,
                        "isJoined": c._is_joined,
                        "tsCreated": c.ts_created_at,
                    }
                    for c in rows
                ],
                "total": total,
                "hasMore": offset + len(rows) < total,
            }
        )


class ChannelJoinView(AuthenticatedAPIView):
    """POST /api/v3/channels/{channel_id}/join/

    Self-service join for a PUBLIC GM. Lets any member of the channel's
    team add *themselves* to an open (non-private) group message — the
    path the chat-search box uses when a user clicks a public GM they
    aren't a member of yet.

    Deliberately separate from `ChannelMembersView.post` (which adds
    *other* users and is membership-gated via `_get_channel_for_user`,
    so it 404s for the very caller here — a non-member). This view scopes
    by *team* membership instead and is constrained to public GMs:

      - kind != GM            -> 400 (DMs/MDMs/PMs aren't open-join).
      - is_private == True    -> 403 (private GMs require the owner-
                                 approval request flow, not self-join).
      - requester not in team -> 404 (don't leak channel existence).

    Idempotent: re-joining (or re-activating a previously-removed
    membership) returns 200 with the existing row rather than erroring.
    """

    def post(self, request, channel_id):
        # Team-scoped lookup (NOT membership-scoped): the whole point is
        # to let a non-member join. 404 hides existence on any miss.
        try:
            channel = Channel.objects.select_related("team", "owner").get(
                id=channel_id, is_deleted=False
            )
        except Channel.DoesNotExist:
            raise Http404("Channel not found.")

        # Requester must belong to the channel's team: the same 404 on a miss,
        # so we don't leak the channel's existence to outsiders.
        if refused := require_team_member_or_response(request.user, channel.team_id):
            return refused

        if channel.kind != ChannelKind.GM:
            # A chat the caller is not in answers as a missing one (MIP-1502): a different
            # answer for a real PM / DM / MDM id would tell any teammate which ids exist.
            if not is_chat_member(channel.id, request.user.id):
                raise Http404("Channel not found.")
            return Response(
                {"error": "Only group messages support self-join."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if channel_hidden_from(channel, request.user.id):
            # A hidden group does not admit it exists (MIP-1699).
            raise Http404("Channel not found.")
        # MIP-1694: an archived chat is read-only and an external one is admitted by grant only;
        # neither is open to a self-join, whatever the directory lists.
        if channel.archived_at is not None or channel.is_external:
            return Response(
                {"error": "This group cannot be joined."}, status=status.HTTP_403_FORBIDDEN
            )
        if channel.is_private:
            return Response(
                {"error": "This group is private; request access from the owner."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Idempotent: a brand-new join creates the row; a user who had
        # previously left (soft-deleted membership) gets it re-activated.
        was_member = ChannelMember.objects.filter(
            channel=channel, user=request.user, is_deleted=False
        ).exists()
        member, _created = ChannelMember.objects.update_or_create(
            channel=channel,
            user=request.user,
            defaults={"is_deleted": False, "role": "member"},
        )
        group_links.mark_by_hand("channel", channel.id, request.user.id)

        # MIP-1722: the joiner's OTHER devices learn of the chat now (this one has the response).
        # Not for a re-join of a chat they are already in, and not when genos-sockets' own
        # `channel.join` handler made this call: it sends `channel.created` to the joiner itself.
        if not was_member and not announced_by_sockets(request):
            push_channel_appeared(
                user_ids=[request.user.id],
                team_id=channel.team_id,
                channel_id=channel.id,
                kind=channel.kind,
            )

        return Response(
            {
                "channel": ChannelSerializer(channel, context={"request": request}).data,
                "member": ChannelMemberSerializer(member).data,
            },
            status=status.HTTP_200_OK,
        )


class ChannelMemberDetailView(AuthenticatedAPIView):
    """DELETE /api/v3/channels/{channel_id}/members/{user_id}/

    Remove a member from a channel (soft-delete the ChannelMember row).
    DM channels reject removal — the pair is fixed; if a user wants to
    "leave" a DM the FE just hides it client-side. PM removal mirrors
    ProjectMembers via a signal, not direct API.

    Authorization: a member can always remove themselves; the channel
    owner can remove anyone. Otherwise 403.
    """

    def patch(self, request, channel_id, user_id):
        """Set this member's permission role (editor / viewer).

        Owner or editor may call it. Two invariants mirror the Team and
        Project endpoints: the target must not be the channel owner
        (that's a transfer, handled by `ChannelDetailView.patch`), and
        the new role must be assignable — never owner.

        Roles are written into the EXISTING `ChannelMember.role` column
        via the vocabulary mapping in `services/member_roles.py`
        (editor -> "admin", viewer -> "member"), so no migration and no
        change to the messaging write paths.

        PM channels are rejected: their membership mirrors
        `ProjectMembers`, so the project is the one place a PM role is
        set (`/api/v2/project/member-role/`). Allowing both would create
        two sources of truth for the same person.
        """
        channel = _get_channel_for_user(channel_id, request.user)
        if channel.kind == ChannelKind.DM:
            return Response(
                {"error": "DM channels have no roles."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if channel.kind == ChannelKind.PM:
            return Response(
                {"error": "PM channel roles are managed via the project."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if channel.kind == ChannelKind.MDM:
            # Only its creator removes people (MIP-2549), so there is no role to hand out.
            return Response(
                {"error": "A multi-person DM has no member roles."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not can_manage(actor_gm_role(channel, request.user.id)):
            return Response(
                {"error": "Only the channel owner or an editor can change member roles."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := view_only_channel_response(channel, request.user.id):
            return res

        member_role = body_object(request).get("member_role")
        if not is_assignable(member_role):
            return Response(
                {"error": f"member_role must be one of {list(ASSIGNABLE_ROLES)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if channel.owner_id is not None and str(channel.owner_id) == str(user_id):
            return Response(
                {
                    "error": "The channel owner's role cannot be changed. "
                    "Transfer ownership instead."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            member = ChannelMember.objects.get(channel=channel, user_id=user_id, is_deleted=False)
        except ChannelMember.DoesNotExist:
            raise Http404("Member not found.")

        member.role = member_role_to_channel_role(member_role)
        member.save(update_fields=["role", "ts_updated_at"])

        return Response(ChannelMemberSerializer(member).data, status=status.HTTP_200_OK)

    def delete(self, request, channel_id, user_id):
        channel = _get_channel_for_roster_admin(channel_id, request.user)
        if channel.kind == ChannelKind.DM:
            return Response(
                {"error": "Cannot remove members from a DM channel."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if channel.kind == ChannelKind.PM:
            return Response(
                {"error": "PM channel membership is managed via the project."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        is_self = str(user_id) == str(request.user.id)
        # On an external chat, a guest team's owner/editor may also pull
        # one of their OWN people out — that is the other half of running
        # your own roster, and without it a guest team could add someone
        # and then have to ask the host to remove them.
        grant = (
            grant_admitting(ExternalGrant.ObjectType.CHANNEL, channel.id, user_id)
            if channel.is_external
            else None
        )
        actor_role = resolve_gm_role(channel, request.user.id)
        # Anyone may leave a multi-person DM, its creator too (MIP-2549): there is no transfer
        # screen for one, so the chat is handed on below instead.
        if is_self and actor_role == OWNER and channel.kind != ChannelKind.MDM:
            # The page hides Leave for the owner; the server now refuses it too, as it does
            # for a team and a project: an ownerless channel has nobody to manage it.
            return Response(
                {"error": "The channel owner cannot leave. Transfer ownership first."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        manager_may_remove = False
        # Taking out someone else: a group with no live owner is run by any host-side member
        # (MIP-1550). Leaving, above, keeps the real owner only.
        actor_role = actor_gm_role(channel, request.user.id)
        # In a multi-person DM only the creator takes someone else out (MIP-2549); when the
        # creator's account is gone, any host-side member may.
        if (
            channel.kind == ChannelKind.MDM
            and owner_is_gone(channel)
            and host_side_member(channel, request.user.id)
        ):
            actor_role = OWNER
        if not is_self and can_manage(actor_role):
            # Taking out SOMEONE ELSE follows `can_remove_member` (MIP-1371): the owner removes
            # anyone but themselves, an editor only viewers. This used to let an editor remove
            # the channel owner or another editor. Leaving (yourself) is unchanged.
            if can_remove_member(
                actor_role, resolve_gm_role(channel, user_id)
            ) and not is_view_only_channel(channel, request.user.id):
                manager_may_remove = True
            elif grant is None:
                return Response(
                    {
                        "error": "Only the channel owner can remove an editor, and the owner "
                        "cannot be removed."
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            # else: on a shared chat the admitting grant decides below. A guest team's manager
            # may pull one of their OWN people even when, at the editor ceiling, both are
            # channel editors; the rule above is for the chat's own roster.
        if not (is_self or manager_may_remove):
            if grant is None:
                return Response(
                    {"error": "Only the channel owner or an editor can remove other members."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            try:
                with transaction.atomic():
                    # Shares before the request: the lock order in `services/external_grants`.
                    lock_shares(
                        active_grants_for_object(ExternalGrant.ObjectType.CHANNEL, channel.id)
                    )
                    if channel.kind == ChannelKind.GM:
                        withdraw_group_join_requests(channel.team_id, user_id, channel.id)
                    removed = remove_external_participants(grant, [user_id], request.user)
                    if not removed:
                        transaction.set_rollback(True)
            except ExternalGrantError as exc:
                return Response({"error": exc.code}, status=_grant_error_status(exc))
            if (
                not removed
                and not ChannelMember.objects.filter(channel=channel, user_id=user_id).exists()
            ):
                raise Http404("Member not found.")
            return Response(status=status.HTTP_204_NO_CONTENT)

        try:
            member = ChannelMember.objects.get(channel=channel, user_id=user_id)
        except ChannelMember.DoesNotExist:
            raise Http404("Member not found.")
        if member.is_deleted:
            # Already gone — 204 anyway for idempotency.
            return Response(status=status.HTTP_204_NO_CONTENT)

        hands_on = channel.kind == ChannelKind.MDM and str(channel.owner_id) == str(user_id)
        with transaction.atomic():
            # First: an approval holds its request's lock while it grants.
            if channel.kind == ChannelKind.GM:
                withdraw_group_join_requests(channel.team_id, user_id, channel.id)
            member.is_deleted = True
            member.save(update_fields=["is_deleted", "ts_updated_at"])
            # Left or taken out by hand: a group link does not put them back (MIP-2939).
            group_links.mark_excluded("channel", channel.id, user_id)
            if hands_on:
                reassign_owner_after_leave(channel, user_id)
        if hands_on:
            # The others' open apps re-read their list and learn who the creator is now.
            push_channel_appeared(
                user_ids=chat_member_rows(channel).values_list("user_id", flat=True),
                team_id=channel.team_id,
                channel_id=channel.id,
                kind=channel.kind,
            )
        # Leaving ends the roles the chat's membership wrote on its notes (MIP-1482).
        revoke_membership_roles(
            user_id=user_id, channel_id=channel.id, joined_at=member.ts_joined_at
        )
        # Their open sockets leave the chat's room now (MIP-1371), whether someone removed them
        # or they left: a second tab or device kept receiving otherwise (MIP-2706).
        push_membership_removed(
            user_id=user_id,
            team_id=channel.team_id,
            scope="channel",
            channels=[(int(channel.kind), str(channel.id))],
        )
        huddles.after_access_lost([user_id])
        if manager_may_remove:
            # A removal by someone else leaves a trace (MIP-1371); leaving does not.
            record_security_event(
                SecurityAction.MEMBER_REMOVED,
                request=request,
                team_id=channel.team_id,
                target_type="user",
                target_id=user_id,
                target_label=user_label(user_id),
                metadata={
                    "via": "removed",
                    "scope": "chat",
                    "channel_id": str(channel.id),
                    "channel": channel.title,
                },
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


class ChannelProfileImageView(AuthenticatedAPIView):
    """PUT /api/v3/channels/{channel_id}/profile/image/

    Upload a new profile image for a GM/MDM channel. Mirrors the legacy
    `TeamProfileImageView` / `UserProfileImageView` patterns: multipart
    body with a single `profile_image` file field; on success returns
    the updated channel row so callers can read `profile_image_url`
    directly.

    Authorization: only the channel owner can change the avatar. DM
    channels have no avatar (identity is the user pair). PM channels
    mirror the project avatar — edit via the project profile flow.

    Cross-tab refresh: this is a REST endpoint, so it doesn't fan out a
    `channel.updated` socket broadcast. Other open tabs see the new
    avatar on next `listChannels` or `syncChannel` refresh. The caller's
    own tab should invalidate `channelService.snapshot.channels` via
    `syncChannel` after upload — that's the established pattern.
    """

    parser_classes = [MultiPartParser]

    def put(self, request, channel_id):
        channel = _get_channel_for_user(channel_id, request.user)
        if channel.kind == ChannelKind.DM:
            return Response(
                {"error": "DM channels have no avatar."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if channel.kind == ChannelKind.PM:
            return Response(
                {"error": ("PM channels mirror the project avatar; edit the project instead.")},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not can_manage(actor_gm_role(channel, request.user.id)):
            return Response(
                {"error": "Only the channel owner or an editor can change the avatar."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_channel_response(channel, request.user.id):
            return res

        profile_image = request.FILES.get("profile_image")
        if profile_image is None:
            return Response(
                {"error": "profile_image is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Tier size limit, then a raster sniff; stored under a generated
        # name. See `upload_validation`.
        upload, res = check_image_upload(request.user, profile_image)
        if res:
            return res

        previous = channel.profile_image_file.name if channel.profile_image_file else ""

        # Django's storage layer resolves the final on-disk path. Read
        # `.name` after save to capture whatever it actually stored.
        channel.profile_image_file = upload.file
        channel.profile_image_size_bytes = upload.size_bytes
        channel.save(
            update_fields=["profile_image_file", "profile_image_size_bytes", "ts_updated_at"]
        )
        channel.profile_image_url = channel.profile_image_file.name
        channel.save(update_fields=["profile_image_url", "ts_updated_at"])
        stored_files.remove_replaced(previous)

        return Response(
            {"channel": ChannelSerializer(channel, context={"request": request}).data},
            status=status.HTTP_200_OK,
        )


class ChannelSharesView(AuthenticatedAPIView):
    """GET /api/v3/channels/{channel_id}/shares/ — the teams in this chat.

    Exists because the team-scoped `/api/v2/team/share/` cannot answer
    this question for the guest side. A guest participant reads the chat
    from the HOST team's shell, and they are not a member of the host
    team, so a team-scoped lookup keyed on the team they are currently
    viewing refuses them their own share. Keying on the channel instead
    lets both sides use one call.

    Read-only, and deliberately so: offering, revoking and changing a
    ceiling stay on `/api/v2/team/share/` (host managers), and the roster
    stays on this channel's own members endpoints. `canAdmit` tells the
    client which side of the share it is on so it can render the right
    affordances without guessing.
    """

    def get(self, request, channel_id):
        channel = _get_channel_for_roster_admin(channel_id, request.user)
        if not channel.is_external:
            return Response({"shares": []}, status=status.HTTP_200_OK)
        return Response(
            {
                "shares": visible_shares_for_object(
                    ExternalGrant.ObjectType.CHANNEL, channel.id, request.user
                )
            },
            status=status.HTTP_200_OK,
        )


# Cap inline editor uploads. Mirrors `MAX_ATTACHMENT_BYTES` in
# `message_views`; kept as a local constant to avoid a cross-view import.
MAX_INLINE_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MiB


class ChannelInlineUploadView(AuthenticatedAPIView):
    """POST /api/v3/channels/{channel_id}/uploads/

    Compose-time generic file uploader for the chat editors. BlockNote's
    `uploadFile` callback fires while the user is still composing — before
    any Message exists — so the message-scoped
    `/api/v3/messages/{id}/attachments/` route cannot serve it. This
    stores the file via the default storage backend (local disk in dev,
    S3 in prod — the same backend the FileField attachments use) WITHOUT
    creating a `MessageAttachment` row, and returns an absolute URL that
    the editor embeds as an image/file block in `Message.body` (a
    JSONField, so the URL round-trips verbatim). Restores the pre-v3
    behavior of the deleted `/api/v2/chat/attachment/` endpoint.

    Authorization: 404 (not 403) for non-members, matching the
    existence-hiding rule in `_get_channel_for_user`. Any channel member
    may upload (unlike the message-scoped endpoint, which is sender-only)
    because the file isn't yet tied to a message.

    Orphan files (the user abandons the draft) are possible and accepted —
    the legacy compose-time uploader had the same property.
    """

    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, channel_id):
        channel = _get_channel_for_user(channel_id, request.user)

        file = request.FILES.get("file")
        if file is None:
            return Response(
                {"error": "Missing multipart field 'file'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if res := archived_channel_response(channel, request.user.id):
            return res
        upload, res = check_attachment_upload(
            request.user, file, fallback_bytes=MAX_INLINE_UPLOAD_BYTES
        )
        if res:
            return res

        # Stored under its generated name; the editor keeps the original
        # name on the block it embeds. The channel-scoped prefix keeps
        # inline uploads grouped per chat.
        stored_name = default_storage.save(
            f"chats/{channel.id}/inline/{upload.file.name}", upload.file
        )
        url = request.build_absolute_uri(default_storage.url(stored_name))
        # Behind Railway's TLS-terminating proxy `request.scheme` is "http"
        # even though the public origin is "https", so build_absolute_uri
        # stamps an http:// URL. That URL is persisted verbatim into
        # Message.body, and the https SPA then can't fetch it (download) or
        # load it without a Mixed-Content warning (image). Trust the proxy's
        # forwarded scheme to fix it here, scoped to this one call site
        # rather than flipping request.is_secure() app-wide via
        # SECURE_PROXY_SSL_HEADER.
        if request.headers.get("X-Forwarded-Proto") == "https" and url.startswith("http://"):
            url = "https://" + url[len("http://") :]
        return Response({"url": url, **upload.said()}, status=status.HTTP_201_CREATED)
