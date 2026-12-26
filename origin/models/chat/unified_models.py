"""
Unified messaging schema (Phase 0 — shadow tables).

Replaces the four parallel chat-type implementations (DM/GM/PM/MDM) with a
single polymorphic Channel + Message schema. Created empty in Phase 0; the
dual-write helper in Phase 1 will start populating these alongside the
legacy *Messages tables. Backfill in Phase 2. Reads flip in Phase 3.

The natural key (channel_id, seq) is preserved as a UNIQUE constraint so
that existing ReactionFact / ReadStatus / ActivityFact / MentionFact rows
— which reference messages by (chat_type, chat_id, message_id) — keep
working without a cascading FK rewrite. This is what makes the phased
migration safe (see plan: thanks-btw-i-d-like-purrfect-squirrel.md).

PM-specific fields (taskId, displayId, taskStatus, taskCommentCount) live
in `Message.metadata` JSON, not on top-level columns. The PM "one bubble
per task" UI semantic is rendered via a frontend selector (`groupByTask`),
not via a server-side keying scheme — this is what makes the recent PM
duplication bug structurally impossible to recur.
"""

import uuid

from django.contrib.postgres.indexes import GinIndex
from django.db import models

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskMaster


class ChannelKind(models.IntegerChoices):
    DM = 1, "dm"
    GM = 2, "gm"
    PM = 3, "pm"
    MDM = 4, "mdm"


def _channel_profile_image_path(instance, filename):
    return f"channel_profiles/{instance.id}/{filename}"


