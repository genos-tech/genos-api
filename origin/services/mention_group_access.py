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
# The same reason as a code, for the app to translate (MIP-2962). `lockReason` stays as it was.
LOCK_REASON_CODE = "locked_private_place"

# Refusal codes sent as `error_code` next to `error` (MIP-2962).
ERR_MEMBERS_POLICY_MANAGERS = "members_policy_managers"
ERR_LOCKED = "locked"
ERR_NOT_OWNER = "not_owner"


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


def team_admin_role(team_id, user_id):
    """`"owner"` or `"editor"` for a team Owner or Editor, else None."""
    team = TeamMaster.objects.filter(team_id=team_id).only("team_id", "owner_id").first()
    if team is None:
        return None
    role = resolve_team_role(team, user_id)
    return role if can_manage(role) else None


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


# Link roles that let people WRITE in a place. A link to an open place only lets people in at the
# level anyone could join at (read), so a write role locks the group like a private place does.
WRITE_LINK_ROLES = ("editor", "2")


def link_locks(link, private) -> bool:
    """True when `link` locks its group's member list: the place is private, or the link gives
    write access to an open place."""
    return (link.target_type, link.target_id) in private or link.role in WRITE_LINK_ROLES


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


def who_can_change_members(roles, effective_policy, editors_act_as_owners) -> dict:
    """Who can change a group's members, from state already worked out (no query): owners and
    managers by user id, the effective members policy, whether anyone in the team can, and whether
    team Editors act as owners. Team Owners always can."""
    return {
        "owners": [r["userId"] for r in roles if r["role"] == "owner"],
        "managers": [r["userId"] for r in roles if r["role"] == "manager"],
        "membersPolicy": effective_policy,
        "anyoneCanChange": effective_policy == POLICY_ANYONE,
        "editorsActAsOwners": editors_act_as_owners,
    }


def who_can_change_after_link(state, place_is_private) -> dict:
    """The same answer for the link dialog before a link exists: a link to a private place locks the
    group, so only owners and managers (and the team Owner) would change members."""
    locked = state["locked"] or place_is_private
    policy = POLICY_MANAGERS if locked else state["effectivePolicy"]
    return who_can_change_members(state["roles"], policy, not locked)


def group_states(groups, viewer_id, lookups: dict | None = None) -> dict[int, dict]:
    """For each group: the viewer's role, all roles, the stored and effective policy, the lock and
    the link count. Three queries however many groups (roles, links, then one per place kind).
    `lookups` receives the links and private places read here, for `add_lock_places`."""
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
    all_links = list(MentionGroupLink.objects.filter(group_id__in=ids).order_by("pk"))
    for link in all_links:
        links[link.group_id].append(link)
    private = private_target_keys(all_links) if all_links else set()
    if lookups is not None:
        lookups.update(links=links, private=private)
    admin_cache: dict = {}
    out = {}
    for g in groups:
        locked = any(link_locks(ln, private) for ln in links.get(g.group_id, []))
        stored = g.members_policy if g.members_policy in POLICIES else POLICY_ANYONE
        mine = next((r["role"] for r in roles[g.group_id] if r["userId"] == str(viewer_id)), None)
        if mine is None:
            if g.team_id not in admin_cache:
                admin_cache[g.team_id] = team_admin_role(g.team_id, viewer_id)
            kind = admin_cache[g.team_id]
            # A team Editor acts as owner of every group, except one that is locked (linked to a
            # private place or by a write link): there only the Owner does (MIP-2975).
            if kind == "owner" or (kind is not None and not locked):
                mine = "admin"
        out[g.group_id] = {
            "myRole": mine,
            "roles": roles[g.group_id],
            "membersPolicy": stored,
            "effectivePolicy": POLICY_MANAGERS if locked else stored,
            "locked": locked,
            "lockReason": LOCK_REASON if locked else None,
            "lockReasonCode": LOCK_REASON_CODE if locked else None,
            "linkCount": len(links.get(g.group_id, [])),
            "editorsActAsOwners": not locked,
            "whoCanChangeMembers": who_can_change_members(
                roles[g.group_id], POLICY_MANAGERS if locked else stored, not locked
            ),
        }
    return out


def refusal_code_for_members(state: dict) -> str:
    """Why `may_change_members` said no: the lock wins over the members policy."""
    return ERR_LOCKED if state["locked"] else ERR_MEMBERS_POLICY_MANAGERS


def add_lock_places(groups, states, viewer_id, lookups: dict | None = None) -> None:
    """Add `lockPlace` to the state of every locked group: the name of the first private linked
    place the VIEWER can see (`{targetType, name}`), or None when the viewer sees none of them, so
    the name of a place they cannot open never leaves the server. Not-locked groups get no key,
    which keeps their payload as it was. Queries only for locked groups, stops at the first
    visible place and reads each place once. `lookups` is what `group_states` filled in for the
    same groups; without it the links are read here."""
    from origin.services.group_links_places import adapter_for

    locked = [g for g in groups if states.get(g.group_id, {}).get("locked")]
    if not locked:
        return
    if lookups:
        all_links, private = lookups["links"], lookups["private"]
    else:
        all_links = defaultdict(list)
        for link in MentionGroupLink.objects.filter(
            group_id__in=[g.group_id for g in locked]
        ).order_by("pk"):
            all_links[link.group_id].append(link)
        private = private_target_keys([ln for lns in all_links.values() for ln in lns])
    seen: dict = {}  # (type, id, team) -> the name the viewer may see, or None
    for g in locked:
        found = None
        for link in all_links.get(g.group_id, []):
            if not link_locks(link, private):
                continue
            key = (link.target_type, link.target_id, g.team_id)
            if key not in seen:
                adapter = adapter_for(*key)
                place = adapter.load() if adapter else None
                visible = place is not None and adapter.can_see(place, viewer_id)
                seen[key] = (
                    {"targetType": link.target_type, "name": adapter.name(place)}
                    if visible
                    else None
                )
            if seen[key] is not None:
                found = dict(seen[key])
                break
        states[g.group_id]["lockPlace"] = found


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
