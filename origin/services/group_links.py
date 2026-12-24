"""Keep a place's members in sync with the mention groups linked to it (MIP-2939, spec 3.5).

Called explicitly from the code paths that change a group or a place, never as signals (seeders,
fixtures and evals write members in bulk). Every entry point is a no-op while the links switch is
off for the team, so existing behaviour does not change at all.

Access is always written as REAL member rows through the place adapters
(`group_links_places`), so search permissions, the project chat mirror and realtime behave as for a
hand invite. `MentionGroupLinkHold` records which rows a link holds:

* `kept_by_hand`: the row would exist without any link (it was there before, or was added or
  changed by hand), so leaving the group never removes it.
* `excluded`: the person left the place or was taken out by hand while held; the link never puts
  them back until a hand invite clears it.

A person held by two links stays while either holds them. One failing place costs that place only
(logged with ids, never content).
"""

from __future__ import annotations

import logging
from collections import defaultdict

from django.db import transaction

from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupLinkHold,
    MentionGroupMembers,
    MentionGroupRole,
)
from origin.services.group_links_places import adapter_for
from origin.services.mention_group_access import links_enabled
from origin.services.team_default_chats import eligible_user_ids

log = logging.getLogger(__name__)

MAX_LINKS_PER_PLACE = 20
MAX_LINKS_PER_GROUP = 50
# One request adds people to every linked place, so its work is (new people x links). Bounded so a
# single request stays short; a larger group is added in several requests.
MAX_LINKED_ADDS_PER_REQUEST = 2000


class GroupLinkRemovalError(Exception):
    """People could not be taken out of a place while removing a link's people. Raised inside the
    caller's transaction so nothing changes. `failed` are the user ids."""

    def __init__(self, failed):
        self.failed = list(failed)
        super().__init__("could not remove everyone, nothing changed")


def _s(user_ids):
    return [str(u) for u in user_ids]


def _place(link):
    """`(adapter, place)` when the place is live, in the group's team and writable, else
    `(adapter, None)`."""
    adapter = adapter_for(link.target_type, link.target_id, link.team_id)
    if adapter is None:
        return None, None
    place = adapter.load()
    if place is None or not adapter.is_writable(place):
        return adapter, None
    return adapter, place


def _apply_add(link, user_ids, *, skip_left=False) -> dict:
    """Give the group's `user_ids` access through `link`. Returns `{added, already_in}`.

    `skip_left`: people with a removed row in the place are not put back, they get the `excluded`
    marker (used when the link is created and by reconcile: whoever has a removed row then left
    before the link, or was taken out and is not held). A person who rejoins the group later is
    not checked: their removed row may be the link's own removal when they left the group."""
    if link.suspended_at is not None:
        # The creator lost the right to make this link: nobody new comes in through it.
        return {"added": 0, "already_in": 0}
    adapter, place = _place(link)
    if place is None:
        return {"added": 0, "already_in": 0}
    eligible = _s(eligible_user_ids(link.team_id, user_ids))
    if not eligible:
        return {"added": 0, "already_in": 0}
    # Every hold on this place for these people, from any link: `excluded` anywhere blocks the
    # re-add (a person who left or was taken out by hand is not put back by another group either).
    place_holds = defaultdict(list)
    for h in MentionGroupLinkHold.objects.filter(
        target_type=link.target_type, target_id=link.target_id, user_id__in=eligible
    ):
        place_holds[str(h.user_id)].append(h)
    own = {u for u, hs in place_holds.items() if any(h.link_id == link.pk for h in hs)}
    blocked = {u for u, hs in place_holds.items() if any(h.excluded for h in hs)}
    # A person who left the place before the link existed (a removed row) left on purpose: the
    # link never revives it, it writes the same `excluded` marker as a hand removal. A hand
    # invite still brings them back and clears the marker (`mark_by_hand`).
    left = (
        adapter.left_ids(place, [u for u in eligible if u not in blocked]) if skip_left else set()
    )
    if left:
        MentionGroupLinkHold.objects.filter(
            link=link, user_id__in=list(left), excluded=False
        ).update(excluded=True)
        blocked |= left
    candidates = [u for u in eligible if u not in blocked]
    # A blocked person still gets this link's own marker, so the exclusion is not lost.
    marker_only = [u for u in eligible if u in blocked and u not in own]
    in_place = adapter.member_ids(place, candidates) if candidates else set()
    role = adapter.normalize_role(link.role) or adapter.default_role
    to_add = [u for u in candidates if u not in in_place]
    added = []
    if to_add:
        try:
            with transaction.atomic():
                added = _s(adapter.add(place, to_add, role, link.pk, revive=not skip_left))
        except Exception:  # noqa: BLE001
            log.exception("group link add failed link=%s", link.pk)
            added = []
    # Holds for everyone now in the place and not yet held by this link. A person already in the
    # place for another reason is `kept_by_hand`, unless another link already holds them, whose
    # flag they share.
    now_in = set(added) | (in_place & set(candidates))
    new_users = [u for u in candidates if u in now_in and u not in own]
    rows = []
    for u in new_users:
        if place_holds.get(u):
            kept = any(h.kept_by_hand for h in place_holds[u])
        else:
            kept = u in in_place
        rows.append(
            MentionGroupLinkHold(
                link=link,
                user_id=u,
                target_type=link.target_type,
                target_id=link.target_id,
                kept_by_hand=kept,
            )
        )
    for u in marker_only:
        rows.append(
            MentionGroupLinkHold(
                link=link,
                user_id=u,
                target_type=link.target_type,
                target_id=link.target_id,
                excluded=True,
            )
        )
    if rows:
        MentionGroupLinkHold.objects.bulk_create(rows, ignore_conflicts=True)
    return {"added": len(added), "already_in": len(in_place & set(candidates))}