class Channel(models.Model):
    """Polymorphic chat container. One row per DM/GM/PM/MDM.

    For PM (kind=3) the `project` FK links to ProjectMaster — the legacy
    "project IS the chat" model. For DM/GM/MDM, `project` is null and the
    channel is its own container. DM uniqueness (the unordered user pair)
    is enforced via the ChannelDirectPair side-table; we can't express
    "unordered pair unique" with a partial UniqueConstraint alone.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.PROTECT,
        related_name="channels",
        to_field="team_id",
    )
    kind = models.PositiveSmallIntegerField(choices=ChannelKind.choices)

    # Display
    title = models.CharField(max_length=255, blank=True, default="")
    # `profile_image_url` is the public URL fragment surfaced through
    # the ChannelSerializer + the v3 `channel.update` payload's
    # `profile_image_url` field. `profile_image_file` is the underlying
    # binary upload target — `ChannelProfileImageView` writes the file
    # via FileField and then sets `profile_image_url` to the resolved
    # `"channel_profiles/<id>/<file>"` path so callers don't need two
    # round-trips to render.
    profile_image_url = models.CharField(max_length=512, blank=True, default="")
    # A one-line topic for a group chat (MIP-1694), shown in the chat header and in the
    # group-chat directory. Written by the owner or an editor; never indexed or sent to the agent.
    description = models.CharField(max_length=280, blank=True, default="")
    profile_image_file = models.FileField(
        upload_to=_channel_profile_image_path,
        blank=True,
        null=True,
    )
    # Bytes of `profile_image_file` (MIP-1962). Not `profile_image_url`: a PM channel's points at the
    # project's file, which the project's own size already counts.
    profile_image_size_bytes = models.BigIntegerField(default=0, db_default=0, editable=False)

    # PM-only: 1:1 with ProjectMaster.
    project = models.ForeignKey(
        ProjectMaster,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="channels",
        to_field="project_id",
    )

    owner = models.ForeignKey(
        CustomUser,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="owned_channels",
        to_field="id",
    )
    is_private = models.BooleanField(default=False)
    # Hidden (MIP-1699): a private group chat whose name non-members never see (not in the chat
    # search, the directory or mentions); people join by invitation only. Only valid while
    # `is_private` is on.
    is_hidden = models.BooleanField(default=False)
    # A cross-team chat: members come from more than one team, admitted
    # through `ExternalGrant` rows on this channel (see
    # `origin/services/external_grants.py`).
    #
    # `team` stays REQUIRED and names the HOST — the team that created the
    # channel and owns it. Making it nullable for a "shared" channel was
    # the obvious alternative and is a trap: `Activity.team` stamping, the
    # OpenSearch `team_id` filter, and ~141 `filter(team=...)` sites all
    # assume every channel has exactly one owning tenant. One host with
    # guests keeps all of that coherent, and matches how the grant model
    # works everywhere else — somebody owns the object, others are let in.
    #
    # Always paired with `kind=GM` and `is_private=True`, enforced at the
    # create and patch endpoints: an externally-visible channel that could
    # be self-joined by a whole team would hand out access the grants
    # never approved.
    is_external = models.BooleanField(default=False)
    is_deleted = models.BooleanField(default=False)
    # A group chat the owner archived (MIP-1693): read-only, hidden from the default chat list,
    # restored with one action. Nothing about the chat is removed.
    archived_at = models.DateTimeField(null=True, blank=True)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    # Legacy bridge: integer PK of the originating per-type chat row
    # (DMMaster.dm_id, GMMaster.gm_id, ProjectMaster.project_id,
    # MDMMaster.mdm_id). Null for channels created natively by the v3
    # API. The Phase 1 dual-write helper writes this on every legacy
    # POST so the reverse lookup (legacy chat_id → Channel.id) is a
    # single indexed read instead of a fragile heuristic match. Dropped
    # in Phase 7 alongside the legacy tables.
    legacy_chat_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            # PM channels are 1:1 with a project. Partial unique: only
            # applies when kind=PM. Other kinds may have project=null.
            models.UniqueConstraint(
                fields=["project"],
                condition=models.Q(kind=ChannelKind.PM),
                name="uniq_pm_channel_per_project",
            ),
            # (kind, legacy_chat_id) is 1:1 within the legacy schema:
            # one DMMaster row per (team, user pair), one GM/MDMMaster
            # per id, one ProjectMaster per id. Partial: only enforced
            # when legacy_chat_id is set, so v3-native channels (where
            # it stays null) don't collide.
            models.UniqueConstraint(
                fields=["kind", "legacy_chat_id"],
                condition=models.Q(legacy_chat_id__isnull=False),
                name="uniq_channel_legacy_chat_id",
            ),
            models.CheckConstraint(
                condition=~models.Q(is_hidden=True, is_private=False),
                name="channel_hidden_requires_private",
            ),
        ]
        indexes = [
            models.Index(fields=["team", "kind", "is_deleted"], name="channel_team_kind_idx"),
            models.Index(fields=["project"], name="channel_project_idx"),
        ]

    def save(self, *args, **kwargs):
        # Hidden only makes sense on a private chat: a public one could not be joined.
        if not self.is_private and self.is_hidden:
            self.is_hidden = False
            fields = kwargs.get("update_fields")
            if fields is not None and "is_hidden" not in fields:
                kwargs["update_fields"] = [*fields, "is_hidden"]
        super().save(*args, **kwargs)


class ChannelDirectPair(models.Model):
    """Enforces DM channel uniqueness by unordered user pair.

    Inserted in a signal whenever a kind=DM Channel is created. The pair
    is canonicalized (user_lo, user_hi) so order doesn't matter. Reads
    use this side-table to answer "find the DM between users A and B".
    """

    channel = models.OneToOneField(
        Channel, on_delete=models.CASCADE, primary_key=True, related_name="direct_pair"
    )
    user_lo = models.UUIDField()
    user_hi = models.UUIDField()
    #: The team the chat was started in gets nothing written from this time on: the earliest time
    #: stored for one of the two leaving it (`services/direct_chat_host`). Null: none stored.
    host_left_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user_lo", "user_hi"], name="uniq_dm_pair"),
        ]
        indexes = [
            models.Index(fields=["user_lo"], name="dm_pair_lo_idx"),
            models.Index(fields=["user_hi"], name="dm_pair_hi_idx"),
        ]


class ChannelMember(models.Model):
    """One row per (channel, user). Subsumes GMMembers, MDMMembers,
    ProjectMembers-for-PM, and UserDMMapping.

    Phase 1 dual-write keeps the legacy tables in sync via signals;
    after Phase 6 cutover this becomes the sole source of truth.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="members")
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="channel_memberships",
        to_field="id",
    )
    role = models.CharField(max_length=16, default="member")  # owner | admin | member | system
    is_deleted = models.BooleanField(default=False)
    # "Remove from sidebar" (MIP-1414): when this person hid a DM / MDM from THEIR chat list. A
    # display preference only: membership, messages and access are untouched, and a new message in
    # the chat clears it. Not `is_deleted`, which means the person is no longer in the chat.
    hidden_at = models.DateTimeField(null=True, blank=True)
    ts_joined_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["channel", "user"], name="uniq_channel_member"),
        ]
        indexes = [
            models.Index(fields=["user", "channel"], name="member_user_channel_idx"),
            models.Index(fields=["channel", "is_deleted"], name="member_channel_active_idx"),
        ]


