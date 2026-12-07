"""The actions a person can take on a mention group's links, roles and policy (MIP-2939, MIP-2941).

One home for the rules, called by the REST views (`mention_group_link_views`,
`mention_group_views`) and by the MCP tools, so an AI app does exactly what the app does and the two
cannot drift. Every function takes the acting user's id, never a request.

A refusal is a `GroupActionRefused(status, message)`; the REST views turn it into the same response
they always sent, the MCP tools turn it into a suggestion. A group or place the actor may not see
refuses with 404 and one wording, so nothing here confirms that a hidden thing exists. Everything is
behind the links switch: while it is off for the team, `load_group` answers "not found".
"""

from __future__ import annotations

from collections import defaultdict

from django.db import IntegrityError, transaction
from django.db.models import Count

from origin.models.chat.auto_join_models import ChannelAutoJoin
from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupLinkHold,
    MentionGroupMaster,
    MentionGroupRole,
)
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.user_models import CustomUser
from origin.services import group_links
from origin.services import mention_group_access as access
from origin.services.group_links_places import adapter_for
from origin.services.security_events import record_security_event
from origin.services.team_default_chats import eligible_user_ids
from origin.views.utils.request_validators import as_int
from origin.views.utils.scope_guards import is_guest, is_team_member

NOT_FOUND = "Not found."


class GroupActionRefused(Exception):
    """A refused action: an HTTP-style `status`, a `message`, and optional extra payload."""

    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


def _not_found():
    return GroupActionRefused(404, NOT_FOUND)


def is_group_member_of_team(team_id, user_id) -> bool:
    """A live, non-guest member of the team (the people who may use mention groups)."""
    return (
        bool(team_id)
        and is_team_member(team_id, user_id)
        and not is_guest(team_id, user_id)
        and bool(eligible_user_ids(team_id, [user_id]))  # a team member with a guest role too
    )


def load_group(user_id, group_id) -> MentionGroupMaster | None:
    """The live group, when the actor is a non-guest member of its team and the links switch is on
    for that team. `None` otherwise (callers answer 404 / "not found")."""
    key = as_int(group_id)
    if key is None:
        return None
    group = MentionGroupMaster.objects.filter(group_id=key, is_deleted=False).first()
    if group is None or not is_group_member_of_team(group.team_id, user_id):
        return None
    if not access.links_enabled(group.team_id):
        return None
    return group


def lock_group(group) -> MentionGroupMaster | None:
    """Lock the group's row until the surrounding transaction ends, so a link created, a member
    added or removed and a role or policy read all see one another in order. Call inside
    `transaction.atomic()`, before reading the group's links. `None` when the group is gone."""
    return MentionGroupMaster.objects.select_for_update().filter(pk=group.pk).first()


def load_place(team_id, actor_id, target_type, target_id):
    """`(adapter, place)` when the actor may see the place, else `(None, None)`."""
    adapter = adapter_for(target_type, target_id, team_id)
    if adapter is None:
        return None, None
    place = adapter.load()
    if place is None or not adapter.can_see(place, actor_id):
        return None, None
    return adapter, place


def record_group_event(action, group, **metadata) -> None:
    """One audit row for a change to a group's links, roles or policy: ids, a role name and counts
    only. The actor and address come from the request."""
    record_security_event(
        action,
        team_id=group.team_id,
        target_type="mention_group",
        target_id=str(group.group_id),
        target_label=group.group_name,
        metadata={"group_id": group.group_id, **metadata},
    )


def link_payload(link, group_name=None, *, with_suspension=True) -> dict:
    """The link as the API sends it. `with_suspension` adds `suspended` and `suspendedReason`
    (MIP-2975): for the group's owners and the place's managers only."""
    payload = {
        "linkId": link.pk,
        "groupId": link.group_id,
        "groupName": group_name,
        "targetType": link.target_type,
        "targetId": link.target_id,
        "role": link.role,
        "createdBy": str(link.created_by_id) if link.created_by_id else None,
        "tsCreatedAt": link.ts_created_at.isoformat() if link.ts_created_at else None,
    }
    if with_suspension:
        payload["suspended"] = link.suspended_at is not None
        payload["suspendedReason"] = (link.suspended_reason or None) if link.suspended_at else None
    return payload