def _apply_remove(link, user_ids, failed=None) -> int:
    """Drop `link`'s hold on each of `user_ids`; take the access away when nothing else holds the
    person. Returns how many people lost access. When `failed` (a list) is given, the ids of the
    people whose removal raised are appended to it.

    A hold is deleted only once its person's access is settled: when the place cannot be written
    (archived) or the removal fails, the hold stays, so the row is never left looking like a hand
    row. An `excluded` hold stays too (the person is not in the place and must not be put back
    if they rejoin the group); a team leave or an unlink deletes it."""
    user_ids = _s(user_ids)
    holds = list(MentionGroupLinkHold.objects.filter(link=link, user_id__in=user_ids))
    if not holds:
        return 0
    adapter, place = _place(link)
    if place is None:
        return 0
    removable = [h for h in holds if not h.kept_by_hand and not h.excluded]
    # Kept rows lose the hold now; excluded ones keep it.
    drop_now = [h.pk for h in holds if h.kept_by_hand and not h.excluded]
    others = {
        str(u)
        for u in MentionGroupLinkHold.objects.filter(
            target_type=link.target_type,
            target_id=link.target_id,
            user_id__in=[str(h.user_id) for h in removable],
        )
        .exclude(link=link)
        .values_list("user_id", flat=True)
    }
    to_remove = [str(h.user_id) for h in removable if str(h.user_id) not in others]
    drop_now += [h.pk for h in removable if str(h.user_id) in others]
    removed = 0
    if to_remove:
        try:
            with transaction.atomic():
                gone = set(_s(adapter.remove(place, to_remove)))
                removed = len(gone)
                # Settled: gone, or not in the place any more (a protected owner keeps the hold's
                # absence too: nothing more to do for them).
                drop_now += [h.pk for h in removable if str(h.user_id) in to_remove]
        except Exception:  # noqa: BLE001
            log.exception("group link remove failed link=%s", link.pk)
            if failed is not None:
                failed.extend(to_remove)
    if drop_now:
        MentionGroupLinkHold.objects.filter(pk__in=drop_now).delete()
    return removed


def _group_user_ids(group_id) -> list:
    return list(
        MentionGroupMembers.objects.filter(group_id=group_id).values_list("user_id", flat=True)
    )


def _links_of(group):
    return list(MentionGroupLink.objects.filter(group_id=group.group_id))


# ── events ─────────────────────────────────────────────────────────────


def link_created(link) -> dict:
    """A new link: bring the group's current members in."""
    if not links_enabled(link.team_id):
        return {"added": 0, "already_in": 0}
    return _apply_add(link, _group_user_ids(link.group_id), skip_left=True)


def users_added_to_group(group, user_ids) -> None:
    """Person(s) joined a group: for each link of the group, give them access."""
    if not links_enabled(group.team_id):
        return
    for link in _links_of(group):
        _apply_add(link, user_ids)


def users_removed_from_group(group, user_ids) -> None:
    """Person(s) left a group: for each link, take away access that came only through it."""
    if not links_enabled(group.team_id):
        return
    for link in _links_of(group):
        _apply_remove(link, user_ids)


def unlink(link, *, keep_people: bool) -> int:
    """Delete a link. `keep_people`: everyone stays as a plain member. Otherwise each person the
    link brought in and nothing else holds loses access. Returns how many lost access. If any
    removal fails, nothing changes (the link and every hold stay) and `GroupLinkRemovalError` is
    raised: a person left in the place with no hold would look like a hand row forever."""
    removed = 0
    with transaction.atomic():
        if not keep_people:
            ids = list(link.holds.values_list("user_id", flat=True))
            failed: list = []
            removed = _apply_remove(link, ids, failed)
            if failed:
                # Roll back the removals that did succeed too: all or nothing.
                raise GroupLinkRemovalError(failed)
        link.delete()  # cascades the holds
    return removed


