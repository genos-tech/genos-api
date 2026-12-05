"""Role resolution for TEAM folders (`PersonalNoteFolder.scope="team"`).

Team Notes is the shared "general" space, and the FOLDER is the ACL
carrier: a note filed in a team folder derives its role from that
folder rather than from a per-note grant. `get_effective_role` in
`note_role.py` delegates its personal-note branch here — which is what
makes team notes work everywhere at once (REST reads/writes, and the
Hocuspocus collab gate via `NoteRoleCheckView`) with no per-surface code.

Inheritance model
-----------------
A folder either INHERITS or OVERRIDES, and `visibility` is the switch:

* ``visibility IS NULL`` — inherits. Resolution continues to the parent.
  Permission rows on an inheriting folder are ADDITIVE: they let you
  widen access to a subfolder without cutting off anyone who reaches it
  from above.
* ``visibility IS NOT NULL`` — overrides, and resolution STOPS here.
  ``"public"`` grants Editor to every team member; ``"private"`` grants
  only the folder's own permission rows.

So the zero-config subfolder ("accessible to everyone who can access the
parent") is simply a folder with no opinion of its own, and narrowing a
subfolder is the deliberate act of setting its visibility. Encoding
"inherit" as NULL rather than as an absence of rows is what keeps those
two intents distinguishable — a folder that merely ADDS a member must
not thereby evict everyone who had access through the parent.

Everything here resolves from a flat in-memory index of the team's
folders, so cost is 3 queries regardless of tree depth, and the bulk
resolver (`readable_team_folder_roles`) shares that index rather than
re-walking per folder.
"""

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NoteFolderPermission
from origin.models.note.personal_note_models import (
    MAX_NOTE_DEPTH,
    PersonalNoteFolder,
    PersonalNoteMaster,
)
from origin.views.utils.note_role import ROLE_EDITOR, ROLE_OWNER

SCOPE_TEAM = PersonalNoteFolder.SCOPE_TEAM
VISIBILITY_PUBLIC = PersonalNoteFolder.VISIBILITY_PUBLIC
VISIBILITY_PRIVATE = PersonalNoteFolder.VISIBILITY_PRIVATE


def is_team_member(team_id, user_id) -> bool:
    """True if the user belongs to the team.

    Checks the owner FK as well as the membership table: the team owner
    is identified by `TeamMaster.owner` and may not carry a `TeamMembers`
    row at all (see `origin/services/member_roles.py`), so a bare
    membership query would deny the one person who can never be denied.
    """
    if user_id is None or team_id is None:
        return False
    if TeamMaster.objects.filter(team_id=team_id, owner=user_id).exists():
        return True
    return TeamMembers.objects.filter(team=team_id, attendee=user_id, is_deleted=False).exists()


def effective_folder_ids(note_ids, first_rows=None) -> dict[int, int | None]:
    """The folder each PERSONAL note is filed in: its own, else the nearest one up its
    `parent_note_id` chain, since a sub-note carries no folder of its own (MIP-2872). None for a
    note in no folder, and for a chain that is broken, loops, crosses teams or is too deep.
    One query per level of parents, however many notes; none for the first level when the caller
    already holds `(note_id, team_id, folder_id, parent_note_id)` of every one (`first_rows`)."""
    found: dict[int, int | None] = {}
    pending: dict[int, set[int]] = {}  # the note to look at -> the notes it decides
    for note_id in note_ids:
        pending.setdefault(int(note_id), set()).add(int(note_id))
    team_of: dict[int, object] = {}
    for depth in range(MAX_NOTE_DEPTH + 1):
        if not pending:
            break
        if depth == 0 and first_rows is not None:
            rows = first_rows
        else:
            rows = PersonalNoteMaster.objects.filter(note_id__in=pending).values_list(
                "note_id", "team_id", "folder_id", "parent_note_id"
            )
        above: dict[int, set[int]] = {}
        for note_id, team_id, folder_id, parent_id in rows:
            for origin_id in pending[note_id]:
                if depth == 0:
                    team_of[origin_id] = team_id
                if team_id != team_of[origin_id]:
                    continue
                if folder_id is not None:
                    found[origin_id] = folder_id
                elif parent_id is not None:
                    above.setdefault(parent_id, set()).add(origin_id)
        pending = above
    return {int(n): found.get(int(n)) for n in note_ids}


def effective_folder_id(note_id) -> int | None:
    """`effective_folder_ids` for one note."""
    try:
        note_id = int(note_id)
    except (TypeError, ValueError):
        return None
    return effective_folder_ids([note_id])[note_id]