def main_timeline_q(prefix=""):
    """What a chat's main timeline shows: every top-level message, and a thread reply that was
    also sent to the chat (MIP-2486). `prefix` is the lookup path to the Message, e.g.
    `"message__"`. Use this wherever the question is "what is in the chat", not "what is a
    thread root or a card"."""
    return models.Q(**{f"{prefix}is_thread_reply": False}) | models.Q(
        **{f"{prefix}also_in_channel": True}
    )


def seen_q(user_id, prefix=""):
    """The messages `user_id` may see, as far as delivery goes: every delivered one, and their
    own. `prefix` is the lookup path to the Message, e.g. `"message__"`."""
    delivered = models.Q(**{f"{prefix}withheld": False})
    return delivered | models.Q(**{f"{prefix}sender_id": user_id}) if user_id else delivered


class MessageQuerySet(models.QuerySet):
    """`Message.seen_by(user)` reads through this: a row of the reader's own shows their words."""

    _reader_id = None

    def _clone(self):
        clone = super()._clone()
        clone._reader_id = self._reader_id
        return clone

    def _fetch_all(self):
        super()._fetch_all()
        if self._reader_id is not None:
            for row in self._result_cache:
                if isinstance(row, Message):
                    row.read_as(self._reader_id)


class DeliveredMessages(models.Manager.from_queryset(MessageQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(withheld=False)


class DeliveredAttachments(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(withheld=False)


class Message(models.Model):
    """One message in a channel. Replaces DMMessages/GMMessages/PMMessages/
    MDMMessages AND their thread-message siblings (threading is just a
    parent FK + is_thread_reply flag on this same table).

    Two identifiers:
      - `id` (UUID): server-issued, the only stable client-facing id.
      - `seq` (int): the legacy per-channel `message_id`. Preserved so
        existing ReactionFact/ReadStatus/ActivityFact/MentionFact rows
        — which reference messages by (chat_type, chat_id, message_id)
        composites — keep resolving without a cascading FK rewrite.

    Frontend IDB stores 1 row per Message keyed by `id`. PM's "one bubble
    per task" UI semantic is a render-time selector (`groupByTask`) that
    collapses N message rows with same `metadata.taskId` into a single
    bubble — it is NOT a storage-layer concern. This is what structurally
    eliminates the recent PM duplication bug.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    channel = models.ForeignKey(Channel, on_delete=models.PROTECT, related_name="messages")
    sender = models.ForeignKey(
        CustomUser,
        null=True,
        on_delete=models.SET_NULL,
        related_name="sent_messages",
        to_field="id",
    )

    # Monotonic per channel. Server allocates on insert. Legacy callers
    # that joined by (chat_type, chat_id, message_id) read this column.
    seq = models.BigIntegerField()

    body = models.JSONField()
    body_text = models.TextField(blank=True, default="")

    # PM-only FK (mirrors PMMessages.task). Other kinds leave null.
    task = models.ForeignKey(
        TaskMaster,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="messages",
        to_field="task_id",
    )

    # Threading: a thread is just a forest of Message rows rooted at one
    # top-level message. `parent` is the immediate parent; `thread_root`
    # is the top-level message of the thread (== parent for 1-deep threads;
    # both null for top-level non-thread messages).
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="direct_replies",
    )
    # CASCADE because the `thread_reply_has_root` CHECK constraint below
    # enforces that any thread reply has a non-null root — so SET_NULL
    # would violate the constraint when the root is hard-deleted. The
    # semantic is also right: a reply with no thread root is meaningless,
    # so the whole thread goes when the root goes. Soft-delete (deleted_at
    # = now()) does not trigger cascade — replies stay visible as
    # tombstones in the parent's thread context.
    thread_root = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="thread_descendants",
    )
    is_thread_reply = models.BooleanField(default=False)
    # "Also send to <chat>" (MIP-2486): a thread reply that also shows in the main chat. One
    # row, not a copy, so edit, delete and reactions are the same in both places. Set at send
    # time only. A column and not `metadata`, which a delete strips: the deleted row must still
    # reach the main chat's sync. Read it through `main_timeline_q`.
    also_in_channel = models.BooleanField(default=False)

    # Per-kind extra fields go here. PM stores
    # {"taskId": ..., "displayId": "PRJ-12", "taskStatus": "open", "taskCommentCount": 7}.
    # Indexed access uses the `task` FK above; metadata is opaque to SQL.
    metadata = models.JSONField(default=dict, blank=True)

    # Idempotency key for socket `message.send`. The Flask `/v3` layer
    # echoes the client's `correlation_id`; persisting it lets a reconnect
    # flush — which re-emits the SAME correlation_id after a lost/slow ack
    # (the server does not auto-dedup otherwise) — collapse to the
    # already-created row instead of inserting a duplicate Message that
    # everyone in the channel would see twice. Nullable: REST callers and
    # the dual-write mirror don't carry one and are exempt from the
    # partial unique constraint below.
    correlation_id = models.CharField(max_length=64, null=True, blank=True)

    # Denormalized: incremented by a signal on Message.create for thread
    # replies. Read in the chat list to render the reply-count chip
    # without an aggregate query per row.
    reply_count = models.IntegerField(default=0)

    edited_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    ts_sent_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    # Seen by its sender only, for good (`services/undelivered.py`, MIP-3628).
    withheld = models.BooleanField(default=False, db_default=False)
    # What only some people see of a delivered message; null for nearly every row:
    # `text`: the sender's newer version (`undelivered.TEXT_FIELDS` and `mentions`);
    # `replies`: `{user id: how many withheld replies of theirs it has}`.
    undelivered = models.JSONField(null=True, blank=True)

    # Pick by who reads:
    # * `objects`: the delivered messages. The default, so a new reader cannot show the others.
    # * `seen_by(user)`: for something `user` reads. Adds their own withheld messages, in their
    #   own words. Read only: do not save such a row with `body` or `reply_count`.
    # * `all_rows`: for upkeep (numbering, erasing, purging) and for a write to one's own message.
    objects = DeliveredMessages()
    all_rows = models.Manager.from_queryset(MessageQuerySet)()

    @classmethod
    def seen_by(cls, user_id):
        rows = cls.all_rows.filter(seen_q(user_id))
        rows._reader_id = str(user_id) if user_id else None
        return rows

    def read_as(self, user_id) -> None:
        """Show this loaded row as `user_id` reads it. Costs nothing on an ordinary row."""
        if "undelivered" in self.__dict__ and self.undelivered:
            from origin.services.undelivered import show_to  # noqa: PLC0415

            show_to(self, user_id)

    class Meta:
        constraints = [
            # Per-channel monotonic id. Catches double-writes under race.
            models.UniqueConstraint(fields=["channel", "seq"], name="uniq_channel_seq"),
            # Per-channel idempotency on the socket correlation_id. A
            # reconnect flush re-emits `message.send` with the same id; the
            # create path returns the existing row instead of duplicating.
            # Partial (correlation_id IS NOT NULL) so REST / dual-write rows
            # without a correlation_id aren't forced unique.
            models.UniqueConstraint(
                fields=["channel", "correlation_id"],
                condition=models.Q(correlation_id__isnull=False),
                name="uniq_channel_correlation",
            ),
            # A thread reply must point at a root.
            models.CheckConstraint(
                check=(models.Q(is_thread_reply=False) | models.Q(thread_root__isnull=False)),
                name="thread_reply_has_root",
            ),
        ]
        indexes = [
            # Scroll / pagination by time.
            models.Index(fields=["channel", "ts_sent_at"], name="msg_channel_ts_idx"),
            # Thread expansion.
            models.Index(fields=["thread_root", "ts_sent_at"], name="msg_thread_ts_idx"),
            # Delta sync ("?since=...").
            models.Index(fields=["channel", "ts_updated_at"], name="msg_channel_updated_idx"),
            # PM: lookup by (channel, task) for the groupByTask selector.
            models.Index(fields=["channel", "task"], name="msg_channel_task_idx"),
            # "GMs I recently responded in" (personal-tag default chips):
            # scan proportional to the USER'S own recent sends, instead
            # of a per-channel walk of msg_channel_ts_idx with sender as
            # a heap filter (degrades badly on chatty GMs).
            models.Index(fields=["sender", "ts_sent_at"], name="msg_sender_ts_idx"),
            # Legacy join surface: (chat_type, chat_id, message_id) →
            # (channel.kind, channel_id, seq). The (channel, seq) unique
            # index above already covers the seq half; add an index on
            # the underlying chat_type+chat_id via the channel FK +
            # the channel.kind index. No separate index needed here.
            #
            # The few rows that differ by reader: which chats the search index splits, and what
            # an account's deletion takes.
            models.Index(
                fields=["channel"],
                condition=models.Q(withheld=True) | models.Q(undelivered__isnull=False),
                name="msg_undelivered_idx",
            ),
        ]


class MessageReaction(models.Model):
    """Reactions on the unified Message table. Will eventually replace
    ReactionFact (which is keyed by composite chat_type/chat_id/message_id).
    During Phase 1–6 dual-write, ReactionFact stays authoritative; the new
    table is shadow-written so the unified delta serializer has data."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="reactions")
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="message_reactions",
        to_field="id",
    )
    emoji = models.CharField(max_length=64)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["message", "user", "emoji"], name="uniq_message_reaction"
            ),
        ]
        indexes = [
            models.Index(fields=["message"], name="reaction_message_idx"),
            models.Index(fields=["message", "ts_updated_at"], name="reaction_msg_updated_idx"),
        ]