def group_deleted(group, *, keep_people: bool = True) -> None:
    """The group is deleted: keep everyone (rows become hand rows) or remove the people it
    brought in; then the links go."""
    if not links_enabled(group.team_id):
        return
    for link in _links_of(group):
        unlink(link, keep_people=keep_people)


# ── creators who lose the right (MIP-2975) ─────────────────────────────

SUSPENDED_CREATOR_LEFT = "creator_left_team"
SUSPENDED_CREATOR_LOST_RIGHTS = "creator_lost_rights"


def creator_suspension_reason(link) -> str | None:
    """Why `link` should be suspended now: its creator has left, is no longer a live non-guest member
    of the team, or can no longer manage the place (what creating the link needs today). `None`
    when the creator still qualifies or the place itself is gone (not this rule's business)."""
    from origin.services.group_link_actions import is_group_member_of_team

    if link.created_by_id is None:
        return None  # no creator on record (the account is gone): nobody to check
    if not is_group_member_of_team(link.team_id, link.created_by_id):
        return SUSPENDED_CREATOR_LEFT
    adapter = adapter_for(link.target_type, link.target_id, link.team_id)
    place = adapter.load() if adapter else None
    if place is None:
        return None
    if not adapter.can_see(place, link.created_by_id) or not adapter.can_manage(
        place, link.created_by_id
    ):
        return SUSPENDED_CREATOR_LOST_RIGHTS
    return None


def suspend_link(link, reason) -> None:
    """Mark `link` suspended (once) and write an audit row. Ids and the reason code only."""
    from django.utils import timezone

    from origin.models.common.security_event_models import SecurityAction
    from origin.services.group_link_actions import record_group_event

    if link.suspended_at is not None:
        return
    link.suspended_at = timezone.now()
    link.suspended_reason = reason
    link.save(update_fields=["suspended_at", "suspended_reason"])
    record_group_event(
        SecurityAction.ROLE_CHANGED,
        link.group,
        change="link_suspended",
        link_id=link.pk,
        place_type=link.target_type,
        place_id=link.target_id,
        reason=reason,
    )


def check_link_creator(link) -> str | None:
    """Suspend `link` when its creator no longer qualifies. Returns the reason when it did."""
    if link.suspended_at is not None:
        return None
    reason = creator_suspension_reason(link)
    if reason:
        suspend_link(link, reason)
    return reason


def creator_rights_changed(team_id, user_id, target_type=None, target_id=None) -> None:
    """Rights of `user_id` changed (a role in the team, a place or a group): suspend the links they
    made that they could no longer make. Limited to one place when given. No query beyond the
    links list while the switch is off or they made none."""
    if not links_enabled(team_id):
        return
    links = MentionGroupLink.objects.select_related("group").filter(
        team_id=team_id, created_by_id=user_id, suspended_at__isnull=True
    )
    if target_type is not None:
        links = links.filter(target_type=target_type, target_id=str(target_id))
    for link in links:
        check_link_creator(link)


def link_resumed(link) -> dict:
    """A suspended link was re-confirmed: catch the group up."""
    return _apply_add(link, _group_user_ids(link.group_id), skip_left=True)


def user_left_team(team_id, user_id) -> None:
    """A person leaves the team. Their rows are dropped by `drop_in_team_access`; this deletes
    their holds and (decision E) their group memberships in the team, so re-inviting them does not
    quietly give back private places. Their group roles (owner, manager) end too, whatever the
    switch says, so a switch turned on later finds none left behind."""
    MentionGroupRole.objects.filter(group__team_id=team_id, user_id=user_id).delete()
    if not links_enabled(team_id):
        return
    for link in MentionGroupLink.objects.select_related("group").filter(
        team_id=team_id, created_by_id=user_id, suspended_at__isnull=True
    ):
        suspend_link(link, SUSPENDED_CREATOR_LEFT)
    group_ids = list(
        MentionGroupMembers.objects.filter(team_id=team_id, user_id=user_id).values_list(
            "group_id", flat=True
        )
    )
    for link in MentionGroupLink.objects.filter(team_id=team_id, group_id__in=group_ids):
        _apply_remove(link, [user_id])
    MentionGroupLinkHold.objects.filter(link__team_id=team_id, user_id=user_id).delete()
    MentionGroupMembers.objects.filter(team_id=team_id, user_id=user_id).delete()


def _anything_on() -> bool:
    """False when no team can have links (switch off, no team listed): the by-hand hooks then cost
    no query at all."""
    from django.conf import settings

    return bool(
        getattr(settings, "MENTION_GROUP_LINKS_ENABLED", False)
        or getattr(settings, "MENTION_GROUP_LINKS_TEAMS", ())
    )


