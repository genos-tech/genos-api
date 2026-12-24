"""
Unified serializers for the new chat schema.

One canonical `MessageSerializer` for all channel kinds (DM=1, GM=2, PM=3,
MDM=4). PM-specific fields (taskId, displayId, taskStatus, taskCommentCount)
are top-level, derived off the `task` FK — the legacy `pm_serializers` vs
`dm_serializers` divergence (where PM had extra fields and DM/GM/MDM returned
slightly different timestamp shapes) does not exist here.

DRF's default DateTimeField already emits ISO 8601 strings, so no explicit
DATETIME_FORMAT setting is required. The legacy code's `str(msg.ts_sent_at)`
calls were a regression that this rewrite eliminates by going back to the
DRF default.
"""

from django.db.models import Count, IntegerField, OuterRef, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils.functional import cached_property
from rest_framework import serializers

from origin.models.chat.unified_models import (
    Activity,
    Channel,
    ChannelKind,
    ChannelMember,
    Flag,
    Message,
    MessageAttachment,
    MessageMention,
    MessagePin,
    MessageReaction,
    MessageReminder,
    Pin,
    ReadCursor,
)
from origin.services import (
    direct_chat_host,
    inbox_via,
    message_mention_view,
    message_tombstone,
    message_via,
)
from origin.services.member_roles import channel_role_to_member_role
from origin.services.mention_extractor import extract_mention_group_ids


class UserLiteSerializer(serializers.Serializer):
    """Compact user representation embedded in messages/reactions/etc.

    Mirrors the legacy wire shape so frontends rendering avatars don't
    need to re-fetch user info. Not a ModelSerializer because it draws
    from `CustomUser` but exposes a stable contract: just userId/name/
    email/avatar. Other fields (`tsLastSeen`, etc.) the legacy DM
    serializer returned as empty strings — keep them for compatibility
    while the FE finishes migrating.
    """

    userId = serializers.UUIDField(source="id", read_only=True)
    userName = serializers.CharField(source="username", read_only=True)
    userEmail = serializers.EmailField(source="email", read_only=True)
    avatarImgPath = serializers.CharField(source="profile_image_file_name", read_only=True)
    isSystemUser = serializers.BooleanField(source="is_system_user", read_only=True)


# The columns `UserLiteSerializer` reads, for a queryset that loads people only to send them: a
# whole user row decrypts every personal field it carries as it loads. ADDING A FIELD ABOVE? Add
# it here too, or each person is one more query.
USER_LITE_FIELDS = ("id", "username", "email", "profile_image_file_name", "is_system_user")


class MessageReactionSerializer(serializers.ModelSerializer):
    """One reaction row, embedded inside `MessageSerializer.reactions`.

    The legacy ReactionFact serializer keyed reactions by an integer
    `reaction_id` that auto-incremented per message. The new shape uses
    the row UUID directly — simpler and conflict-free.
    """

    id = serializers.UUIDField(read_only=True)
    user = UserLiteSerializer(read_only=True)
    emoji = serializers.CharField()
    tsSent = serializers.DateTimeField(source="ts_created_at", read_only=True)

    class Meta:
        model = MessageReaction
        fields = ["id", "user", "emoji", "tsSent"]


class MessageMentionSerializer(serializers.ModelSerializer):
    """One mention row.

    `viaGroup` is the UUID of a mention-group (`@engineering`, `@everyone`),
    null for direct `@user` mentions. The frontend uses this to render
    `@you via @engineering` in the inbox.
    """

    id = serializers.UUIDField(read_only=True)
    mentionedUserId = serializers.UUIDField(source="mentioned_user_id", read_only=True)
    viaGroupId = serializers.UUIDField(source="via_group_id", read_only=True, allow_null=True)
    tsCreated = serializers.DateTimeField(source="ts_created_at", read_only=True)

    class Meta:
        model = MessageMention
        fields = ["id", "mentionedUserId", "viaGroupId", "tsCreated"]