class MessageMention(models.Model):
    """Mentions on the unified Message table. Will eventually replace
    MentionFact. Carries optional via_group reference for group mentions
    (replaces the mentioned_via_groups JSON in ActivityFact)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="mentions")
    mentioned_user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="message_mentions",
        to_field="id",
    )
    # Null = direct @user mention. Non-null = mention via group @everyone /
    # @engineering / etc. Lets the inbox surface "@you via @engineering".
    # Group resolution happens at mention-write time (the user list is
    # snapshotted) so changes to group membership don't retroactively
    # rewrite history.
    via_group_id = models.UUIDField(null=True, blank=True)
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["message", "mentioned_user"], name="uniq_message_mention"
            ),
        ]
        indexes = [
            # Inbox: "all mentions of me, newest first".
            models.Index(fields=["mentioned_user", "ts_created_at"], name="mention_user_ts_idx"),
            models.Index(fields=["message"], name="mention_message_idx"),
        ]


def _message_attachment_path(instance, filename):
    return f"chats/{instance.message.channel_id}/messages/{instance.message_id}/{filename}"


class MessageAttachment(models.Model):
    """One row per file uploaded with a message. Replaces the universal
    ChatAttachmentFact AND the 4 per-type AttachmentFact tables — those
    duplicated columns and only one was ever read."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="attachments")
    uploader = models.ForeignKey(
        CustomUser,
        null=True,
        on_delete=models.SET_NULL,
        related_name="uploaded_attachments",
        to_field="id",
    )
    # Default `max_length=100` is too short for our path layout —
    # `chats/<channel-uuid>/messages/<message-uuid>/<filename>` is ~89
    # chars BEFORE the filename, leaving 11 chars for filename + the
    # random uniqueness suffix Django appends on collisions, which
    # blows up as `SuspiciousFileOperation`. 500 leaves room for long
    # filenames (e.g. user-supplied document names) + suffixes.
    file = models.FileField(upload_to=_message_attachment_path, max_length=500)
    # The uploader's filename, for display only: `file` is stored under a
    # generated name (`upload_validation`). Empty on rows written before
    # that, whose stored name is still the original. `db_default` so the
    # previous release's inserts get it.
    original_name = models.CharField(max_length=255, blank=True, default="", db_default="")
    mime = models.CharField(max_length=128, blank=True, default="")
    size_bytes = models.BigIntegerField(default=0)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    # Added to a delivered message, and seen by the uploader only (`services/undelivered.py`).
    # The files of a withheld message do not need it: the message decides.
    withheld = models.BooleanField(default=False, db_default=False)

    objects = DeliveredAttachments()
    all_rows = models.Manager()

    class Meta:
        indexes = [
            models.Index(fields=["message"], name="attachment_message_idx"),
        ]


