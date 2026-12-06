"""Who may do what with a mention group, and when its member list is locked (MIP-2939).

Everything here is behind the `MENTION_GROUP_LINKS` switch (`links_enabled`). With the switch off for
a team, the views skip every check in this module and behave exactly as they did before roles and
links existed.

The lock is COMPUTED from the group's links every time, never stored: a place made private later, or
a link removed, changes the answer at once and nothing can drift.
"""

from __future__ import annotations

import uuid
from collections import defaultdict

from django.conf import settings

from origin.models.chat.unified_models import Channel, ChannelKind
from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupMaster,
    MentionGroupRole,
)
from origin.models.common.team_models import TeamMaster
from origin.models.project.prj_models import ProjectMaster
from origin.services.member_roles import can_manage, resolve_team_role

POLICY_ANYONE = "anyone"
POLICY_MANAGERS = "managers"
POLICIES = (POLICY_ANYONE, POLICY_MANAGERS)

LOCK_REASON = "Linked to a private place: only owners and managers can change members."


def links_enabled(team_id) -> bool:
    """True when group links, roles and the lock apply to `team_id`: the global switch, or the
    team is listed in `MENTION_GROUP_LINKS_TEAMS`."""
    if getattr(settings, "MENTION_GROUP_LINKS_ENABLED", False):
        return True
    return str(team_id).strip().lower() in getattr(settings, "MENTION_GROUP_LINKS_TEAMS", ())


def is_team_admin(team_id, user_id) -> bool:
    """A team Owner or Editor: acts as owner of every group."""
    team = TeamMaster.objects.filter(team_id=team_id).only("team_id", "owner_id").first()
    if team is None:
        return False
    return can_manage(resolve_team_role(team, user_id))


def team_has_admin(team_id) -> bool:
    """The team has a live owner or editor (who can act as owner of a group with none)."""
    from origin.models.common.team_models import TeamMembers
    from origin.services.member_roles import MANAGER_ROLES

    team = TeamMaster.objects.filter(team_id=team_id).only("owner_id").first()
    if team is not None and team.owner_id is not None:
        return True
    return TeamMembers.objects.filter(
        team_id=team_id, is_deleted=False, member_role__in=list(MANAGER_ROLES)
    ).exists()


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_uuid(value):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def private_target_keys(links) -> set[tuple[str, str]]:
    """Of `links`, the `(target_type, target_id)` keys whose place is private: a private project
    (hidden or not), a private group chat, any personal note, a team folder whose effective
    visibility is not the whole team. A place that no longer exists counts as private (the safe
    side). Public project and public chat links do not lock. One query per place kind."""
    by_type = defaultdict(set)
    team_of_folder = {}
    for link in links:
        by_type[link.target_type].add(link.target_id)
        if link.target_type == MentionGroupLink.TEAM_FOLDER:
            team_of_folder[link.target_id] = link.team_id
    private: set[tuple[str, str]] = set()

    team_of = {(ln.target_type, ln.target_id): ln.team_id for ln in links}

    ids = by_type.get(MentionGroupLink.PROJECT, set())
    if ids:
        parsed = [v for v in (_as_int(tid) for tid in ids) if v is not None]
        # Public only if it is in the link's own team.
        public = {
            str(pk)
            for pk, team in ProjectMaster.objects.filter(
                project_id__in=parsed, is_private=False, is_deleted=False
            ).values_list("project_id", "team_id")
            if team == team_of.get((MentionGroupLink.PROJECT, str(pk)))
        }
        private |= {(MentionGroupLink.PROJECT, tid) for tid in ids if tid not in public}

    ids = by_type.get(MentionGroupLink.CHANNEL, set())
    if ids:
        parsed = [v for v in (_as_uuid(tid) for tid in ids) if v is not None]
        # Public only if it is a group chat of the link's own team.
        public = {
            str(pk)
            for pk, team in Channel.objects.filter(
                id__in=parsed, is_private=False, is_deleted=False, kind=ChannelKind.GM
            ).values_list("id", "team_id")
            if team == team_of.get((MentionGroupLink.CHANNEL, str(pk)))
        }
        private |= {(MentionGroupLink.CHANNEL, tid) for tid in ids if tid not in public}

    private |= {
        (MentionGroupLink.PERSONAL_NOTE, tid)
        for tid in by_type.get(MentionGroupLink.PERSONAL_NOTE, ())
    }

    ids = by_type.get(MentionGroupLink.TEAM_FOLDER, set())
    if ids:
        from origin.views.utils.note_folder_role import (
            VISIBILITY_PUBLIC,
            load_team_folder_index,
        )

        indexes = {}
        for tid in ids:
            team_id = team_of_folder[tid]
            if team_id not in indexes:
                indexes[team_id] = load_team_folder_index(team_id)
            if not _folder_is_public(indexes[team_id], _as_int(tid), VISIBILITY_PUBLIC):
                private.add((MentionGroupLink.TEAM_FOLDER, tid))
    return private