def attachments_prefetch(
    lookup: str = "attachments", reader_id=None, *, every_file=False
) -> Prefetch:
    """What every read path that serializes messages prefetches for their attachments (MIP-2729).

    `MessageAttachmentSerializer` reads each attachment's uploader, so a bare `"attachments"` prefetch left
    one query per attachment. This loads attachments and uploaders together, and only the columns the
    serializer reads (the uploader's email is encrypted: a whole user row would decrypt every personal
    field of every uploader). With `reader_id`, that person's own undelivered files are in it
    (`services/undelivered.py`). `lookup` is the path from the queryset's model, e.g. `message__attachments`.

    ADDING A FIELD TO `MessageAttachmentSerializer` or `UserLiteSerializer`? Add it here too: a field read
    that is not loaded is one query per attachment again (`test_chat_attachment_uploader_queries` fails).
    """
    rows = MessageAttachment.objects.all()
    if every_file:
        rows = MessageAttachment.all_rows.all()
    elif reader_id is not None:
        rows = MessageAttachment.all_rows.filter(Q(withheld=False) | Q(uploader_id=reader_id))
    return Prefetch(
        lookup,
        queryset=rows.select_related("uploader").only(
            "id",
            "message",
            "uploader",
            "file",
            "original_name",
            "mime",
            "size_bytes",
            "withheld",
            "ts_created_at",
            "uploader__id",
            "uploader__username",
            "uploader__email",
            "uploader__profile_image_file_name",
            "uploader__is_system_user",
        ),
    )


class MessageAttachmentSerializer(serializers.ModelSerializer):
    """One attachment row. The file URL is generated by DRF from the
    storage backend (S3 / disk / etc) at request time."""

    id = serializers.UUIDField(read_only=True)
    fileUrl = serializers.FileField(source="file", read_only=True)
    fileName = serializers.SerializerMethodField()
    mime = serializers.CharField()
    sizeBytes = serializers.IntegerField(source="size_bytes")
    uploader = UserLiteSerializer(read_only=True)
    tsCreated = serializers.DateTimeField(source="ts_created_at", read_only=True)

    class Meta:
        model = MessageAttachment
        fields = ["id", "fileUrl", "fileName", "mime", "sizeBytes", "uploader", "tsCreated"]

    def get_fileName(self, obj):
        return obj.original_name or obj.file.name.rsplit("/", 1)[-1]


