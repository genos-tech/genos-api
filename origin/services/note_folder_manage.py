"""Create, rename and move note folders: one set of rules for the pages' views and
the agent's tools (MIP-883, MIP-3355).

Both note spaces keep their folders in `PersonalNoteFolder`, told apart by `scope`:
My Notes folders belong to one person; Team Notes folders carry the access rules for
every note filed in them. The views in `personal_note_folder_views` and
`team_note_folder_views` call this module, and so does `manage_note_folder`; each
caller keeps its own authentication and response shape, and every refusal here is a
`FolderRefused` carrying the message and status the pages already return.

A Team Notes folder is created by the page with a roster, groups and tags; those
stay in the view and run through `after_create`, inside the same transaction.
Changing a folder's visibility and deleting it are not here. A move is: the checks
(`check_personal_move`, `check_team_move`) are what the pages run before they set
the new parent, and `move_personal_folder` / `move_team_folder` run them and save.
"""

from __future__ import annotations

from collections.abc import Callable

from django.db import transaction

from origin.models.note.common_note_models import NoteFolderPermission
from origin.models.note.personal_note_models import PersonalNoteFolder
from origin.views.utils.note_acl_resync import resync_folder_subtree
from origin.views.utils.note_folder_role import get_folder_role
from origin.views.utils.note_role import ROLE_EDITOR, ROLE_OWNER
from origin.views.utils.request_validators import as_int
from origin.views.utils.scope_guards import is_live_team_member, team_standing

NAME_MAX = 255
VALID_VISIBILITIES = {
    PersonalNoteFolder.VISIBILITY_PUBLIC,
    PersonalNoteFolder.VISIBILITY_PRIVATE,
}


class FolderRefused(Exception):
    """A folder change the rules do not allow. `status` is the HTTP code the page
    answers with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def clean_name(raw) -> str:
    name = "" if raw is None else str(raw).strip()
    if name == "" or len(name) > NAME_MAX:
        raise FolderRefused("Folder name must be 1-255 characters.", 400)
    return name


def _can_write(role_id) -> bool:
    return role_id is not None and role_id <= ROLE_EDITOR


def create_personal_folder(*, team_id, owner_id, name, parent_folder_id=None) -> PersonalNoteFolder:
    """A My Notes folder, at the top or inside one of the owner's own."""
    name = clean_name(name)
    if (
        parent_folder_id is not None
        and not PersonalNoteFolder.objects.filter(
            folder_id=parent_folder_id,
            team=team_id,
            owner=owner_id,
            scope=PersonalNoteFolder.SCOPE_PERSONAL,
        ).exists()
    ):
        raise FolderRefused("Parent folder not found.", 400)
    return PersonalNoteFolder.objects.create(
        team_id=team_id,
        owner_id=owner_id,
        parent_folder_id=parent_folder_id,
        name=name,
        scope=PersonalNoteFolder.SCOPE_PERSONAL,
    )


def rename_personal_folder(*, team_id, owner_id, folder_id, name) -> PersonalNoteFolder:
    folder = PersonalNoteFolder.objects.filter(
        folder_id=folder_id,
        team=team_id,
        owner=owner_id,
        scope=PersonalNoteFolder.SCOPE_PERSONAL,
    ).first()
    if folder is None:
        raise FolderRefused("Folder not found.", 404)
    folder.name = clean_name(name)
    folder.save(update_fields=["name", "ts_updated_at"])
    return folder


