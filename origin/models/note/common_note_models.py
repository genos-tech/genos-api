from django.db import models

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.models.note.personal_note_models import PersonalNoteFolder


class NotePermissionMaster(models.Model):
    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.SET_NULL,
        null=True,
        to_field="team_id",
    )
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="user_note_permissions",
        to_field="id",
    )
    note_id = models.BigIntegerField(blank=False, null=False)
    # 1: Personal, 2: Task, 3: Chat
    note_type = models.IntegerField(blank=False, null=False)
    # 1: owner, 2: editor, 3: viewer
    role_id = models.IntegerField(blank=False, null=False)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "note_type", "note_id"], name="unique_note_permission"
            )
        ]


class TaskNoteRoleRevoke(models.Model):
    """The Owner row a task note's AUTHOR lost because the note moved to a project they are not on
    (`services/note_role_revoke.revoke_task_roles_on_move`, MIP-1493), kept so a move to a project
    they ARE on writes it back (MIP-1583).

    Additive and small: it records a grant that existed, never one that did not. It is consumed
    (deleted) when the row is written back, when the person joins a project the note is in
    (`restore_task_author_roles`), and when they leave the team, so it can never
    outlive the reason it was written and bring an access back that something else ended.
    """

    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="+",
        to_field="id",
    )
    note_id = models.BigIntegerField()
    # The project the note was in when the row ended: for a person reading the table.
    from_project_id = models.BigIntegerField(null=True, blank=True)
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "note_id"], name="unique_task_note_role_revoke")
        ]
        indexes = [models.Index(fields=["note_id"], name="tnrr_note_idx")]


class NoteFolderPermission(models.Model):
    """A role grant on a TEAM folder (`PersonalNoteFolder.scope="team"`).

    Deliberately a SEPARATE table from `NotePermissionMaster` rather than
    an extension of it. That table is keyed
    `UniqueConstraint(user, note_type, note_id)`, so a user can hold
    exactly one role per note. Materializing inherited folder access into
    per-note rows would collide with an explicit per-note grant on that
    constraint and force us to resolve precedence at WRITE time —
    permanently destroying the distinction between "granted this note"
    and "reaches it through the folder". Keeping folder grants here lets
    `get_folder_role` resolve the two at READ time instead.

    Absence of rows on a folder is meaningful: combined with
    `visibility=NULL` it means "inherit from the nearest ancestor that
    has an opinion". Adding a row is how a subfolder NARROWS access
    relative to its parent.

    `via_group_*` records that a grant came from expanding a group
    (mention-group / project / GM) rather than from picking an
    individual. Group membership is SNAPSHOT at invite time — the same
    contract as `MessageMention.via_group_id` — so later joiners do not
    silently gain access behind the search index's back. The provenance
    is what lets the UI say "invited via @eng-team" and offer a
    deliberate re-sync.
    """

    VIA_MENTION_GROUP = "mention_group"
    VIA_PROJECT = "project"
    VIA_GM = "gm"

    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.SET_NULL,
        null=True,
        to_field="team_id",
    )
    folder = models.ForeignKey(
        PersonalNoteFolder,
        on_delete=models.CASCADE,
        to_field="folder_id",
        related_name="permissions",
    )
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="user_note_folder_permissions",
        to_field="id",
    )
    # 1: owner, 2: editor, 3: viewer — same vocabulary as
    # NotePermissionMaster.role_id (see views/utils/note_role.py).
    role_id = models.IntegerField(blank=False, null=False)
    via_group_type = models.CharField(max_length=16, blank=True, null=True)
    # Deliberately a CharField: the three group kinds have different id
    # types (mention group int, project int, channel UUID).
    via_group_id = models.CharField(max_length=64, blank=True, null=True)
    granted_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="granted_note_folder_permissions",
        to_field="id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["folder", "user"], name="uniq_note_folder_permission")
        ]