class MessageSerializer(serializers.ModelSerializer):
    """ONE serializer for every channel kind.

    Wire-shape contract (camelCase, ISO 8601 timestamps, UUIDs as strings):

        {
          "id": "<uuid>",                  // primary stable id
          "channelId": "<uuid>",
          "channelKind": 1|2|3|4,
          "seq": <int>,                    // legacy per-channel message_id
          "sender": <UserLite>,
          "body": <JSON>,                  // blocknote-style block array
          "bodyText": <str>,               // first-line preview
          "parentId": "<uuid>" | null,
          "threadRootId": "<uuid>" | null,
          "isThreadReply": <bool>,
          "alsoInChannel": <bool>,    // a reply also shown in the main chat
          "replyCount": <int>,
          "reactions": [<MessageReaction>, ...],
          "mentions": [<MessageMention>, ...],
          "attachments": [<MessageAttachment>, ...],
          "metadata": { ... },             // PM: {taskId, displayId, taskStatus, taskCommentCount}
          "editedAt": "<iso>" | null,
          "deletedAt": "<iso>" | null,
          "tsSent": "<iso>",
          "tsUpdated": "<iso>",
          "fromBlocked": true              // only for a reader who blocks the sender
        }

    PM-specific fields are in `metadata`. No per-kind divergence anywhere.
    """

    id = serializers.UUIDField(read_only=True)
    channelId = serializers.UUIDField(source="channel_id", read_only=True)
    # SerializerMethodField rather than `source="channel.kind"` to avoid a
    # gratuitous join when the channel is already loaded via select_related.
    channelKind = serializers.SerializerMethodField()
    sender = UserLiteSerializer(read_only=True)
    seq = serializers.IntegerField(read_only=True)
    body = serializers.JSONField()
    bodyText = serializers.CharField(source="body_text")
    parentId = serializers.UUIDField(source="parent_id", read_only=True, allow_null=True)
    threadRootId = serializers.UUIDField(source="thread_root_id", read_only=True, allow_null=True)
    isThreadReply = serializers.BooleanField(source="is_thread_reply", read_only=True)
    alsoInChannel = serializers.BooleanField(source="also_in_channel", read_only=True)
    replyCount = serializers.IntegerField(source="reply_count", read_only=True)
    reactions = MessageReactionSerializer(many=True, read_only=True)
    mentions = MessageMentionSerializer(many=True, read_only=True)
    attachments = MessageAttachmentSerializer(many=True, read_only=True)
    metadata = serializers.JSONField()
    # PM-only FK to the legacy `TaskMaster` row this message renders.
    # The FE PM bubble path (MessageBubble.handleOpenTaskClick,
    # BubbleUnderBar's task-status chip, `cursor: pointer` on the body)
    # gates on this being non-null. Other kinds leave it null.
    taskId = serializers.IntegerField(source="task_id", read_only=True, allow_null=True)
    # PM task display fields derived off the `task` FK. `displayId` is
    # the human-readable code ("PRJ-42") the legacy PM views also
    # emit; `taskStatus` mirrors the colored-chip text in the bubble
    # under-bar ("Open" / "Closed" / etc.). Both null when the message
    # isn't linked to a task. Use SerializerMethodField so we can
    # null-coalesce without forcing a DB hit when `task` is unset.
    displayId = serializers.SerializerMethodField()
    taskStatus = serializers.SerializerMethodField()
    # Number of LIVE (non-deleted) task comments on the PM task this
    # header renders — the authoritative count the thread's "Comments"
    # tab shows (`loadTaskComments` filters `is_deleted=False`). The FE
    # bubble chip uses this instead of `replyCount`: `reply_count`
    # counts every thread reply, so it over-counts legacy free-form
    # replies that were never task comments AND under-counts when a
    # comment→thread-reply mirror failed. Null unless the view annotated
    # `task_comment_count` (see `annotate_task_comment_count`); the FE
    # falls back to `replyCount` for un-annotated / pre-change rows.
    taskCommentCount = serializers.SerializerMethodField()
    editedAt = serializers.DateTimeField(source="edited_at", read_only=True, allow_null=True)
    deletedAt = serializers.DateTimeField(source="deleted_at", read_only=True, allow_null=True)
    tsSent = serializers.DateTimeField(source="ts_sent_at", read_only=True)
    tsUpdated = serializers.DateTimeField(source="ts_updated_at", read_only=True)

    class Meta:
        model = Message
        fields = [
            "id",
            "channelId",
            "channelKind",
            "sender",
            "seq",
            "body",
            "bodyText",
            "parentId",
            "threadRootId",
            "isThreadReply",
            "alsoInChannel",
            "replyCount",
            "reactions",
            "mentions",
            "attachments",
            "metadata",
            "taskId",
            "displayId",
            "taskStatus",
            "taskCommentCount",
            "editedAt",
            "deletedAt",
            "tsSent",
            "tsUpdated",
        ]

    def to_representation(self, instance):
        """`metadata.via` as the whole channel may read it (MIP-1570).

        A message is serialised once and relayed to every member of the channel (the socket
        `message.send` response, `realtime_push.push_message`, the chat list's `latestMessage`),
        so there is no viewer to reduce for: a stored `via` leaves only as a connected app's
        kind and family, and a `via` that is anything else is left out. The writers store it in
        that form already (`message_via`); this is the second defence. A message with no `via`,
        and every other key of `metadata`, is served as it was."""
        reader_id = getattr(instance, "_mention_viewer_id", None) or self.context.get(
            "mention_viewer_id"
        )
        if reader_id is not None:
            instance.read_as(reader_id)
        data = super().to_representation(instance)
        # Group-only mentions are for the team's members (MIP-2809). A reader is named by an
        # activity row (its recipient) or by a view serving one person's read
        # (`context["mention_viewer_id"]`); without one the payload is for the whole room.
        data["mentions"] = message_mention_view.visible_mentions(
            instance,
            data["mentions"],
            viewer_id=reader_id,
            # A caller that builds one serializer per row passes `mention_cache` in the
            # context, so the checks are not repeated for each of them.
            cache=self.context["mention_cache"]
            if "mention_cache" in self.context
            else self.root.__dict__.setdefault("_mention_cache", {}),
        )
        meta = data.get("metadata")
        if isinstance(meta, dict) and message_via.KEY in meta:
            meta = data["metadata"] = message_via.for_wire(meta)
        if isinstance(meta, dict) and direct_chat_host.AWAY_KEY in meta:
            data["metadata"] = {k: v for k, v in meta.items() if k != direct_chat_host.AWAY_KEY}
        if instance.deleted_at is not None:
            # A deleted message is a tombstone with no text (MIP-1784). The delete clears the
            # stored text; this is the second defence, for a row deleted before that did and
            # for a writer that forgets. It is what keeps the `?since=` sync, which serves the
            # tombstone so a client can apply it, from carrying the words.
            data = message_tombstone.public_tombstone(data)
        # Asked for by the views whose answer stays with one person. A chat's detail does not:
        # genos-sockets hands it on to the people who are added.
        elif mark := self.context.get("blocked_mark"):
            data.update(mark(instance.sender_id))
        return data

    def get_channelKind(self, obj):
        # `obj.channel` may be a deferred FK; channel_id_kind cache would
        # be ideal, but for now we accept the second column read. Views
        # using select_related("channel") avoid the extra query.
        return obj.channel.kind if obj.channel else None

    def get_displayId(self, obj):
        # `TaskMaster.display_id` is a property: "<project.code>-<n>"
        # when both are present, else "#<task_id>". Views serving PM
        # messages should `select_related("task", "task__project")` so
        # this doesn't N+1 the project lookup.
        return obj.task.display_id if getattr(obj, "task", None) else None

    def get_taskStatus(self, obj):
        return obj.task.status if getattr(obj, "task", None) else None

    @staticmethod
    def annotate_task_comment_count(qs):
        """Annotate `task_comment_count` = live (non-deleted) `TaskComments`
        for each message's linked PM task, via ONE correlated subquery so
        `get_taskCommentCount` reads it without an N+1.

        Every view that serializes PM task-header messages must apply this:
        the message-delta + single-message endpoints (through
        `_prefetched_messages`) and the channel list/detail
        `_latest_message`. Harmlessly 0 for non-task rows (`task_id` NULL →
        empty subquery), and only surfaced on top-level task headers.
        """
        from origin.models.task.task_models import TaskComments

        comment_count_sq = (
            TaskComments.objects.filter(task_id=OuterRef("task_id"), is_deleted=False)
            .order_by()
            .values("task_id")
            .annotate(c=Count("id"))
            .values("c")
        )
        return qs.annotate(
            task_comment_count=Coalesce(Subquery(comment_count_sq, output_field=IntegerField()), 0)
        )

    def get_taskCommentCount(self, obj):
        # Only meaningful on a top-level PM task-header message (the one
        # the FE renders the "N comments" chip on). Thread replies —
        # including the mirrored comments themselves, which carry
        # `task_id` — return None so no per-reply chip is implied, and
        # non-task rows (DM/GM/MDM) return None. When the serving view
        # didn't annotate (`getattr` default), also None so the FE falls
        # back to `replyCount`.
        if obj.is_thread_reply or obj.task_id is None:
            return None
        return getattr(obj, "task_comment_count", None)


