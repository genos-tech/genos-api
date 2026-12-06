"""Link a mention group to a place and keep it in sync (MIP-2939, spec 3.3 and 3.8).

Everything answers 404 while the links switch is off for the team. A place the caller may not see
(a hidden project or chat they are not in, a note or folder they cannot read) answers 404 too,
never "forbidden", so the endpoints do not confirm that it exists.
"""

from __future__ import annotations

from collections import defaultdict

from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.response import Response

from origin.models.chat.auto_join_models import ChannelAutoJoin
from origin.models.common.mention_group_models import (
    MentionGroupLink,
    MentionGroupLinkHold,
    MentionGroupMaster,
)
from origin.models.common.user_models import CustomUser
from origin.services import group_links
from origin.services import mention_group_access as access
from origin.services.group_links_places import adapter_for
from origin.services.team_default_chats import eligible_user_ids
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_int, as_uuid
from origin.views.utils.scope_guards import is_guest, is_team_member

NOT_FOUND = "Not found."


def _nf():
    return Response({"error": NOT_FOUND}, status=status.HTTP_404_NOT_FOUND)


def _member_of(team_id, user) -> bool:
    return (
        bool(team_id)
        and is_team_member(team_id, user.id)
        and not is_guest(team_id, user.id)
        and bool(eligible_user_ids(team_id, [user.id]))  # a team member with a guest role too
    )


def _group(request, group_id):
    """The live group, when the caller is a non-guest member of its team and the switch is on."""
    key = as_int(group_id)
    if key is None:
        return None
    group = MentionGroupMaster.objects.filter(group_id=key, is_deleted=False).first()
    if group is None or not _member_of(group.team_id, request.user):
        return None
    if not access.links_enabled(group.team_id):
        return None
    return group


def _place(request, team_id, target_type, target_id):
    """`(adapter, place)` when the caller may see it, else `(None, None)`."""
    adapter = adapter_for(target_type, target_id, team_id)
    if adapter is None:
        return None, None
    place = adapter.load()
    if place is None or not adapter.can_see(place, request.user.id):
        return None, None
    return adapter, place


def _link_payload(link, group_name=None):
    return {
        "linkId": link.pk,
        "groupId": link.group_id,
        "groupName": group_name,
        "targetType": link.target_type,
        "targetId": link.target_id,
        "role": link.role,
        "createdBy": str(link.created_by_id) if link.created_by_id else None,
        "tsCreatedAt": link.ts_created_at.isoformat() if link.ts_created_at else None,
    }