class MessageMovedAway(models.Model):
    """A message that left `channel` for another chat (a task moved with its card and thread,
    MIP-2505). Two readers (`services/moved_messages.py`):

      * the delta sync of `channel` names the id in `deletes`, so a device that was offline drops
        its cached copy;
      * `/media/` lets the readers of the chat the message is in NOW open the files it pasted
        inline, which stay under `chats/<old channel>/inline/`.

    A DELETED message has a row here too when its text showed inline files, with the chat it was
    in: `/media/` does not serve those any more (`services/deleted_message_files.py`, MIP-3671).
    So has a message whose words stay with their sender (MIP-3628), marked in `inline_files` with
    `deleted_message_files.KEPT`: `/media/` serves its pictures to the sender alone.

    `message_id` is a plain UUID, not a foreign key: the row must outlive the message.
    Never pruned: the second reader needs it as long as the file exists.
    """

    # No constraint and nothing on delete: the files stay readable by the chat their message went
    # to even after the chat it left is gone.
    channel = models.ForeignKey(
        Channel, on_delete=models.DO_NOTHING, db_constraint=False, related_name="+"
    )
    message_id = models.UUIDField()
    is_thread_reply = models.BooleanField(default=False)
    #: Storage paths (`chats/<uuid>/inline/<name>`) the message showed when it moved, or was deleted.
    inline_files = models.JSONField(default=list, blank=True)
    moved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["channel", "is_thread_reply", "moved_at"], name="msg_moved_channel_ts_idx"
            ),
            models.Index(fields=["message_id"], name="msg_moved_message_idx"),
            GinIndex(
                fields=["inline_files"], opclasses=["jsonb_path_ops"], name="msg_moved_files_idx"
            ),
        ]