class ChannelMemberSerializer(serializers.ModelSerializer):
    """One member row. Used inside ChannelSerializer and for the
    POST/DELETE /api/v3/channels/{id}/members/ endpoints."""

    id = serializers.UUIDField(read_only=True)
    userId = serializers.UUIDField(source="user_id", read_only=True)
    role = serializers.CharField()
    tsJoined = serializers.DateTimeField(source="ts_joined_at", read_only=True)
    # User display fields denormalized into the member row so the FE
    # sidebar / DM partner resolution doesn't need a parallel
    # `/api/v2/team/getTeamMembers/` fetch to render avatars + names.
    # The legacy `AllChatProps.dmPartnerUser` shape carried these
    # inline; keep parity here so the v3 → legacy adapter can populate
    # them without a join.
    user = UserLiteSerializer(read_only=True)
    # Shared permission vocabulary (editor/viewer), derived from `role`
    # above rather than replacing it: `role` keeps its own
    # owner/admin/member/system values and is load-bearing for
    # messaging. See `services/member_roles.py` for the mapping.
    #
    # The OWNER is not encoded here — `Channel.owner_id` is
    # authoritative, so a row is only ever editor/viewer and the client
    # overlays `owner` (same rule as Team and Project).
    memberRole = serializers.SerializerMethodField()

    class Meta:
        model = ChannelMember
        fields = ["id", "userId", "role", "memberRole", "tsJoined", "user"]

    def get_memberRole(self, obj) -> str:
        return channel_role_to_member_role(obj.role)