def reconfirm_link(actor_id, link_id) -> MentionGroupLink:
    """A manager of the place takes over a suspended link: they become its creator, the flag goes
    and the group is caught up. 404 for a link or place the actor cannot see; 403 when they cannot
    manage the place; 409 when the link is not suspended."""
    key = as_int(link_id)
    link = MentionGroupLink.objects.select_related("group").filter(pk=key).first() if key else None
    if link is None or link.group.is_deleted:
        raise _not_found()
    group = link.group
    if not is_group_member_of_team(group.team_id, actor_id) or not access.links_enabled(
        group.team_id
    ):
        raise _not_found()
    adapter, place = load_place(group.team_id, actor_id, link.target_type, link.target_id)
    if place is None:
        raise _not_found()
    if not adapter.can_manage(place, actor_id):
        raise GroupActionRefused(403, "Only the place's managers can confirm this link.")
    if link.suspended_at is None:
        raise GroupActionRefused(409, "This link is not suspended.")
    previous = link.created_by_id
    reason = link.suspended_reason
    link.created_by_id = actor_id
    link.suspended_at = None
    link.suspended_reason = ""
    link.save(update_fields=["created_by", "suspended_at", "suspended_reason"])
    result = group_links.link_resumed(link)
    record_group_event(
        SecurityAction.ROLE_CHANGED,
        group,
        change="link_reconfirmed",
        link_id=link.pk,
        place_type=link.target_type,
        place_id=link.target_id,
        reason=reason,
        previous_creator=str(previous) if previous else None,
        added=result["added"],
    )
    return link


# ── links ──────────────────────────────────────────────────────────────


def create_link(actor_id, group, target_type, target_id, role) -> dict:
    """Link `group` to a place and bring its members in ("Keep in sync"). Returns
    `{link, added, already_in}`. Needs the right to manage the place (decision G), not a role in
    the group."""
    adapter, place = load_place(group.team_id, actor_id, target_type, target_id)
    if place is None:
        raise _not_found()
    # Stored in one standard form ("7", not "07") so the unique constraint, the holds and every
    # lookup agree.
    canonical = adapter.canonical_id(place)
    # A link is lasting access, so the narrower rule: the person must be able to manage the place.
    if not adapter.can_manage(place, actor_id):
        raise GroupActionRefused(403, "Only the place's managers can link a group to it.")
    if not adapter.is_writable(place):
        raise GroupActionRefused(409, "This place is archived.")
    role = adapter.normalize_role(role)
    if role is None:
        raise GroupActionRefused(400, "Invalid role.")
    if (
        MentionGroupLink.objects.filter(
            team_id=group.team_id, target_type=target_type, target_id=str(canonical)
        ).count()
        >= group_links.MAX_LINKS_PER_PLACE
    ):
        raise GroupActionRefused(400, "Too many groups are linked to this place. Use fewer groups.")
    if MentionGroupLink.objects.filter(group=group).count() >= group_links.MAX_LINKS_PER_GROUP:
        raise GroupActionRefused(400, "This group is linked to too many places.")
    try:
        with transaction.atomic():
            if lock_group(group) is None:
                raise _not_found()
            link = MentionGroupLink.objects.create(
                team_id=group.team_id,
                group=group,
                target_type=target_type,
                target_id=str(canonical),
                role=role,
                created_by_id=actor_id,
            )
            if target_type == MentionGroupLink.CHANNEL:
                # The link takes over a department chat's own rule for the same group (decision
                # A). The team default chat has no group and is never touched.
                ChannelAutoJoin.objects.filter(channel_id=place.pk, mention_group=group).delete()
            result = group_links.link_created(link)
    except IntegrityError:
        raise GroupActionRefused(409, "This group is already linked to this place.")
    record_group_event(
        SecurityAction.MEMBER_ADDED,
        group,
        via="group_link_created",
        link_id=link.pk,
        place_type=target_type,
        place_id=str(canonical),
        role=role,
        added=result["added"],
    )
    return {"link": link, "added": result["added"], "already_in": result["already_in"]}