class ReadCursor(models.Model):
    """Per-user, per-channel (and per-thread) read pointer. One cursor per
    (user, channel) for the main timeline; additional cursors per
    (user, channel, thread_root) for each thread the user has opened.

    Replaces ReadStatus, which keyed cursors by (user, chat_type, chat_id,
    thread_id) composite. The new shape uses real FKs so the rows are
    join-friendly and don't drift when channels/messages get deleted.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="read_cursors",
        to_field="id",
    )
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="read_cursors")
    # Null = main timeline cursor. Non-null = per-thread cursor pointing
    # at the thread's root Message.
    thread_root = models.ForeignKey(
        Message,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="thread_read_cursors",
    )
    last_read_message = models.ForeignKey(
        Message,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    last_read_at = models.DateTimeField(auto_now=True)
    ts_updated_at = models.DateTimeField(auto_now=True)
    # When the user marked the chat unread by hand; null when it is not marked. Main-timeline
    # cursor only. It leaves `last_read_message` where it is, and is cleared when the chat is
    # opened (`ChannelUnreadView`).
    marked_unread_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            # NULL-safe uniqueness: one main-timeline cursor per (user, channel),
            # one per-thread cursor per (user, channel, thread_root).
            models.UniqueConstraint(
                fields=["user", "channel"],
                condition=models.Q(thread_root__isnull=True),
                name="uniq_main_cursor",
            ),
            models.UniqueConstraint(
                fields=["user", "channel", "thread_root"],
                condition=models.Q(thread_root__isnull=False),
                name="uniq_thread_cursor",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "channel"], name="cursor_user_channel_idx"),
        ]


class Pin(models.Model):
    """Pinned channels per user. Replaces UserChatMaster.pinned_chats JSON,
    which stored a list of {chat_type, chat_id} dicts and required parsing
    to filter / sort."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="pinned_channels",
        to_field="id",
    )
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="pins")
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "channel"], name="uniq_pin"),
        ]
        indexes = [
            models.Index(fields=["user", "ts_created_at"], name="pin_user_ts_idx"),
        ]