def create_team_folder(
    *,
    team_id,
    user_id,
    name,
    parent_folder_id=None,
    visibility=None,
    after_create: Callable[[PersonalNoteFolder, str, bool], None] | None = None,
) -> tuple[PersonalNoteFolder, str]:
    """A Team Notes folder. Returns `(folder, owning_team_id)`.

    A top-level folder must state its visibility (it has no ancestor to inherit
    from); a subfolder defaults to inheriting, and an explicit visibility is how it
    narrows. The creator always gets an explicit Owner row. `after_create(folder,
    owning_team_id, is_host_member)` runs in the same transaction, for what only the
    page adds: the roster, groups and tags.
    """
    name = clean_name(name)

    # For a SUBFOLDER the team is the parent's, not the team the caller happens to be
    # viewing: a folder shared with you belongs to the host, and a child filed under
    # the viewer's team would sit in a tree neither side can see.
    owning_team_id = team_id
    if parent_folder_id is not None:
        parent_team_id = (
            PersonalNoteFolder.objects.filter(
                folder_id=parent_folder_id, scope=PersonalNoteFolder.SCOPE_TEAM
            )
            .values_list("team_id", flat=True)
            .first()
        )
        if parent_team_id is None:
            raise FolderRefused("Parent folder not found.", 400)
        owning_team_id = str(parent_team_id)

    # Team membership gates a ROOT folder only. A subfolder is authorized by the role
    # on its parent, which is what lets an editor admitted through a share organize
    # the work inside it.
    live, is_host_member = team_standing(owning_team_id, user_id)
    if not live:
        raise FolderRefused("You are not a member of this team.", 403)
    if parent_folder_id is None:
        if not is_host_member:
            raise FolderRefused("You are not a member of this team.", 403)
        if visibility not in VALID_VISIBILITIES:
            raise FolderRefused('A top-level folder must be "public" or "private".', 400)
    else:
        if visibility is not None and visibility not in VALID_VISIBILITIES:
            raise FolderRefused('visibility must be "public", "private", or null to inherit.', 400)
        if not _can_write(get_folder_role(user_id, parent_folder_id, owning_team_id)):
            raise FolderRefused("You do not have permission to add folders here.", 403)
        if not is_host_member:
            # An outsider's subfolder inherits and grants nobody: "public" would hand
            # every member of a company they don't work for a folder inside their own
            # share.
            visibility = None

    with transaction.atomic():
        folder = PersonalNoteFolder.objects.create(
            team_id=owning_team_id,
            owner_id=user_id,
            parent_folder_id=parent_folder_id,
            name=name,
            scope=PersonalNoteFolder.SCOPE_TEAM,
            visibility=visibility,
        )
        # The creator's OWNER row is written explicitly rather than inferred, so the
        # roster and member count tell the truth and ownership can later be
        # transferred like any other grant.
        NoteFolderPermission.objects.create(
            team_id=owning_team_id,
            folder=folder,
            user_id=user_id,
            role_id=ROLE_OWNER,
            granted_by_id=user_id,
        )
        if after_create is not None:
            after_create(folder, owning_team_id, is_host_member)
    return folder, owning_team_id


def rename_team_folder(*, team_id, user_id, folder_id, name) -> PersonalNoteFolder:
    """Rename a Team Notes folder of this team: Editor or stronger on it, and a member
    of the team. (The page also lets an outsider rename a subfolder they made inside a
    share; that stays on the page.)"""
    folder = PersonalNoteFolder.objects.filter(
        folder_id=folder_id, team=team_id, scope=PersonalNoteFolder.SCOPE_TEAM
    ).first()
    if folder is None:
        raise FolderRefused("Folder not found.", 404)
    if not _can_write(get_folder_role(user_id, folder.folder_id, team_id)):
        raise FolderRefused("You do not have permission to modify this folder.", 403)
    if not is_live_team_member(team_id, user_id):
        raise FolderRefused("Only members of the owning team can manage this folder.", 403)
    folder.name = clean_name(name)
    folder.save(update_fields=["name", "ts_updated_at"])
    return folder


def _creates_cycle_personal(owner_id, team_id, folder_id, target_parent_id) -> bool:
    """True if putting `folder_id` under `target_parent_id` would create a cycle
    (target is the folder itself or one of its descendants). Walks the target's
    ancestor chain upward; the visited set defends against pre-existing corrupt
    loops."""
    current = target_parent_id
    visited = set()
    while current is not None:
        if current == folder_id:
            return True
        if current in visited:
            # A pre-existing loop that doesn't include folder_id: an invalid target
            # rather than an endless walk.
            return True
        visited.add(current)
        current = (
            PersonalNoteFolder.objects.filter(
                folder_id=current,
                team=team_id,
                owner=owner_id,
                scope=PersonalNoteFolder.SCOPE_PERSONAL,
            )
            .values_list("parent_folder_id", flat=True)
            .first()
        )
    return False


def _creates_cycle_team(team_id, folder_id, target_parent_id) -> bool:
    """As above for Team Notes. Walks by TEAM only: a team folder's ancestor chain
    crosses owners, so the owner-filtered walk used for My Notes folders would stop
    early and wave a real cycle through."""
    current = target_parent_id
    visited = set()
    while current is not None:
        if current == folder_id:
            return True
        if current in visited:
            return True
        visited.add(current)
        current = (
            PersonalNoteFolder.objects.filter(
                folder_id=current, team=team_id, scope=PersonalNoteFolder.SCOPE_TEAM
            )
            .values_list("parent_folder_id", flat=True)
            .first()
        )
    return False