def _folder_is_public(folders, folder_id, public_value) -> bool:
    """The first ancestor (or the folder itself) that sets a visibility decides; none = not public."""
    current, seen = folder_id, set()
    while current is not None and current not in seen:
        seen.add(current)
        folder = folders.get(current)
        if folder is None:
            return False
        if folder.visibility is not None:
            return folder.visibility == public_value
        current = folder.parent_folder_id
    return False


def group_states(groups, viewer_id) -> dict[int, dict]:
    """For each group: the viewer's role, all roles, the stored and effective policy, the lock and
    the link count. Three queries however many groups (roles, links, then one per place kind)."""
    groups = list(groups)
    if not groups:
        return {}
    ids = [g.group_id for g in groups]
    roles = defaultdict(list)
    for gid, uid, role in MentionGroupRole.objects.filter(group_id__in=ids).values_list(
        "group_id", "user_id", "role"
    ):
        roles[gid].append({"userId": str(uid), "role": role})
    links = defaultdict(list)
    all_links = list(MentionGroupLink.objects.filter(group_id__in=ids))
    for link in all_links:
        links[link.group_id].append(link)
    private = private_target_keys(all_links) if all_links else set()
    admin_cache: dict = {}
    out = {}
    for g in groups:
        locked = any((ln.target_type, ln.target_id) in private for ln in links.get(g.group_id, []))
        stored = g.members_policy if g.members_policy in POLICIES else POLICY_ANYONE
        mine = next((r["role"] for r in roles[g.group_id] if r["userId"] == str(viewer_id)), None)
        if mine is None:
            if g.team_id not in admin_cache:
                admin_cache[g.team_id] = is_team_admin(g.team_id, viewer_id)
            if admin_cache[g.team_id]:
                mine = "admin"
        out[g.group_id] = {
            "myRole": mine,
            "roles": roles[g.group_id],
            "membersPolicy": stored,
            "effectivePolicy": POLICY_MANAGERS if locked else stored,
            "locked": locked,
            "lockReason": LOCK_REASON if locked else None,
            "linkCount": len(links.get(g.group_id, [])),
        }
    return out


def group_state(group: MentionGroupMaster, viewer_id) -> dict:
    return group_states([group], viewer_id)[group.group_id]


def may_change_members(state: dict) -> bool:
    """Add or remove members of the group (leaving yourself is always allowed, checked by the
    caller)."""
    if state["effectivePolicy"] == POLICY_ANYONE:
        return True
    return state["myRole"] in ("owner", "manager", "admin")


def may_edit_group(state: dict, group: MentionGroupMaster) -> bool:
    """Rename, description and delete: unchanged for an unlinked group on policy "anyone"; owners
    and team admins once it is linked or on policy "managers"."""
    if state["linkCount"] == 0 and state["membersPolicy"] == POLICY_ANYONE:
        return True
    return state["myRole"] in ("owner", "admin")


def may_administer(state: dict) -> bool:
    """Roles, the members policy, seeing and removing links: owners and team admins."""
    return state["myRole"] in ("owner", "admin")
