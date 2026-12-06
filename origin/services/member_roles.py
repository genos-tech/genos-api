"""Membership roles shared by Team, Project and GM.

Three roles, one vocabulary:

  owner   Exactly one per entity. Only they may do destructive things:
          delete the entity, and hand ownership to someone else.
  editor  Everything the owner can do EXCEPT those two. Invite/add
          members, rename, change the avatar, and set other members'
          roles. Exists because a single owner was a hard bottleneck on
          day-to-day admin.
  viewer  Read-only. The default, and what every pre-existing non-owner
          member becomes.
  guest   An EXTERNAL collaborator — a client, contractor or partner —
          scoped to individual projects. Read/write inside the projects
          they were invited to, and invisible to everything else.

## A guest is defined by the row it does NOT have

The other three roles live in a `TeamMembers` row. A guest deliberately
has **no `TeamMembers` row at all** — only `ProjectMembers` rows. That is
the whole security model, and it is worth stating plainly because the
obvious alternative (a fourth `member_role` value on `TeamMembers`) is a
trap.

Every team-wide gate in this codebase keys on `TeamMembers`, so a guest
without that row is denied by DEFAULT rather than by a check somebody has
to remember to write:

    is_team_member          public Team Notes folders (grant EDITOR to
                            any team member) ................. denied
    require_team_member_or_response  team roster, GM list, team emoji .. denied
    get_effective_tier      inherits the team's paid plan .... not inherited
    v3 socket team room     team-wide presence stream ........ not joined
    get_team_members tool   the agent's roster tool .......... empty

A `member_role="guest"` on `TeamMembers` would have inherited all five as
GRANTS, and closing them would have meant auditing every team-scoped
endpoint in the product — turning a role into an open-ended security
project. Fail-closed by construction beats fail-closed by vigilance.

What a guest gets for free, because these already resolve through
`ProjectMembers`: the project's PM channel (the `post_save` signal in
`pm_channel_signals` mirrors the membership into `ChannelMember`), task
notes, and the agent's task/note ACL.

**`resolve_project_role` still returns VIEWER for a non-member**, so a
guest gate must always be an EXISTENCE check first and a role check
second. See `views/utils/scope_guards.py`.

## Do not confuse this with `CustomUser.role`

`CustomUser.role` is the user's self-declared JOB TITLE ("Engineer",
"Designer") — see the `UserProfileRole` picker on the frontend. It is
already serialized as `"role"` in every member payload. This permission
axis is therefore serialized as **`memberRole`** everywhere. Keeping the
two apart is why the column is `member_role`, not `role`.

## Owner lives in the FK, never in the column

`TeamMaster.owner` / `ProjectMaster.owner` / `Channel.owner_id` remain
the single source of truth for ownership. The `member_role` column only
ever encodes the editor/viewer axis — the owner's own row typically
still reads `"viewer"` (the column default), which is harmless because
nothing reads the column without going through `resolve_*_role` below.

That split is deliberate: ownership transfer stays a one-field update
with no role-column bookkeeping to keep in sync, and there is no way to
end up with zero (or two) owners.

**Every permission check must go through a resolver.** A check written
directly against the column would deny the actual owner, whose stored
value is `viewer`.
"""

from __future__ import annotations

OWNER = "owner"
EDITOR = "editor"
VIEWER = "viewer"
GUEST = "guest"

# Roles a member can be *assigned* on a TEAM. `owner` is deliberately
# absent: minting an owner is an ownership transfer, which is owner-only
# and goes through its own endpoint. `guest` is absent for a different
# reason — a guest is not a team member at all (see the module
# docstring), so there is no team row on which to set it.
ASSIGNABLE_ROLES = (EDITOR, VIEWER)

# Roles a manager may assign on a PROJECT. A guest reaches the product
# through project membership, so this is the one place the value is
# writable.
ASSIGNABLE_PROJECT_ROLES = (EDITOR, VIEWER, GUEST)