def check_personal_move(*, team_id, owner_id, folder, target_parent_id) -> None:
    """Raise `FolderRefused` unless the owner's My Notes `folder` may go under
    `target_parent_id` (None = the top). The target must be one of the owner's own
    folders in the same team, and not the folder or one of its descendants."""
    if target_parent_id is None:
        return
    # A garbage id parses to None, which matches no row: "not found", not a 500.
    target_parent_id = as_int(target_parent_id)
    if not PersonalNoteFolder.objects.filter(
        folder_id=target_parent_id,
        team=team_id,
        owner=owner_id,
        scope=PersonalNoteFolder.SCOPE_PERSONAL,
    ).exists():
        raise FolderRefused("Target folder not found.", 400)
    if _creates_cycle_personal(owner_id, team_id, folder.folder_id, target_parent_id):
        raise FolderRefused("Cannot move a folder into its own descendant.", 400)


def check_team_move(*, user_id, folder, owning_team_id, target_parent_id) -> None:
    """Raise `FolderRefused` unless `user_id` may move this Team Notes `folder` under
    `target_parent_id` (None = the top). Editor on the target, which is in the same
    team (a folder cannot change hands by being moved), no cycle, and a folder that
    inherits its visibility cannot go to the top, where it would have nothing to
    inherit from. The caller has already checked the right on the folder itself."""
    if target_parent_id is None:
        if folder.visibility is None:
            raise FolderRefused(
                "A folder that inherits its visibility cannot move to the top.", 400
            )
        return
    if not PersonalNoteFolder.objects.filter(
        folder_id=target_parent_id, team=owning_team_id, scope=PersonalNoteFolder.SCOPE_TEAM
    ).exists():
        raise FolderRefused("Target folder not found.", 400)
    if not _can_write(get_folder_role(user_id, target_parent_id, owning_team_id)):
        raise FolderRefused("You do not have permission to move it there.", 403)
    if _creates_cycle_team(owning_team_id, folder.folder_id, target_parent_id):
        raise FolderRefused("Cannot move a folder into its own descendant.", 400)


def move_personal_folder(*, team_id, owner_id, folder_id, target_parent_id) -> PersonalNoteFolder:
    """Move one of the owner's My Notes folders. Nothing changes on a refusal."""
    folder = PersonalNoteFolder.objects.filter(
        folder_id=folder_id,
        team=team_id,
        owner=owner_id,
        scope=PersonalNoteFolder.SCOPE_PERSONAL,
    ).first()
    if folder is None:
        raise FolderRefused("Folder not found.", 404)
    check_personal_move(
        team_id=team_id, owner_id=owner_id, folder=folder, target_parent_id=target_parent_id
    )
    folder.parent_folder_id = target_parent_id
    folder.save(update_fields=["parent_folder_id", "ts_updated_at"])
    return folder


def move_team_folder(
    *, team_id, user_id, folder_id, target_parent_id, require_owner=False
) -> PersonalNoteFolder:
    """Move a Team Notes folder of this team: Editor or stronger on it (Owner when
    `require_owner`, which the agent's tool asks for), a member of the team, and the
    target rules of `check_team_move`. Moving can narrow who reads what is inside, so
    the search index is corrected for the whole subtree, as the page does."""
    folder = PersonalNoteFolder.objects.filter(
        folder_id=folder_id, team=team_id, scope=PersonalNoteFolder.SCOPE_TEAM
    ).first()
    if folder is None:
        raise FolderRefused("Folder not found.", 404)
    role = get_folder_role(user_id, folder.folder_id, team_id)
    if require_owner:
        if role != ROLE_OWNER:
            raise FolderRefused("Only the folder's Owner may move it.", 403)
    elif not _can_write(role):
        raise FolderRefused("You do not have permission to modify this folder.", 403)
    if not is_live_team_member(team_id, user_id):
        raise FolderRefused("Only members of the owning team can manage this folder.", 403)
    check_team_move(
        user_id=user_id, folder=folder, owning_team_id=team_id, target_parent_id=target_parent_id
    )
    changed = target_parent_id != folder.parent_folder_id
    folder.parent_folder_id = target_parent_id
    folder.save(update_fields=["parent_folder_id", "ts_updated_at"])
    if changed:
        resync_folder_subtree(folder.folder_id, team_id)
    return folder