def load_team_folder_index(team_id):
    """All team-scoped folders for a team, as {folder_id: folder}.

    Carries the two timestamps because the folder list puts them on the wire:
    a column left out of `.only()` is fetched again, one query per folder per
    column, the first time a row is asked for it (MIP-982).
    """
    return {
        f.folder_id: f
        for f in PersonalNoteFolder.objects.filter(team=team_id, scope=SCOPE_TEAM).only(
            "folder_id",
            "parent_folder_id",
            "name",
            "visibility",
            "owner_id",
            "team_id",
            "ts_created_at",
            "ts_updated_at",
        )
    }


def load_my_folder_grants(team_id, user_id):
    """This user's folder grants in a team, as {folder_id: role_id}."""
    return dict(
        NoteFolderPermission.objects.filter(team=team_id, user=user_id).values_list(
            "folder_id", "role_id"
        )
    )


def resolve_role_in_index(folder_id, *, folders, grants, member, user_id):
    """Walk `folder_id` upward through `folders`, applying the
    inheritance model in this module's docstring. Returns a role_id or
    None. The visited set guards against a corrupt parent cycle."""
    current = folder_id
    visited = set()
    while current is not None and current not in visited:
        visited.add(current)
        folder = folders.get(current)
        if folder is None:
            # Parent missing or not team-scoped — the chain is broken, so
            # there is nothing further to inherit from.
            return None

        granted = grants.get(current)
        if granted is not None:
            return granted
        if member and folder.owner_id is not None and str(folder.owner_id) == str(user_id):
            # Creator fallback, so a folder can never be orphaned by a
            # revoked owner row. A MEMBER's only (MIP-2829): a departure
            # deletes the creator's grant rows, and the bare FK handed a
            # removed creator Owner of the folder and every note in it.
            # Departure hands the folder to a live owner instead
            # (`note_spaces.hand_over_team_folders_of_leaver`).
            return ROLE_OWNER

        if folder.visibility is not None:
            # Override point: resolution stops here whether or not it
            # granted anything.
            if folder.visibility == VISIBILITY_PUBLIC and member:
                return ROLE_EDITOR
            return None

        current = folder.parent_folder_id

    return None


def get_folder_role(user_id, folder_id, team_id=None):
    """Effective role_id on one team folder, or None.

    `folder_id` is coerced to int because the index is keyed by the
    `BigAutoField` value: a caller passing the id as a string — which a
    JSON body may well do — otherwise missed the index entirely and was
    told it had no role, a denial indistinguishable from a real one.
    """
    if folder_id is None:
        return None
    try:
        folder_id = int(folder_id)
    except (TypeError, ValueError):
        return None

    if team_id is None:
        team_id = (
            PersonalNoteFolder.objects.filter(folder_id=folder_id, scope=SCOPE_TEAM)
            .values_list("team_id", flat=True)
            .first()
        )
        if team_id is None:
            return None

    folders = load_team_folder_index(team_id)
    if folder_id not in folders:
        return None

    return resolve_role_in_index(
        folder_id,
        folders=folders,
        grants=load_my_folder_grants(team_id, user_id),
        member=is_team_member(team_id, user_id),
        user_id=user_id,
    )


def readable_team_folder_roles(user_id, team_id, folders=None):
    """Every team folder this user can reach → {folder_id: role_id}.

    Resolved from a single shared index so listing the whole space costs
    the same 3 queries as resolving one folder. Callers that then need
    the folders' NOTES must filter on these ids in one query — resolving
    per note would be an N+1 across the space.

    `folders` is the team's `load_team_folder_index(team_id)` when the
    caller already holds it, so a caller that also needs the index for
    something else does not fetch it a second time.
    """
    if folders is None:
        folders = load_team_folder_index(team_id)
    grants = load_my_folder_grants(team_id, user_id)
    member = is_team_member(team_id, user_id)

    out = {}
    for folder_id in folders:
        role = resolve_role_in_index(
            folder_id, folders=folders, grants=grants, member=member, user_id=user_id
        )
        if role is not None:
            out[folder_id] = role
    return out