class ChannelSerializer(serializers.ModelSerializer):
    """One channel row. The chat-list endpoint returns a list of these.

    `latestMessage` is denormalized at serialize-time (via the view's
    annotated queryset) so the chat-list rows render without per-row
    follow-up queries. `unreadCount` derives from the user's ReadCursor;
    see ChannelListView for the prefetch wiring.
    """

    id = serializers.UUIDField(read_only=True)
    kind = serializers.IntegerField(read_only=True)
    title = serializers.CharField()
    profileImageUrl = serializers.CharField(source="profile_image_url")
    projectId = serializers.IntegerField(source="project_id", read_only=True, allow_null=True)
    ownerId = serializers.UUIDField(source="owner_id", read_only=True, allow_null=True)
    isPrivate = serializers.BooleanField(source="is_private")
    # Hidden (MIP-1699): a private chat only its members can see. Changed through PATCH
    # (`is_hidden`), which checks it needs Private; read-only here.
    isHidden = serializers.BooleanField(source="is_hidden", read_only=True)
    description = serializers.CharField(read_only=True)
    # A cross-team chat. Read-only on purpose: it is decided at creation
    # (`ChannelListView._create_group`) and there is no meaningful
    # conversion afterwards — an internal chat cannot become external
    # without a grant, and an external one cannot stop being external
    # while outsiders are still in the room. The client uses it for the
    # badge and to hide member-management affordances that do not apply.
    isExternal = serializers.BooleanField(source="is_external", read_only=True)
    # The team that owns the channel, and its name. Needed because the
    # chat list now includes chats another team shared with yours: the row
    # is in your sidebar, but it is their room, and `isExternal` alone
    # cannot tell a guest ("someone else's chat") from a host ("my chat
    # with outsiders in it") — both are external. Comparing `teamId`
    # against the team you are viewing distinguishes them.
    teamId = serializers.UUIDField(source="team_id", read_only=True, allow_null=True)
    hostTeamName = serializers.SerializerMethodField()
    # The legacy per-kind integer chat id this channel was backfilled
    # from. Exposed during the v3 cutover so FE entry points that still
    # carry legacy ids (Spotlight / ChatSearch / activity & flagged
    # sidebars whose data still flows through `/api/v2/...`) can resolve
    # the v3 UUID via a client-side `legacyChatId === N` lookup against
    # the cached channel list. Null for v3-native channels created
    # post-cutover.
    legacyChatId = serializers.IntegerField(
        source="legacy_chat_id", read_only=True, allow_null=True
    )
    tsCreated = serializers.DateTimeField(source="ts_created_at", read_only=True)
    tsUpdated = serializers.DateTimeField(source="ts_updated_at", read_only=True)
    # The owner archived THIS group chat (MIP-1693, MIP-1853). A chat whose project is archived reads
    # `archived: false` here; the project's own row carries that flag, and the client combines the two.
    archived = serializers.SerializerMethodField()
    archivedAt = serializers.DateTimeField(source="archived_at", read_only=True, allow_null=True)

    # Populated by the view's annotated queryset; see ChannelListView.
    latestMessage = serializers.SerializerMethodField()
    unreadCount = serializers.SerializerMethodField()
    # DM partner identity + MDM member avatars are resolved client-side
    # from this roster (FE `resolveDmPartner` / `membersToMdmMembers`).
    # Without it on the chat-list payload, DM rows can't render the
    # partner's name/avatar until the channel is opened (which lazily
    # fetches members). Only emitted for DM/MDM — GM/PM rows render from
    # `title`, and GM rosters can be large, so they're skipped on this
    # hot path. The view attaches `active_members` (one batched query for
    # all DM/MDM rows); falls back to a per-channel query otherwise.
    members = serializers.SerializerMethodField()
    # DM partner identity resolved SERVER-SIDE from request.user. The
    # client-side `resolveDmPartner(members, currentUserId)` needs both a
    # members snapshot AND a non-null current-user id at the moment the
    # chat list is built — both racy on first load (the loader fires
    # before `myself.userId` hydrates, and stale-closure re-fires can
    # clobber a good result), which left DM rows with a blank name while
    # GM/PM (title-based) rendered fine. Resolving it here makes the DM
    # row's name + avatar deterministic regardless of FE timing. Null for
    # non-DM kinds.
    dmPartner = serializers.SerializerMethodField()

    class Meta:
        model = Channel
        fields = [
            "id",
            "kind",
            "title",
            "profileImageUrl",
            "projectId",
            "ownerId",
            "isPrivate",
            "isHidden",
            "description",
            "isExternal",
            "teamId",
            "hostTeamName",
            "legacyChatId",
            "latestMessage",
            "unreadCount",
            "members",
            "dmPartner",
            "tsCreated",
            "tsUpdated",
            "archived",
            "archivedAt",
        ]

    def get_archived(self, obj) -> bool:
        return obj.archived_at is not None

    def get_hostTeamName(self, obj):
        """The owning team's name when the chat is somebody else's.

        Keyed on the owning team differing from the team being viewed,
        not on `is_external`: a shared PROJECT's PM chat is an ordinary
        internal channel that happens to sit in the host's team, and it
        appears in a guest's sidebar for the same reason an external GM
        does. Both need the label; only `is_external` distinguished them.

        The host's own row is never labelled. Both sides of a shared chat
        are external, and naming your own team on your own chat is noise
        — it would also make the field useless as the guest-side signal,
        which is the only thing the client wants it for. Absent a
        `viewer_team_id` in the context (single-channel responses, read
        with the team already in hand) the owning team is named for any
        external chat.
        """
        # A direct chat is its two people's, not a team's room: a list of another team they
        # share has it as its own (MIP-3721).
        if obj.kind == ChannelKind.DM:
            return None
        viewer_team_id = self.context.get("viewer_team_id")
        if viewer_team_id:
            if str(obj.team_id) == str(viewer_team_id):
                return None
        elif not obj.is_external:
            return None
        team = getattr(obj, "team", None)
        return str(team.team_name) if team is not None else None

    def _active_members(self, obj):
        members = getattr(obj, "active_members", None)
        if members is None:
            members = list(obj.members.filter(is_deleted=False).select_related("user"))
        return members

    def get_dmPartner(self, obj):
        if obj.kind != ChannelKind.DM:
            return None
        members = self._active_members(obj)
        if not members:
            return None
        request = self.context.get("request")
        me = getattr(request, "user", None) if request else None
        me_id = str(me.id) if me is not None else None
        # The partner is the member who isn't the viewer; for a self-DM
        # (only member is the viewer) it's the viewer themselves, so the
        # row renders the user's own name + "(you)" badge client-side.
        partner = next((m for m in members if str(m.user_id) != me_id), None) or members[0]
        u = partner.user
        if u is None:
            return None
        return {
            "userId": str(partner.user_id),
            "userName": u.username or "",
            "userEmail": u.email or "",
            "avatarImgPath": getattr(u, "profile_image_file_name", "") or "",
        }

    def get_latestMessage(self, obj):
        msg = getattr(obj, "_latest_message", None)
        if msg is None:
            return None
        return self._message_serializer.to_representation(msg)

    # The nested serializers of a chat list, built once and used for every row (MIP-3071). A
    # serializer deep-copies its fields when it is first used, so one per row made that copy
    # most of what the list's latest messages cost. `to_representation` is what `.data` calls.
    @cached_property
    def _message_serializer(self):
        return MessageSerializer(context=self.context)

    @cached_property
    def _member_serializer(self):
        return ChannelMemberSerializer(context=self.context)

    def get_members(self, obj):
        if obj.kind not in (ChannelKind.DM, ChannelKind.MDM):
            return []
        members = getattr(obj, "active_members", None)
        if members is None:
            members = list(obj.members.filter(is_deleted=False).select_related("user"))
        return [self._member_serializer.to_representation(m) for m in members]

    def get_unreadCount(self, obj):
        # Annotated by the view as the number of messages whose `seq` is
        # greater than the user's last_read seq. Falls back to 0 if the
        # view didn't annotate (e.g. anonymous / non-member access).
        return getattr(obj, "_unread_count", 0)