class NoteFolderTag(models.Model):
    """Team-scoped tag vocabulary for organizing many team folders."""

    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.SET_NULL,
        null=True,
        to_field="team_id",
    )
    tag_id = models.BigAutoField(primary_key=True, unique=True)
    name = models.CharField(max_length=40)
    # Chip background (e.g. "#f97316"); null renders the neutral chip.
    color = models.CharField(max_length=16, blank=True, null=True)
    # Chip foreground. Stored alongside `color` rather than derived,
    # matching `ProjectLabelMaster` — the palette pairs each swatch with
    # a hand-picked readable text colour, and computing contrast at
    # render time would second-guess that choice.
    text_color = models.CharField(max_length=16, blank=True, null=True)
    created_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        to_field="id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "name"], name="uniq_note_folder_tag_per_team")
        ]


class NoteFolderTagLink(models.Model):
    """Many-to-many join between a team folder and its tags."""

    folder = models.ForeignKey(
        PersonalNoteFolder,
        on_delete=models.CASCADE,
        to_field="folder_id",
        related_name="tag_links",
    )
    tag = models.ForeignKey(
        NoteFolderTag,
        on_delete=models.CASCADE,
        to_field="tag_id",
        related_name="folder_links",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["folder", "tag"], name="uniq_note_folder_tag_link")
        ]


class NoteTag(models.Model):
    """A team's vocabulary of tags for NOTES of every family (MIP-3276).

    Distinct from `NoteFolderTag` (which sorts team *folders*): a note tag says what kind of
    document a note is ("Decision", "Findings", "Plan") and is the same word on a personal, a team,
    a task and a chat note. The vocabulary is team-scoped, so a tag means the same thing to
    everyone and filtering by it is useful.

    `tag_id` is the stable identity: a rename or a recolour changes the row, never the links, so
    nothing assigned to a note breaks. `default_key` marks the seeded set (`services/note_tags.py`):
    it names which default the row is ("decision", "findings", "plan"), so a default stays
    recognisable after a rename. A default can be renamed or recoloured like any tag, but not
    deleted: it is the vocabulary every team starts with.
    """

    # CASCADE, unlike the SET_NULL team keys around it: a tag has no meaning outside its team and
    # nobody reads one without it, so a deleted team takes its vocabulary (and, through the
    # links, the tags on its notes) rather than leaving rows for the orphan sweep to find.
    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.CASCADE,
        to_field="team_id",
    )
    tag_id = models.BigAutoField(primary_key=True, unique=True)
    name = models.CharField(max_length=40)
    # Chip background / foreground, as in `NoteFolderTag`; null renders the neutral chip.
    color = models.CharField(max_length=16, blank=True, null=True)
    text_color = models.CharField(max_length=16, blank=True, null=True)
    default_key = models.CharField(max_length=16, blank=True, null=True)
    created_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        to_field="id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "name"], name="uniq_note_tag_per_team"),
            models.UniqueConstraint(
                fields=["team", "default_key"],
                condition=models.Q(default_key__isnull=False),
                name="uniq_note_tag_default_per_team",
            ),
        ]


class NoteTagLink(models.Model):
    """Which tags a note carries. `note_type` is the `NOTE_TYPE_*` code of the note's family
    (personal/team/shared = 1, task = 2, chat = 3): note ids are unique only within a family,
    and the three tables share no parent, so the pair is a plain reference, not a foreign key.
    A note's links go with it: `services/note_satellites.py` deletes them
    whenever a note row is deleted."""

    tag = models.ForeignKey(
        NoteTag,
        on_delete=models.CASCADE,
        to_field="tag_id",
        related_name="note_links",
    )
    note_type = models.IntegerField()
    note_id = models.BigIntegerField()
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tag", "note_type", "note_id"], name="uniq_note_tag_link"
            )
        ]
        indexes = [models.Index(fields=["note_type", "note_id"], name="note_tag_link_note_idx")]
