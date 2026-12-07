"""Link a mention group to a place and keep it in sync (MIP-2939, spec 3.3 and 3.8).

Everything answers 404 while the links switch is off for the team. A place the caller may not see
(a hidden project or chat they are not in, a note or folder they cannot read) answers 404 too,
never "forbidden", so the endpoints do not confirm that it exists.
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response

from origin.models.common.mention_group_models import MentionGroupLink
from origin.services import group_link_actions as actions
from origin.services import mention_group_access as access
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.request_validators import as_uuid

NOT_FOUND = actions.NOT_FOUND


def _nf():
    return Response({"error": NOT_FOUND}, status=status.HTTP_404_NOT_FOUND)


def _member_of(team_id, user) -> bool:
    return actions.is_group_member_of_team(team_id, user.id)


def _group(request, group_id):
    """The live group, when the caller is a non-guest member of its team and the switch is on."""
    return actions.load_group(request.user.id, group_id)


def _place(request, team_id, target_type, target_id):
    """`(adapter, place)` when the caller may see it, else `(None, None)`."""
    return actions.load_place(team_id, request.user.id, target_type, target_id)


def _refused(refused):
    body = {"error": refused.message, **refused.extra}
    return Response(body, status=refused.status)


_link_payload = actions.link_payload


class MentionGroupLinkReconfirmView(AuthenticatedAPIView):
    """`{link_id}` -> `{link}`: a manager of the place takes over a suspended link (MIP-2975)."""

    def post(self, request):
        try:
            link = actions.reconfirm_link(request.user.id, request.data.get("link_id"))
        except actions.GroupActionRefused as refused:
            return _refused(refused)
        return Response(
            {"link": _link_payload(link, link.group.group_name)}, status=status.HTTP_200_OK
        )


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
                {
                    "error": "Only the group's owners can see its links.",
                    "error_code": access.ERR_NOT_OWNER,
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        links = list(MentionGroupLink.objects.filter(group=group).order_by("pk"))
        counts = actions.link_people_counts(links)
        seen = []  # (link, adapter, place) for the places the caller can see
        for link in links:
            adapter, place = _place(request, group.team_id, link.target_type, link.target_id)
            seen.append((link, adapter, place))
        # `isPrivate` and the counts are only worked out for places the caller can see.
        private = access.private_target_keys([ln for ln, _a, pl in seen if pl is not None])
        out = []
        for link, adapter, place in seen:
            if place is None:
                out.append({"linkId": link.pk, "hidden": True})
                continue
            item = _link_payload(link, group.group_name)
            item["placeName"] = adapter.name(place)
            item["isPrivate"] = (link.target_type, link.target_id) in private
            item.update(counts.get(link.pk, {"broughtCount": 0, "alsoByHandCount": 0}))
            out.append(item)
        return Response(
            {"links": out, "whoCanChangeMembers": state["whoCanChangeMembers"]},
            status=status.HTTP_200_OK,
        )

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
        links, members, names = actions.links_on_place(team_id, target_type, target_id)
        # The suspension flag is for the people who can manage the place.
        manager = adapter.can_manage(place, request.user.id)
        return Response(
            {
                "links": [
                    _link_payload(ln, names[ln.pk], with_suspension=manager) for ln in links
                ],
                "members": members,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        group = _group(request, request.data.get("group_id"))
        if group is None:
            return _nf()
        try:
            result = actions.create_link(
                request.user.id,
                group,
                request.data.get("target_type"),
                request.data.get("target_id"),
                request.data.get("role"),
            )
        except actions.GroupActionRefused as refused:
            return _refused(refused)
        return Response(
            {
                "link": _link_payload(result["link"], group.group_name),
                "added": result["added"],
                "alreadyIn": result["already_in"],
                "whoCanChangeMembers": access.group_state(group, request.user.id)[
                    "whoCanChangeMembers"
                ],
            },
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request):
        keep = request.data.get("keep_people", request.GET.get("keep_people", True))
        keep = keep if isinstance(keep, bool) else str(keep).lower() not in {"0", "false", "no"}
        try:
            removed = actions.remove_link(
                request.user.id,
                request.data.get("link_id") or request.GET.get("link_id"),
                keep_people=keep,
            )
        except actions.GroupActionRefused as refused:
            return _refused(refused)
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
        counts = actions.preview(group, adapter, place)
        return Response(
            {
                "eligible": counts["eligible"],
                "alreadyIn": counts["already_in"],
                "sample": counts["sample"],
                "whoCanChangeMembers": access.who_can_change_after_link(
                    access.group_state(group, request.user.id), adapter.is_private(place)
                ),
            },
            status=status.HTTP_200_OK,
        )