class ReadCursorSerializer(serializers.ModelSerializer):
    """One cursor. `threadRootId` is null for the main-timeline cursor."""

    id = serializers.UUIDField(read_only=True)
    channelId = serializers.UUIDField(source="channel_id", read_only=True)
    threadRootId = serializers.UUIDField(source="thread_root_id", read_only=True, allow_null=True)
    lastReadMessageId = serializers.UUIDField(
        source="last_read_message_id", read_only=True, allow_null=True
    )
    lastReadAt = serializers.DateTimeField(source="last_read_at", read_only=True)

    class Meta:
        model = ReadCursor
        fields = ["id", "channelId", "threadRootId", "lastReadMessageId", "lastReadAt"]


class PinSerializer(serializers.ModelSerializer):
    """One pin row."""

    id = serializers.UUIDField(read_only=True)
    channelId = serializers.UUIDField(source="channel_id", read_only=True)
    tsCreated = serializers.DateTimeField(source="ts_created_at", read_only=True)

    class Meta:
        model = Pin
        fields = ["id", "channelId", "tsCreated"]


class MessagePinSerializer(serializers.ModelSerializer):
    """One message pinned in a chat for everyone (not `PinSerializer`, a person's chat pin)."""

    id = serializers.UUIDField(read_only=True)
    messageId = serializers.UUIDField(source="message_id", read_only=True)
    channelId = serializers.UUIDField(source="channel_id", read_only=True)
    pinnedBy = serializers.SerializerMethodField()
    tsCreated = serializers.DateTimeField(source="ts_created_at", read_only=True)

    class Meta:
        model = MessagePin
        fields = ["id", "messageId", "channelId", "pinnedBy", "tsCreated"]

    def get_pinnedBy(self, pin):
        user = pin.pinned_by
        return {"userId": str(user.id), "username": user.username} if user else None