class MentionGroupLinkView(AuthenticatedAPIView):
    def get(self, request):
        group_id = request.GET.get("group_id")
        if group_id:
            return self._for_group(request, group_id)
        return self._for_place(request)

    def _for_group(self, request, group_id):
        """The group's links for its settings page ("Linked to"). Owners and team admins only. A
        place the caller cannot see is `{hidden: true}`, with no name or id."""
        group = _group(request, group_id)
        if group is None:
            return _nf()
        state = access.group_state(group, request.user.id)
        if not access.may_administer(state):
            return Response(
                {"error": "Only the group's owners can see its links."},
                status=status.HTTP_403_FORBIDDEN,
            )
        out = []
        for link in MentionGroupLink.objects.filter(group=group).order_by("pk"):
            adapter, place = _place(request, group.team_id, link.target_type, link.target_id)
            item = _link_payload(link, group.group_name)
            if place is None:
                item = {"linkId": link.pk, "hidden": True}
            else:
                item["placeName"] = adapter.name(place)
            out.append(item)
        return Response({"links": out}, status=status.HTTP_200_OK)

    def _for_place(self, request):
        """The links on a place and who holds access through them, for the member list strip
        ("Synced with @design") and each person's "via @design". `team_id` is required."""
        team_id = as_uuid(request.GET.get("team_id"))
        target_type = request.GET.get("target_type")
        target_id = request.GET.get("target_id")
        if team_id is None or not target_type or not target_id:
            return Response(
                {"error": "team_id, target_type and target_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not _member_of(team_id, request.user) or not access.links_enabled(team_id):
            return _nf()
        adapter, place = _place(request, team_id, target_type, target_id)
        if place is None:
            return _nf()
        target_id = adapter.canonical_id(place)
        links = list(
            MentionGroupLink.objects.filter(
                team_id=team_id, target_type=target_type, target_id=str(target_id)
            ).select_related("group")
        )
        names = {ln.pk: ln.group.group_name for ln in links}
        by_user = defaultdict(list)
        by_hand = {}
        for h in MentionGroupLinkHold.objects.filter(link__in=links, excluded=False).values(
            "link_id", "user_id", "kept_by_hand"
        ):
            uid = str(h["user_id"])
            link = next(ln for ln in links if ln.pk == h["link_id"])
            by_user[uid].append({"groupId": link.group_id, "groupName": names[link.pk]})
            by_hand[uid] = by_hand.get(uid, False) or h["kept_by_hand"]
        members = [
            {"userId": uid, "via": via, "alsoByHand": by_hand.get(uid, False)}
            for uid, via in by_user.items()
        ]
        return Response(
            {
                "links": [_link_payload(ln, names[ln.pk]) for ln in links],
                "members": members,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        group = _group(request, request.data.get("group_id"))
        if group is None:
            return _nf()
        target_type = request.data.get("target_type")
        adapter, place = _place(request, group.team_id, target_type, request.data.get("target_id"))
        if place is None:
            return _nf()
        # Stored in one standard form ("7", not "07") so the unique constraint, the holds and
        # every lookup agree.
        target_id = adapter.canonical_id(place)
        # A link is lasting access, so the narrower rule: the person must be able to manage the
        # place (decision G). No role in the group is needed.
        if not adapter.can_manage(place, request.user.id):
            return Response(
                {"error": "Only the place's managers can link a group to it."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if not adapter.is_writable(place):
            return Response({"error": "This place is archived."}, status=status.HTTP_409_CONFLICT)
        role = adapter.normalize_role(request.data.get("role"))
        if role is None:
            return Response({"error": "Invalid role."}, status=status.HTTP_400_BAD_REQUEST)
        if (
            MentionGroupLink.objects.filter(
                team_id=group.team_id, target_type=target_type, target_id=str(target_id)
            ).count()
            >= group_links.MAX_LINKS_PER_PLACE
        ):
            return Response(
                {"error": "Too many groups are linked to this place. Use fewer groups."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if MentionGroupLink.objects.filter(group=group).count() >= group_links.MAX_LINKS_PER_GROUP:
            return Response(
                {"error": "This group is linked to too many places."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            with transaction.atomic():
                link = MentionGroupLink.objects.create(
                    team_id=group.team_id,
                    group=group,
                    target_type=target_type,
                    target_id=str(target_id),
                    role=role,
                    created_by_id=request.user.id,
                )
                if target_type == MentionGroupLink.CHANNEL:
                    # The link takes over a department chat's own rule for the same group
                    # (decision A). The team default chat has no group and is never touched.
                    ChannelAutoJoin.objects.filter(
                        channel_id=place.pk, mention_group=group
                    ).delete()
                result = group_links.link_created(link)
        except IntegrityError:
            return Response(
                {"error": "This group is already linked to this place."},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(
            {
                "link": _link_payload(link, group.group_name),
                "added": result["added"],
                "alreadyIn": result["already_in"],
            },
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request):
        key = as_int(request.data.get("link_id") or request.GET.get("link_id"))
        link = (
            MentionGroupLink.objects.select_related("group").filter(pk=key).first() if key else None
        )
        if link is None or link.group.is_deleted:
            return _nf()
        group = link.group
        if not _member_of(group.team_id, request.user) or not access.links_enabled(group.team_id):
            return _nf()
        keep = request.data.get("keep_people", request.GET.get("keep_people", True))
        keep = keep if isinstance(keep, bool) else str(keep).lower() not in {"0", "false", "no"}
        # The place's managers, or the group's owners and team admins.
        state = access.group_state(group, request.user.id)
        allowed = access.may_administer(state)
        if not allowed:
            adapter = adapter_for(link.target_type, link.target_id, group.team_id)
            place = adapter.load() if adapter else None
            allowed = place is not None and adapter.can_manage(place, request.user.id)
        if not allowed:
            return _nf()
        if not keep:
            # Removing people from an archived place cannot happen now; refuse rather than
            # leave rows that no hold explains.
            adapter = adapter_for(link.target_type, link.target_id, group.team_id)
            place = adapter.load() if adapter else None
            if place is not None and not adapter.is_writable(place):
                return Response(
                    {"error": "This place is archived. Restore it first, or keep the people."},
                    status=status.HTTP_409_CONFLICT,
                )
        try:
            removed = group_links.unlink(link, keep_people=keep)
        except group_links.GroupLinkRemovalError:
            return Response(
                {"error": "Could not remove everyone, nothing changed. Try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"removed": removed}, status=status.HTTP_200_OK)


class MentionGroupPreviewView(AuthenticatedAPIView):
    """`{group_id, target_type, target_id, team_id?}` -> `{eligible, alreadyIn, sample}` for "Add
    these N people now" and the link dialog. Two queries for the counts."""

    def post(self, request):
        group = _group(request, request.data.get("group_id"))
        if group is None:
            return _nf()
        adapter, place = _place(
            request, group.team_id, request.data.get("target_type"), request.data.get("target_id")
        )
        if place is None:
            return _nf()
        member_ids = list(group.members.values_list("user_id", flat=True))
        eligible = [str(u) for u in eligible_user_ids(group.team_id, member_ids)]
        already = adapter.member_ids(place, eligible)
        todo = [u for u in eligible if u not in already]
        names = list(CustomUser.objects.filter(id__in=todo[:5]).values_list("username", flat=True))
        return Response(
            {"eligible": len(eligible), "alreadyIn": len(already), "sample": names},
            status=status.HTTP_200_OK,
        )