# Roles allowed to manage — invite/add members, rename, change the
# avatar, and set other members' roles. `guest` must never appear here:
# an external collaborator who could invite people would defeat the
# point of scoping them.
MANAGER_ROLES = (OWNER, EDITOR)


def can_manage(role: str | None) -> bool:
    """May this role perform non-destructive management actions?"""
    return role in MANAGER_ROLES


def can_remove_member(actor_role: str | None, target_role: str | None) -> bool:
    """May someone with `actor_role` take someone with `target_role` out of a team, project
    or group chat (MIP-1371)?

    The owner may remove anyone but themselves (the caller keeps "yourself" out: leaving
    is its own action, and the owner cannot leave). An editor may remove viewers and
    guests, never another editor and never the owner. That is the same reason team API
    keys are owner-only: an editor removing another editor is a dispute between peers with
    nobody above them to appeal to, and it is the one place it would happen.

    Takes RESOLVED roles (`resolve_*_role`): the owner's stored column value is `viewer`.
    """
    if actor_role == OWNER:
        return target_role != OWNER
    if actor_role == EDITOR:
        return target_role in (VIEWER, GUEST)
    return False


def is_assignable(role: str | None) -> bool:
    """Is this a role a manager may assign to another TEAM member?"""
    return role in ASSIGNABLE_ROLES


def is_assignable_project_role(role: str | None) -> bool:
    """Is this a role a manager may assign on a project?"""
    return role in ASSIGNABLE_PROJECT_ROLES


def is_guest_role(role: str | None) -> bool:
    """Is this stored `member_role` the external-collaborator role?"""
    return role == GUEST


def resolve_team_role(team, user_id, member_row_role: str | None = None) -> str:
    """Effective role of `user_id` in `team`.

    Pass `member_row_role` when the caller already has the row in hand
    to avoid a second query; otherwise it's looked up.
    """
    if team is not None and team.owner_id is not None and str(team.owner_id) == str(user_id):
        return OWNER
    if member_row_role is not None:
        return member_row_role
    from origin.models.common.team_models import TeamMembers

    row = TeamMembers.objects.filter(
        team_id=team.team_id, attendee_id=user_id, is_deleted=False
    ).first()
    return row.member_role if row else VIEWER


def _owner_still_on_team(project, user_id) -> bool:
    """The project owner FK counts only while its holder is on the project's team, or still holds a
    seat on the project (ownership can be handed to any member, a guest too) (MIP-2829). A departure
    deletes the seat and hands the project over; this covers owners who left before that. One
    query, asked only of the owner. A project with no team (none in practice) keeps the old
    answer."""
    if project.team_id is None:
        return True
    from django.db.models import Exists, OuterRef, Q

    from origin.models.common.team_models import TeamMaster, TeamMembers
    from origin.models.project.prj_models import ProjectMembers

    return (
        TeamMaster.objects.filter(team_id=project.team_id)
        .filter(
            Q(owner_id=user_id)
            | Exists(
                TeamMembers.objects.filter(
                    team_id=OuterRef("team_id"), attendee_id=user_id, is_deleted=False
                )
            )
            | Exists(
                ProjectMembers.objects.filter(project_id=project.project_id, attendee_id=user_id)
            )
        )
        .exists()
    )


def resolve_project_role(project, user_id, member_row_role: str | None = None) -> str:
    """Effective role of `user_id` in `project`. Mirrors `resolve_team_role`."""
    if (
        project is not None
        and project.owner_id is not None
        and str(project.owner_id) == str(user_id)
        and _owner_still_on_team(project, user_id)
    ):
        return OWNER
    if member_row_role is not None:
        return member_row_role
    from origin.models.project.prj_models import ProjectMembers

    row = ProjectMembers.objects.filter(project_id=project.project_id, attendee_id=user_id).first()
    return row.member_role if row else VIEWER