class FlagSerializer(serializers.ModelSerializer):
    """One flag row."""

    id = serializers.UUIDField(read_only=True)
    messageId = serializers.UUIDField(source="message_id", read_only=True)
    tsCreated = serializers.DateTimeField(source="ts_created_at", read_only=True)
    # Null while active; set when the user marks the flag done.
    completedAt = serializers.DateTimeField(source="completed_at", read_only=True)

    class Meta:
        model = Flag
        fields = ["id", "messageId", "tsCreated", "completedAt"]


class MessageReminderSerializer(serializers.ModelSerializer):
    """One pending message reminder.

    Only the pending ones are ever read back, so there is no `firedAt` /
    `cancelledAt` on the wire: those states are the absence of a row from
    the list the client keeps.
    """

    id = serializers.UUIDField(read_only=True)
    messageId = serializers.UUIDField(source="message_id", read_only=True)
    remindAt = serializers.DateTimeField(source="remind_at", read_only=True)
    tsCreated = serializers.DateTimeField(source="ts_created_at", read_only=True)

    class Meta:
        model = MessageReminder
        fields = ["id", "messageId", "remindAt", "tsCreated"]


class _ActivityMessageSerializer(MessageSerializer):
    """The message embedded in an activity row, built once for the rows of one send.

    A send makes one row per member, all about the same message (MIP-2896). A caller that
    passes `message_memo` in the context gets it serialised once. Not for a body with a group
    mention, whose `mentions[]` depends on who reads the row (MIP-2809).
    """

    def to_representation(self, instance):
        memo = self.context.get("message_memo")
        if memo is None or extract_mention_group_ids(instance.body):
            return super().to_representation(instance)
        if instance.pk not in memo:
            memo[instance.pk] = super().to_representation(instance)
        return memo[instance.pk]


def activity_batch(rows) -> dict:
    """Serialised activity rows with what they share written once (MIP-2896).

    `{"shared": <the first row>, "rows": [<what each row has that differs>]}`; a row is
    `{**shared, **rows[i]}`. Every row of one serializer has the same keys, so nothing is lost.
    """
    shared = rows[0] if rows else {}
    return {
        "shared": shared,
        "rows": [{k: v for k, v in row.items() if v != shared[k]} for row in rows],
    }


# `meta.taskUrl`: where the task of a row is, for a recipient who cannot open the row's chat
# (`activity_minimal_card.task_links`, the link the push and the email carry). The server's to
# set: a value stored in `meta` is never served.
_TASK_URL = "taskUrl"


class _ActivityListSerializer(serializers.ListSerializer):
    """Asks for the task links of all the rows at once, unless the caller already has
    (`context["task_links"]`)."""

    def to_representation(self, data):
        rows = list(data)
        if "task_links" not in self.context:
            from origin.services.activity_minimal_card import task_links_failing_open

            self.context["task_links"] = task_links_failing_open(rows)
        return super().to_representation(rows)