def remove_link(actor_id, link_id, *, keep_people: bool = True) -> int:
    """Unlink. Allowed to the place's managers and the group's owners / team admins. Returns how
    many people lost access (always 0 when `keep_people`)."""
    key = as_int(link_id)
    link = MentionGroupLink.objects.select_related("group").filter(pk=key).first() if key else None
    if link is None or link.group.is_deleted:
        raise _not_found()
    group = link.group
    if not is_group_member_of_team(group.team_id, actor_id) or not access.links_enabled(
        group.team_id
    ):
        raise _not_found()
    state = access.group_state(group, actor_id)
    allowed = access.may_administer(state)
    adapter = adapter_for(link.target_type, link.target_id, group.team_id)
    place = adapter.load() if adapter else None
    if not allowed:
        allowed = place is not None and adapter.can_manage(place, actor_id)
    if not allowed:
        raise _not_found()
    if not keep_people and place is not None and not adapter.is_writable(place):
        # Removing people from an archived place cannot happen now; refuse rather than leave rows
        # that no hold explains.
        raise GroupActionRefused(
            409, "This place is archived. Restore it first, or keep the people."
        )
    link_id, place_type, place_id = link.pk, link.target_type, link.target_id
    try:
        removed = group_links.unlink(link, keep_people=keep_people)
    except group_links.GroupLinkRemovalError:
        # Everything was rolled back: the link and every person are as they were.
        raise GroupActionRefused(502, "Could not remove everyone, nothing changed. Try again.")
    record_group_event(
        SecurityAction.MEMBER_REMOVED,
        group,
        via="group_link_removed",
        link_id=link_id,
        place_type=place_type,
        place_id=place_id,
        keep_people=keep_people,
        removed=removed,
    )
    return removed


def unlink_group_from_place(actor_id, group, target_type, target_id, *, keep_people=True) -> int:
    """Remove the link between `group` and one place (found by place, for tools that name the
    place and the group rather than a link id). 404 when there is no such link or the actor cannot
    see the place."""
    adapter, place = load_place(group.team_id, actor_id, target_type, target_id)
    if place is None:
        raise _not_found()
    link = MentionGroupLink.objects.filter(
        group=group, target_type=target_type, target_id=str(adapter.canonical_id(place))
    ).first()
    if link is None:
        raise _not_found()
    return remove_link(actor_id, link.pk, keep_people=keep_people)


def preview(group, adapter, place) -> dict:
    """`{eligible, already_in, sample}` for "Add these N people now" and the link dialog."""
    member_ids = list(group.members.values_list("user_id", flat=True))
    eligible = [str(u) for u in eligible_user_ids(group.team_id, member_ids)]
    already = adapter.member_ids(place, eligible)
    todo = [u for u in eligible if u not in already]
    names = list(CustomUser.objects.filter(id__in=todo[:5]).values_list("username", flat=True))
    return {"eligible": len(eligible), "already_in": len(already), "sample": names}


def eligible_members(group) -> list[str]:
    """The group's current live non-guest team members, as the "Add these N people now" mode and a
    link both resolve them."""
    member_ids = list(group.members.values_list("user_id", flat=True))
    return [str(u) for u in eligible_user_ids(group.team_id, member_ids)]


def link_people_counts(links) -> dict:
    """Per link id: `broughtCount` (people held only by the link: they lose access on an unlink
    that does not keep people) and `alsoByHandCount` (people the link holds who are also there by
    hand: they stay either way). People taken out or who left (`excluded`) count in neither. One
    query."""
    ids = [ln.pk for ln in links]
    out = {pk: {"broughtCount": 0, "alsoByHandCount": 0} for pk in ids}
    if not ids:
        return out
    for row in (
        MentionGroupLinkHold.objects.filter(link_id__in=ids, excluded=False)
        .values("link_id", "kept_by_hand")
        .annotate(n=Count("pk"))
    ):
        key = "alsoByHandCount" if row["kept_by_hand"] else "broughtCount"
        out[row["link_id"]][key] = row["n"]
    return out


