from django.db import models

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser


# Team-scoped @group mention container (Slack-style). Members are
# carried in `MentionGroupMembers` (one row per user) instead of an M2M
# field so we can audit `added_by` / `ts_created_at` per join and so
# soft-deleting a user doesn't ripple weirdly into the group definition.
class MentionGroupMaster(models.Model):
    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.SET_NULL,
        null=True,
        related_name="mention_groups",
        to_field="team_id",
    )
    group_id = models.BigAutoField(primary_key=True)
    # Lowercased + dash-friendly name (e.g. "design-team"). Uniqueness is
    # scoped to the team via the constraint below; the @-prefix is added
    # at render time, never stored.
    group_name = models.CharField(max_length=40)
    description = models.CharField(max_length=120, blank=True, default="")
    created_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_mention_groups",
        to_field="id",
    )
    # Soft-delete so messages that still carry a reference to the group
    # in their BlockNote body don't break on read. The resolver returns
    # an empty member set for deleted groups, so live fan-out skips them.
    is_deleted = models.BooleanField(default=False)
    # Who may add and remove members (MIP-2939): "anyone" (every non-guest team member, today's
    # rule) or "managers" (group owners, managers and team admins). Only read while the
    # MENTION_GROUP_LINKS switch is on for the team. The EFFECTIVE policy is "managers" whenever the
    # group is linked to a private place; that is computed, never stored, so it cannot drift.
    members_policy = models.CharField(max_length=16, default="anyone", db_default="anyone")
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            # Live groups only: a delete is soft (`is_deleted`), and a deleted group must not
            # keep its name taken (MIP-1733). Every name lookup in the views already filters
            # `is_deleted=False`, so this makes the database say what they say.
            models.UniqueConstraint(
                fields=["team", "group_name"],
                condition=models.Q(is_deleted=False),
                name="uniq_mention_group_name_per_team",
            )
        ]


class MentionGroupMembers(models.Model):
    # `team` is denormalised so we can scope DELETE-by-team queries
    # without joining through `group` every time. Matches the convention
    # used by `ProjectTags` and friends.
    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.SET_NULL,
        null=True,
        related_name="mention_group_member_team",
        to_field="team_id",
    )
    group = models.ForeignKey(
        MentionGroupMaster,
        on_delete=models.CASCADE,
        related_name="members",
        to_field="group_id",
    )
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="mention_group_memberships",
        to_field="id",
    )
    added_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
        to_field="id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["group", "user"],
                name="uniq_user_per_mention_group",
            )
        ]


class MentionGroupRole(models.Model):
    """Owner or manager of a mention group (MIP-2939). An owner or manager need not be a member."""

    OWNER = "owner"
    MANAGER = "manager"
    ROLES = (OWNER, MANAGER)

    group = models.ForeignKey(
        MentionGroupMaster,
        on_delete=models.CASCADE,
        related_name="roles",
        to_field="group_id",
    )
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="mention_group_roles",
        to_field="id",
    )
    role = models.CharField(max_length=16)
    added_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
        to_field="id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["group", "user"], name="uniq_mention_group_role")
        ]


class MentionGroupLink(models.Model):
    """A group kept in sync with a place: the group's members hold access to it (MIP-2939).

    Only "Keep in sync" links are stored; "Add these N people now" writes ordinary member rows.
    `target_id` is a string because the four places key differently (project int, channel UUID,
    note id, folder id), the same reason as `NoteFolderPermission.via_group_id`."""

    PROJECT = "project"
    CHANNEL = "channel"
    PERSONAL_NOTE = "personal_note"
    TEAM_FOLDER = "team_folder"
    TARGET_TYPES = (PROJECT, CHANNEL, PERSONAL_NOTE, TEAM_FOLDER)

    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.CASCADE,
        related_name="mention_group_links",
        to_field="team_id",
    )
    group = models.ForeignKey(
        MentionGroupMaster,
        on_delete=models.CASCADE,
        related_name="links",
        to_field="group_id",
    )
    target_type = models.CharField(max_length=16)
    target_id = models.CharField(max_length=64)
    # Role given to people the link adds: project editor/viewer, chat member, note and folder 2/3.
    role = models.CharField(max_length=16)
    created_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
        to_field="id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)
    # Set when the person who made the link can no longer make it (MIP-2975): the group stops adding
    # people through it, those already in stay, and the place's managers re-confirm or unlink it.
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspended_reason = models.CharField(max_length=32, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["group", "target_type", "target_id"], name="uniq_mention_group_link"
            )
        ]
        indexes = [
            models.Index(fields=["target_type", "target_id"], name="mglink_target_idx"),
            models.Index(fields=["group"], name="mglink_group_idx"),
        ]


class MentionGroupLinkHold(models.Model):
    """Provenance: one row per person a link holds in its place (MIP-2939).

    `kept_by_hand`: the person's row would exist without any link (added by hand, existed before
    the link, role changed by hand). `excluded`: the person left or was removed by hand, so the
    link never puts them back until a hand invite clears it."""

    link = models.ForeignKey(MentionGroupLink, on_delete=models.CASCADE, related_name="holds")
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="mention_group_holds",
        to_field="id",
    )
    target_type = models.CharField(max_length=16)
    target_id = models.CharField(max_length=64)
    kept_by_hand = models.BooleanField(default=False)
    excluded = models.BooleanField(default=False)
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["link", "user"], name="uniq_mention_group_hold")
        ]
        indexes = [
            models.Index(
                fields=["target_type", "target_id", "user"], name="mghold_target_user_idx"
            ),
            models.Index(fields=["user"], name="mghold_user_idx"),
        ]