class ActivitySerializer(serializers.ModelSerializer):
    """One activity-feed entry. Surfaces the recipient's view of an
    event triggered by `actor` (someone reacted / replied / @mentioned).

    Wire fields stay camelCase to match the message/reaction shape the
    FE already consumes. `message` and `actor` are embedded so the
    sidebar can render the row without a follow-up fetch.
    """

    id = serializers.UUIDField(read_only=True)
    activityType = serializers.IntegerField(source="activity_type", read_only=True)
    recipientUserId = serializers.UUIDField(source="recipient_id", read_only=True)
    # The team this entry belongs to. On the wire because the recipient
    # may belong to several teams and the sidebar shows one team at a
    # time: the client stores it on the cached row and drops rows from
    # any team but the active one — which is what keeps a live
    # `activity.created` push (routed to the per-USER room, so it
    # arrives whichever team is on screen) out of the wrong feed.
    teamId = serializers.UUIDField(source="team_id", read_only=True)
    channelId = serializers.UUIDField(source="channel_id", read_only=True)
    channelKind = serializers.SerializerMethodField()
    messageId = serializers.UUIDField(source="message_id", read_only=True)
    # Null for channel-backed activities; the legacy chat_type namespace
    # (5=task body, 6/7/8=notes) for channel-less surface mentions. The
    # FE derives the row's chat_type from `surfaceType ?? channelKind`,
    # and reads the routing ids (taskId / projectId / noteId / chatId)
    # from `meta`.
    surfaceType = serializers.IntegerField(source="surface_type", read_only=True, allow_null=True)
    actor = UserLiteSerializer(read_only=True, allow_null=True)
    # `allow_null`: surface activities have no backing Message.
    message = _ActivityMessageSerializer(read_only=True, allow_null=True)
    isRead = serializers.BooleanField(source="is_read", read_only=True)
    tsCreated = serializers.DateTimeField(source="ts_created_at", read_only=True)

    class Meta:
        model = Activity
        list_serializer_class = _ActivityListSerializer
        fields = [
            "id",
            "activityType",
            "recipientUserId",
            "teamId",
            "channelId",
            "channelKind",
            "messageId",
            "surfaceType",
            "actor",
            "message",
            "meta",
            "isRead",
            "tsCreated",
        ]

    def get_channelKind(self, obj):
        return obj.channel.kind if obj.channel else None

    def to_representation(self, instance):
        """`meta.via` as the row's recipient may read it (MIP-1573).

        The same serialization is pushed to the recipient (`activity.created`) and returned to
        the writer, so the reader is always the row's own recipient: the actor reads a row
        whole (their own app), anyone else its kind and, for a connected app, the official
        family (`via_for_viewer`, so `SHOW_OAUTH_APP_TO_EVERYONE` acts on rows already filed).
        A row with no `via`, and every other key of `meta`, is as it was."""
        # The embedded message is read by this row's recipient (MIP-2809). Set per row, as the
        # rows of one send share one message instance.
        message = instance.message if instance.message_id else None
        if message is not None:
            message._mention_viewer_id = instance.recipient_id
        try:
            data = super().to_representation(instance)
        finally:
            if message is not None:
                del message._mention_viewer_id
        if isinstance(data.get("meta"), dict) and "via" in data["meta"]:
            data["meta"] = inbox_via.optionals_for_viewer(
                data["meta"], sender_id=instance.actor_id, viewer_id=instance.recipient_id
            )
        links = self.context.get("task_links")
        if links is None:  # one row on its own
            from origin.services.activity_minimal_card import task_links_failing_open

            links = task_links_failing_open([instance])
        meta = data.get("meta")
        if isinstance(meta, dict) and _TASK_URL in meta:
            meta = data["meta"] = {k: v for k, v in meta.items() if k != _TASK_URL}
        if instance.id in links:
            data["meta"] = {**(meta or {}), _TASK_URL: links[instance.id]}
        # A list of one team's feed: a direct chat's row is filed under the team the chat was
        # started in, and is this team's here (MIP-3721).
        if feed_team_id := self.context.get("feed_team_id"):
            data["teamId"] = feed_team_id
        return data


class DeltaEnvelopeSerializer(serializers.Serializer):
    """Wraps a delta-sync response.

    The frontend persists `serverTime` as the `since` for the next sync
    request. `forceFullReload=True` tells the client to clear its IDB
    for this channel before applying `data`. `data` shape is endpoint-
    specific — `MessagesDeltaView` returns
        {messages: [...], deletes: [...], reactions_changed: [...]}
    while `ChannelListView` returns
        {channels: [...]}
    """

    serverTime = serializers.DateTimeField()
    forceFullReload = serializers.BooleanField(default=False)
    data = serializers.JSONField()