class Flag(models.Model):
    """Flagged messages per user. Replaces UserChatMaster.flagged_messages
    JSON, which stored a list of {chat_type, chat_id, thread_id, message_id}
    dicts. The new shape uses a real FK to Message so deletions cascade
    cleanly and the inbox can join."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="flagged_messages",
        to_field="id",
    )
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="flags")
    ts_created_at = models.DateTimeField(auto_now_add=True)
    # Null while the flag is active (an outstanding "check later" bookmark).
    # Set when the user marks it done: the flag drops off the active list but
    # is retained so a "past/completed flags" view can list it. Reopening
    # clears it back to null; unflag still hard-deletes.
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "message"], name="uniq_flag"),
        ]
        indexes = [
            models.Index(fields=["user", "ts_created_at"], name="flag_user_ts_idx"),
            # Backs the completed-list query (filter user + completed_at not
            # null, order by completion time). Mirrors Activity's
            # is_read composite index.
            models.Index(fields=["user", "completed_at"], name="flag_user_completed_idx"),
        ]


class MessagePin(models.Model):
    """A message pinned in a chat, for everyone in it (MIP-2487).

    Not `Pin` above, which is one person's sidebar pin of a whole chat. One row per message: a
    pin is shared, so a second member pinning the same message changes nothing. `channel` is a
    copy of the message's channel, so listing and counting a chat's pins is one index; a reader
    also checks `message__channel`, because a moved task card keeps its row in another chat.
    """

    #: The most pins one chat may hold.
    LIMIT_PER_CHANNEL = 50

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="message_pins")
    message = models.OneToOneField(Message, on_delete=models.CASCADE, related_name="channel_pin")
    # Null once that account is gone: the pin is the chat's, not the person's.
    pinned_by = models.ForeignKey(
        CustomUser,
        null=True,
        on_delete=models.SET_NULL,
        related_name="message_pins_made",
        to_field="id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["channel", "ts_created_at"], name="msgpin_channel_ts_idx"),
        ]


class MessageReminder(models.Model):
    """ "Remind me about this message at T" — a due row, one per (user,
    message), drained by the `message_reminder_tick` cron.

    Rides ON TOP of `Flag` rather than replacing it: setting a reminder
    flags the message too, so the thing you asked to be reminded about is
    already sitting in the flagged list when the reminder arrives. Both
    ways of finishing with a flag (unflag, or mark done) cancel a pending
    reminder — the reminder exists to bring you back to something
    outstanding, and nagging about a bookmark you already closed is the
    fastest way to teach someone to ignore reminders.

    `fired_at` is both the done-stamp and the claim: the tick's UPDATE
    filters on `fired_at IS NULL`, so two overlapping passes cannot fire
    the same row twice (same "the filter IS the lock" trick as
    `webhook_deliver_tick`). Stamped in the same transaction that files
    the inbox item, so a crash mid-tick rolls both back and the next pass
    retries rather than dropping the reminder.

    `remind_at` is stored UTC and computed CLIENT-side, including for the
    "tomorrow 9am" style presets. The user's timezone is the browser's to
    know (`CustomUser.timezone` is a best-effort capture that can be NULL,
    and a reminder that fires at the wrong 9am is worse than none), so the
    server only ever validates the instant it is handed.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="message_reminders",
        to_field="id",
    )
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="reminders")
    remind_at = models.DateTimeField()
    # Null = still pending. Set when the tick has filed the inbox item.
    fired_at = models.DateTimeField(null=True, blank=True)
    # Null = not cancelled. Set (rather than deleted) so "you asked for a
    # reminder and it never came" can be answered from the row itself.
    cancelled_at = models.DateTimeField(null=True, blank=True)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            # At most one PENDING reminder per message per user. Rescheduling
            # cancels the old row and inserts a new one (see
            # `services.message_reminders.set_reminder`) so the history of
            # what fired stays intact; without the condition that history
            # would collide with the live row.
            models.UniqueConstraint(
                fields=["user", "message"],
                condition=models.Q(fired_at__isnull=True, cancelled_at__isnull=True),
                name="uniq_pending_reminder",
            ),
        ]
        indexes = [
            # The tick's only query: pending rows that are due. Partial, so
            # it stays small no matter how much fired history accumulates.
            models.Index(
                fields=["remind_at"],
                condition=models.Q(fired_at__isnull=True, cancelled_at__isnull=True),
                name="reminder_due_idx",
            ),
            models.Index(fields=["user", "remind_at"], name="reminder_user_due_idx"),
        ]