def team_folder_reader_pairs(user_ids, folder_ids) -> set[tuple[str, int]]:
    """The `(user id, folder id)` pairs, among these users and TEAM folders, where
    `get_folder_role(user, folder)` is not None (MIP-1599): for many people and folders at once.

    One shared index per team (`load_team_folder_index`), the people's grants and their team
    membership in one query each, then the same `resolve_role_in_index` walk in memory: three
    or four queries per team however many people and folders. A folder that is not a team
    folder (or whose team is gone) has no readers here, as in `get_folder_role`.
    """
    who = {str(u) for u in user_ids if u}
    wanted = set()
    for f in folder_ids:
        try:
            wanted.add(int(f))
        except (TypeError, ValueError):
            continue
    if not who or not wanted:
        return set()
    team_of = {
        folder: team
        for folder, team in PersonalNoteFolder.objects.filter(
            folder_id__in=wanted, scope=SCOPE_TEAM, team__isnull=False
        ).values_list("folder_id", "team_id")
    }
    out: set[tuple[str, int]] = set()
    for team_id in set(team_of.values()):
        index = load_team_folder_index(team_id)
        grants: dict[str, dict] = {}
        for user, folder, role in NoteFolderPermission.objects.filter(
            team=team_id, user__in=who
        ).values_list("user_id", "folder_id", "role_id"):
            grants.setdefault(str(user), {})[folder] = role
        members = {
            str(u)
            for u in TeamMembers.objects.filter(
                team=team_id, attendee__in=who, is_deleted=False
            ).values_list("attendee_id", flat=True)
        } | {
            str(u)
            for u in TeamMaster.objects.filter(team_id=team_id, owner__in=who).values_list(
                "owner_id", flat=True
            )
        }
        for folder in (f for f, t in team_of.items() if t == team_id and f in index):
            for user in who:
                if (
                    resolve_role_in_index(
                        folder,
                        folders=index,
                        grants=grants.get(user, {}),
                        member=user in members,
                        user_id=user,
                    )
                    is not None
                ):
                    out.add((user, folder))
    return out


def folder_ancestor_grant_user_ids(folder_id, folders_by_id):
    """User ids that reach `folder_id` through folder grants, plus a
    ``team:<team_id>`` sentinel when it resolves public.

    Used to build the search index's `acl_user_ids`. The sentinel keeps
    a public folder's chunks from carrying one entry per team member —
    the query side matches `[user_id, "team:<team_id>"]` instead. See
    `origin/search_engine/agent/acl.py`.
    """
    out = set()
    current = folder_id
    visited = set()
    while current is not None and current not in visited:
        visited.add(current)
        folder = folders_by_id.get(current)
        if folder is None:
            break

        out.update(
            str(uid)
            for uid in NoteFolderPermission.objects.filter(folder_id=current).values_list(
                "user_id", flat=True
            )
            if uid is not None
        )
        # The creator, while still on the team: the same rule as the creator fallback in
        # `resolve_role_in_index` (MIP-2829), so search and notifications agree with it.
        if folder.owner_id is not None and is_team_member(folder.team_id, folder.owner_id):
            out.add(str(folder.owner_id))

        if folder.visibility is not None:
            if folder.visibility == VISIBILITY_PUBLIC and folder.team_id is not None:
                out.add(f"team:{folder.team_id}")
            break

        current = folder.parent_folder_id

    return out


def team_folder_reader_user_ids(folder_id) -> set[str]:
    """Everyone who can open a note filed in the TEAM folder `folder_id`: the set form of
    `get_folder_role` (`is not None`), for the comment fan-out (MIP-1523).

    Built from `folder_ancestor_grant_user_ids`, the rule the search index's `acl_user_ids` is
    built with: the grants and owner of every folder up to the first one that sets a visibility,
    and, when that folder is public, every active member of the team (the index's `team:<id>`
    sentinel, expanded here because a notification needs real ids). Empty for a folder that is
    not a team folder, so a personal folder or no folder adds nobody.
    """
    if folder_id is None:
        return set()
    try:
        folder_id = int(folder_id)
    except (TypeError, ValueError):
        return set()
    team_id = (
        PersonalNoteFolder.objects.filter(folder_id=folder_id, scope=SCOPE_TEAM)
        .values_list("team_id", flat=True)
        .first()
    )
    if team_id is None:
        return set()
    out = set()
    for entry in folder_ancestor_grant_user_ids(folder_id, load_team_folder_index(team_id)):
        if entry == f"team:{team_id}":
            out.update(
                str(uid)
                for uid in TeamMembers.objects.filter(team=team_id, is_deleted=False).values_list(
                    "attendee_id", flat=True
                )
                if uid is not None
            )
        else:
            out.add(entry)
    return out