def mark_by_hand(target_type, target_id, user_id, team_id=None) -> None:
    """The person was added, or their role changed, by hand in the place: the row now stands on
    its own and the link may re-add them if they were excluded."""
    if not _anything_on():
        return
    MentionGroupLinkHold.objects.filter(
        target_type=target_type, target_id=str(target_id), user_id=user_id
    ).update(kept_by_hand=True, excluded=False)
    _recheck_creator_on_place(target_type, target_id, user_id)


def mark_excluded(target_type, target_id, user_id) -> None:
    """The person left the place or was taken out by hand: the link does not put them back."""
    if not _anything_on():
        return
    target_id = str(target_id)
    MentionGroupLinkHold.objects.filter(
        target_type=target_type, target_id=target_id, user_id=user_id
    ).update(excluded=True)
    # Every link on the place keeps the exclusion, also one that held nobody for this person: a
    # person nothing held would otherwise be put back when a group adds them, and an unlink of the
    # one link that held them would lose the marker.
    held = set(
        MentionGroupLinkHold.objects.filter(
            target_type=target_type, target_id=target_id, user_id=user_id
        ).values_list("link_id", flat=True)
    )
    rows = [
        MentionGroupLinkHold(
            link_id=pk,
            user_id=user_id,
            target_type=target_type,
            target_id=target_id,
            excluded=True,
        )
        for pk in MentionGroupLink.objects.filter(
            target_type=target_type, target_id=target_id
        ).values_list("pk", flat=True)
        if pk not in held
    ]
    if rows:
        MentionGroupLinkHold.objects.bulk_create(rows, ignore_conflicts=True)
    _recheck_creator_on_place(target_type, target_id, user_id)


def _recheck_creator_on_place(target_type, target_id, user_id) -> None:
    """The person's role in this place changed or ended: re-check links they made to it."""
    for link in MentionGroupLink.objects.select_related("group").filter(
        target_type=target_type,
        target_id=str(target_id),
        created_by_id=user_id,
        suspended_at__isnull=True,
    ):
        if links_enabled(link.team_id):
            check_link_creator(link)


def reconcile_link(link, *, apply: bool = False) -> dict:
    """Repair: desired vs actual for one link. Returns counts only. Missing = group members who
    should hold access and do not (and are not excluded); orphans = holds of people no longer in
    the group."""
    adapter, place = _place(link)
    result = {
        "link": link.pk,
        "place_ok": place is not None,
        "missing": 0,
        "orphans": 0,
        "suspended": link.suspended_at is not None,
    }
    if link.suspended_at is None:
        reason = creator_suspension_reason(link)
        if reason:
            result["suspended"] = True
            result["newly_suspended"] = True
            if apply:
                suspend_link(link, reason)
    if place is None:
        return result
    group_ids = {str(u) for u in _group_user_ids(link.group_id)}
    eligible = set(_s(eligible_user_ids(link.team_id, group_ids)))
    held = {str(h.user_id): h for h in MentionGroupLinkHold.objects.filter(link=link)}
    in_place = adapter.member_ids(place, eligible)
    missing = [u for u in eligible if u not in in_place and not (u in held and held[u].excluded)]
    unheld = [u for u in eligible if u in in_place and u not in held]
    orphans = [u for u, h in held.items() if u not in group_ids and not h.excluded]
    result["missing"] = len(missing) + len(unheld)
    result["orphans"] = len(orphans)
    if apply:
        _apply_add(link, missing + unheld, skip_left=True)  # no-op for a suspended link
        if orphans:
            _apply_remove(link, orphans)
    return result


def expand_for_mdm(team_id, group_ids, creator_id, other_ids, *, limit) -> tuple[set, str | None]:
    """One-time expansion of mention groups when a multi-person DM is created (decision C): no
    link is stored. Returns `(user_ids, error)`: the people to add (live non-guest team members of
    the groups, not the creator) joined with `other_ids`, or an error message when the total, the
    creator included, would pass `limit`. Not available while the switch is off (then `group_ids`
    is ignored by the caller)."""
    from origin.models.common.mention_group_models import MentionGroupMaster

    groups = list(
        MentionGroupMaster.objects.filter(
            group_id__in=[g for g in group_ids if isinstance(g, int)],
            team_id=team_id,
            is_deleted=False,
        )
    )
    people = {str(u) for u in other_ids}
    for group in groups:
        members = _s(eligible_user_ids(team_id, _group_user_ids(group.group_id)))
        members = [u for u in members if u != str(creator_id)]
        people |= set(members)
        if len(people) + 1 > limit:
            return people, (
                f"@{group.group_name} has {len(members)} people. A direct message holds up to "
                f"{limit}: create a group chat instead."
            )
    return people, None