class ActivityType(models.IntegerChoices):
    """Discriminator for `Activity.activity_type`. Mirrors the legacy
    sidebar's filter chips so the UI can keep the same surface."""

    THREAD_REPLY = 1, "thread_reply"
    REACTION = 2, "reaction"
    MENTION = 3, "mention"
    TASK_ASSIGN = 4, "task_assign"
    # Plain top-level chat message (no @mention / reaction / thread / task
    # card). Lets a DM/GM/MDM message show in the recipient's activity feed
    # instead of being a web-push only. The FE renders it as a content row
    # with just the chat-type chip (no action chip); `create_message_activities`
    # is the sole producer and scopes it to DM/GM/MDM, never PM.
    MESSAGE = 5, "message"
    # What a member's own AI app (an MCP client) did on their behalf: "Claude Code created 15
    # tasks in QR". The recipient IS the actor, the one case where an activity is for the
    # person who caused it, because they were not watching (MIP-1432). Channel-less: it
    # carries `surface_type = SURFACE_AI_APP` and its facts in `meta`
    # (`services/mcp_notice.py`).
    AI_APP = 6, "ai_app"


class Activity(models.Model):
    """One activity-feed entry per (recipient, triggering message).

    Replaces the legacy `ActivityFact` table. Where the legacy schema
    used integer `chat_type` / `chat_id` / `message_id` composites,
    this version FKs into the unified `Channel` and `Message` tables.

    `recipient` is the user this entry is FOR — they're the one whose
    sidebar shows it. `actor` is who performed the action (reacted /
    replied / mentioned). The two are almost always different; the
    one exception is self-reactions, which we skip at the producer
    level so they never reach the table.

    `meta` carries activity-type-specific payload — e.g. reactions
    store `{"emoji": "👍"}`; mentions carry `{"via_groups": [...]}`
    when the user was reached via group expansion. Read at render
    time only; never indexed.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.CASCADE,
        related_name="activities",
        to_field="team_id",
    )
    recipient = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="received_activities",
        to_field="id",
    )
    actor = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="emitted_activities",
        to_field="id",
    )
    activity_type = models.PositiveSmallIntegerField(choices=ActivityType.choices)
    # `channel` / `message` are null for "surface" activities that aren't
    # backed by a chat message — task-body and note @-mentions. Those carry
    # `surface_type` (the legacy chat_type namespace: 5=task body,
    # 6=personal note, 7=task note, 8=chat note) and stash their routing
    # ids (task_id / project_id / note_id / chat_id …) in `meta`. Channel-
    # backed activities (mention / reaction / thread-reply on a real
    # Message) leave `surface_type` null and the FE derives chat_type from
    # `channel.kind` (1-4) as before.
    channel = models.ForeignKey(
        Channel, on_delete=models.CASCADE, related_name="activities", null=True, blank=True
    )
    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name="activities", null=True, blank=True
    )
    surface_type = models.PositiveSmallIntegerField(null=True, blank=True)
    meta = models.JSONField(default=dict, blank=True)
    is_read = models.BooleanField(default=False)
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            # The hot read path: the recipient's sidebar, newest-first.
            models.Index(fields=["recipient", "-ts_created_at"], name="activity_recipient_ts_idx"),
            # Unread-only filter is the second hot read.
            models.Index(
                fields=["recipient", "is_read", "-ts_created_at"],
                name="activity_recipient_unread_idx",
            ),
        ]