def links_on_place(team_id, target_type, target_id):
    """`(links, members)` for a place: its links and, per person held through them, the groups they
    are in via and whether they are also there by hand. `target_id` must be canonical."""
    links = list(
        MentionGroupLink.objects.filter(
            team_id=team_id, target_type=target_type, target_id=str(target_id)
        ).select_related("group")
    )
    names = {ln.pk: ln.group.group_name for ln in links}
    group_of = {ln.pk: ln.group_id for ln in links}
    by_user = defaultdict(list)
    by_hand = {}
    for h in MentionGroupLinkHold.objects.filter(link__in=links, excluded=False).values(
        "link_id", "user_id", "kept_by_hand"
    ):
        uid = str(h["user_id"])
        by_user[uid].append({"groupId": group_of[h["link_id"]], "groupName": names[h["link_id"]]})
        by_hand[uid] = by_hand.get(uid, False) or h["kept_by_hand"]
    members = [
        {"userId": uid, "via": via, "alsoByHand": by_hand.get(uid, False)}
        for uid, via in by_user.items()
    ]
    return links, members, names


# ── roles and policy ───────────────────────────────────────────────────


def set_member_role(actor_id, group, user_id, role) -> None:
    """Set (`owner` / `manager`) or clear (`None`) a person's role in the group. Owners and team
    admins only; the person must be a live non-guest member of the team; a group keeps an owner
    unless a team admin can act as one."""
    state = access.group_state(group, actor_id)
    if not access.may_administer(state):
        raise GroupActionRefused(
            403, "Only the group's owners can change roles.", error_code=access.ERR_NOT_OWNER
        )
    if role not in (None, *MentionGroupRole.ROLES):
        raise GroupActionRefused(400, "role must be 'owner', 'manager' or null.")
    if role is not None and not eligible_user_ids(group.team_id, [user_id]):
        raise GroupActionRefused(400, "The person must be a member of this team.")
    with transaction.atomic():
        if role is None:
            MentionGroupRole.objects.filter(group=group, user_id=user_id).delete()
        else:
            MentionGroupRole.objects.update_or_create(
                group=group,
                user_id=user_id,
                defaults={"role": role, "added_by_id": actor_id},
            )
        # A group keeps an owner unless a team admin can act as one (the team's owner always can,
        # so in practice this guards a team whose owner row is gone). Raising rolls back.
        if not MentionGroupRole.objects.filter(
            group=group, role="owner"
        ).exists() and not access.team_has_admin(group.team_id):
            raise GroupActionRefused(400, "A group must keep at least one owner.")
    record_group_event(
        SecurityAction.ROLE_CHANGED,
        group,
        change="group_role",
        user_id=str(user_id),
        role=role,
    )
    group_links.creator_rights_changed(group.team_id, user_id)


def check_policy_change(state, policy) -> None:
    """Refuse a change of "who can change members" the actor may not make: not an owner / team
    admin (403), an unknown value (400), or loosening while the group is locked (409)."""
    if policy not in access.POLICIES:
        raise GroupActionRefused(400, "members_policy must be 'anyone' or 'managers'.")
    if not access.may_administer(state):
        raise GroupActionRefused(
            403,
            "Only the group's owners can change who may edit members.",
            error_code=access.ERR_NOT_OWNER,
        )
    # A locked group may be tightened but not loosened.
    if state["locked"] and policy == access.POLICY_ANYONE and state["membersPolicy"] != policy:
        raise GroupActionRefused(409, access.LOCK_REASON, locked=True, error_code=access.ERR_LOCKED)


def set_members_policy(actor_id, group, policy) -> None:
    """Save "who can change members" (`anyone` / `managers`) after `check_policy_change`."""
    check_policy_change(access.group_state(group, actor_id), policy)
    group.members_policy = policy
    group.save(update_fields=["members_policy", "ts_updated_at"])
    record_group_event(
        SecurityAction.ROLE_CHANGED, group, change="members_policy", members_policy=policy
    )