def manageable_project_ids(user_id) -> set[int]:
    """Ids of the live projects where `user_id` is owner or editor, in two queries (the batch form
    of `can_manage(resolve_project_role(...))`, for callers that would otherwise ask per project)."""
    if user_id is None:
        return set()
    from django.db.models import Exists, OuterRef, Q

    from origin.models.common.team_models import TeamMaster, TeamMembers
    from origin.models.project.prj_models import ProjectMaster, ProjectMembers

    editor = ProjectMembers.objects.filter(
        attendee=user_id, member_role=EDITOR, project__is_deleted=False
    ).values_list("project_id", flat=True)
    # The owner column counts only while its holder is still on the team or holds a seat
    # (same rule as `_owner_still_on_team`).
    owned = ProjectMaster.objects.filter(owner=user_id, is_deleted=False).filter(
        Q(team__isnull=True)
        | Exists(TeamMaster.objects.filter(team_id=OuterRef("team_id"), owner_id=user_id))
        | Exists(
            TeamMembers.objects.filter(
                team_id=OuterRef("team_id"), attendee_id=user_id, is_deleted=False
            )
        )
        | Exists(ProjectMembers.objects.filter(project_id=OuterRef("pk"), attendee_id=user_id))
    )
    return {*editor, *owned.values_list("project_id", flat=True)}


# ── GM / channel mapping ───────────────────────────────────────────
#
# `ChannelMember.role` predates this feature with its own vocabulary
# (`owner | admin | member | system`) and is load-bearing for messaging,
# so it is NOT migrated. Instead the two vocabularies are mapped at the
# API boundary: `admin` (a value that existed but was never written)
# becomes `editor`, and `member` — what every current non-owner already
# is — becomes `viewer`. That means zero migration and zero changes to
# the chat write paths.
#
# `system` deliberately has no mapping: system users aren't people and
# must never appear as assignable.
CHANNEL_ROLE_EDITOR = "admin"
CHANNEL_ROLE_VIEWER = "member"

_CHANNEL_TO_MEMBER_ROLE = {
    CHANNEL_ROLE_EDITOR: EDITOR,
    CHANNEL_ROLE_VIEWER: VIEWER,
}
_MEMBER_TO_CHANNEL_ROLE = {
    EDITOR: CHANNEL_ROLE_EDITOR,
    VIEWER: CHANNEL_ROLE_VIEWER,
}


def channel_role_to_member_role(channel_role: str | None) -> str:
    """Map a stored `ChannelMember.role` onto the shared vocabulary.

    Note `"owner"` maps to VIEWER here, not OWNER. Unlike Team and
    Project, the channel table DOES store an owner value — so there are
    two sources of truth and they can disagree (an ownership transfer
    that updated `Channel.owner_id` but left a stale row behind). The FK
    is authoritative, so a row claiming ownership without backing from
    `Channel.owner_id` is treated as an ordinary member and the
    disagreement self-heals. Callers that need the owner overlay use
    `resolve_gm_role` (server) or `resolveDisplayRole` (client).
    """
    return _CHANNEL_TO_MEMBER_ROLE.get(channel_role, VIEWER)


def member_role_to_channel_role(member_role: str) -> str:
    """Inverse of the above, for writes. Only assignable roles map."""
    return _MEMBER_TO_CHANNEL_ROLE[member_role]


def resolve_gm_role(channel, user_id, member_row_role: str | None = None) -> str:
    """Effective role of `user_id` in `channel`. FK wins over the column."""
    if (
        channel is not None
        and channel.owner_id is not None
        and str(channel.owner_id) == str(user_id)
    ):
        return OWNER
    if member_row_role is not None:
        return channel_role_to_member_role(member_row_role)
    from origin.models.chat.unified_models import ChannelMember

    # The raw row is the role of a GM, and only a GM gets here: every caller in `channel_views`
    # answers a DM or a project chat (whose roles come from the project, and whose channel row
    # only mirrors it) before it asks, so a stray project-chat row is never read (MIP-1523).
    row = ChannelMember.objects.filter(channel=channel, user_id=user_id, is_deleted=False).first()
    return channel_role_to_member_role(row.role) if row else VIEWER
