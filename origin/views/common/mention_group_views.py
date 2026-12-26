from collections import defaultdict

from django.db import transaction
from django.db.models import Exists, OuterRef
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.mention_group_models import (
    MentionGroupMaster,
    MentionGroupMembers,
    MentionGroupRole,
)
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMembers
from origin.services import group_link_actions as actions
from origin.services import group_links
from origin.services import mention_group_access as access
from origin.services.realtime_push import announced_by_sockets
from origin.services.team_default_chats import add_group_members_to_chat
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.batch_limits import MAX_GROUP_MEMBERS_PER_ADD, check_batch_size
from origin.views.utils.request_validators import as_int, as_uuid, is_own_user_id
from origin.views.utils.scope_guards import is_guest, is_live_team_member, is_team_member


def _require_team(request, team_id):
    """`None` when the caller belongs to `team_id`, else a 404 `Response`.

    404 rather than 403 for the usual reason (`scope_guards`): it must
    not confirm that an id names a real team.

    Guests are refused deliberately. A mention group is a team-wide
    directory construct — its whole purpose is to name a set of
    colleagues — and handing an external collaborator the org chart is
    exactly the enumeration the guest model exists to prevent.
    """
    if not team_id:
        return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
    if not is_live_team_member(team_id, request.user.id) or is_guest(team_id, request.user.id):
        return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
    return None


def _require_group(request, group_id):
    """`(group, None)` when allowed, `(None, Response)` otherwise.

    Group ids are sequential integers, so resolving one and acting on it
    without checking the caller's team let anyone walk the id space —
    reading a team's org chart, renaming its groups, or deleting them.
    """
    if not group_id:
        return None, Response(
            {"error": "group_id is required."}, status=status.HTTP_400_BAD_REQUEST
        )
    group = MentionGroupMaster.objects.filter(group_id=group_id, is_deleted=False).first()
    if (
        group is None
        or not is_live_team_member(group.team_id, request.user.id)
        or is_guest(group.team_id, request.user.id)
    ):
        return None, Response(
            {"error": "Mention group not found."}, status=status.HTTP_404_NOT_FOUND
        )
    return group, None


def _check_lengths(name=None, description=None):
    """A 400 naming the limit when a name or description is longer than its column (else the
    database refuses it with a 500). `None` for a value that was not sent."""
    name_max = MentionGroupMaster._meta.get_field("group_name").max_length
    desc_max = MentionGroupMaster._meta.get_field("description").max_length
    if name is not None and len(name) > name_max:
        return Response(
            {"error": f"group_name takes at most {name_max} characters.", "limit": name_max},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if description is not None and len(description) > desc_max:
        return Response(
            {"error": f"description takes at most {desc_max} characters.", "limit": desc_max},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def _forbidden(message, code=None):
    body = {"error": message}
    if code:
        body["error_code"] = code
    return Response(body, status=status.HTTP_403_FORBIDDEN)


def _state_for(request, group):
    """The group's roles and lock for the caller, or `None` while the links switch is off for the
    group's team (then no role or lock applies and the views behave as they always did)."""
    if not access.links_enabled(group.team_id):
        return None
    return access.group_state(group, request.user.id)


def _serialize_group(group: MentionGroupMaster, member_user_ids: list, state=None) -> dict:
    """Wire-shape returned to the frontend. camelCase to match the
    convention used by team_views / project_views. `state` (roles, policy, lock, link count) is
    added only while the links switch is on."""
    payload = {
        "groupId": group.group_id,
        "groupName": group.group_name,
        "description": group.description or "",
        "memberCount": len(member_user_ids),
        "memberUserIds": member_user_ids,
        "createdBy": str(group.created_by_id) if group.created_by_id else None,
        "tsCreatedAt": group.ts_created_at.isoformat() if group.ts_created_at else None,
        "tsUpdatedAt": group.ts_updated_at.isoformat() if group.ts_updated_at else None,
    }
    if state is not None:
        payload.update(state)
        # How many places a group is linked to is for the people who can see and remove the links.
        if not access.may_administer(state):
            payload.pop("linkCount", None)
    return payload


class MentionGroupView(AuthenticatedAPIView):
    """CRUD for the group itself. POST creates, GET lists all groups in
    a team (with their resolved member ids inline so the frontend mention
    picker can render member-count chips without a second round trip),
    PUT updates name / description, DELETE soft-deletes."""

    def post(self, request):
        team_id = request.data.get("team_id")
        group_name = (request.data.get("group_name") or "").strip().lower()
        description = request.data.get("description") or ""
        claimed_creator = request.data.get("created_by")

        if not team_id or not group_name:
            return Response(
                {"error": "team_id and group_name are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if res := _require_team(request, team_id):
            return res
        if res := _check_lengths(group_name, description):
            return res
        # The creator is the caller, always. `created_by` was stored as sent,
        # so a member could attribute a group to a colleague (and a value that
        # was not a user id at all was a 500). The app sends the caller's own
        # id, which is still accepted; anybody else's is refused.
        if claimed_creator is not None and not is_own_user_id(claimed_creator, request.user):
            return Response(
                {"error": "created_by must be your own user id."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if MentionGroupMaster.objects.filter(
            team_id=team_id, group_name=group_name, is_deleted=False
        ).exists():
            return Response(
                {"error": "A mention group with this name already exists in the team."},
                status=status.HTTP_409_CONFLICT,
            )

        group = MentionGroupMaster.objects.create(
            team_id=team_id,
            group_name=group_name,
            description=description,
            created_by_id=request.user.id,
        )
        # The creator owns the group (MIP-2939). Written whatever the switch says, so a group made
        # before a team is switched on already has its owner; nothing reads it while off.
        MentionGroupRole.objects.get_or_create(
            group=group,
            user_id=request.user.id,
            defaults={"role": MentionGroupRole.OWNER, "added_by_id": request.user.id},
        )
        state = (
            access.group_state(group, request.user.id) if access.links_enabled(team_id) else None
        )
        return Response(_serialize_group(group, [], state), status=status.HTTP_201_CREATED)

    def get(self, request):
        team_id = request.GET.get("team_id")
        if res := _require_team(request, team_id):
            return res

        groups = list(
            MentionGroupMaster.objects.filter(team_id=team_id, is_deleted=False).order_by(
                "group_name"
            )
        )
        if not groups:
            return Response({"mentionGroups": []}, status=status.HTTP_200_OK)

        # One round trip for all member rows across the listed groups,
        # then group in Python. Avoids N+1 on the per-group member fetch.
        member_rows = MentionGroupMembers.objects.filter(
            group_id__in=[g.group_id for g in groups]
        ).values_list("group_id", "user_id")
        by_group = defaultdict(list)
        for group_id, user_id in member_rows:
            by_group[group_id].append(str(user_id))

        lookups: dict = {}
        states = (
            access.group_states(groups, request.user.id, lookups)
            if access.links_enabled(team_id)
            else {}
        )
        # `lockPlace` costs a few queries per locked group, so the list only adds it on request
        # (`include=lockPlace`); the single-group answers (PUT, roles) always carry it.
        if "lockPlace" in (request.GET.get("include") or "").split(","):
            access.add_lock_places(groups, states, request.user.id, lookups)
        payload = [
            _serialize_group(g, by_group.get(g.group_id, []), states.get(g.group_id))
            for g in groups
        ]
        return Response({"mentionGroups": payload}, status=status.HTTP_200_OK)

    def put(self, request):
        group_id = request.data.get("group_id")
        group, err = _require_group(request, group_id)
        if err:
            return err

        state = _state_for(request, group)
        policy_changed = False
        if state is not None:
            touches_group = "group_name" in request.data or "description" in request.data
            if touches_group and not access.may_edit_group(state, group):
                return _forbidden(
                    "Only the group's owners can rename or edit it.", access.ERR_NOT_OWNER
                )
            if "members_policy" in request.data:
                policy = request.data.get("members_policy")
                try:
                    actions.check_policy_change(state, policy)
                except actions.GroupActionRefused as refused:
                    return Response(
                        {"error": refused.message, **refused.extra}, status=refused.status
                    )
                group.members_policy = policy
                policy_changed = True
        if res := _check_lengths(
            (request.data.get("group_name") or "").strip().lower()
            if "group_name" in request.data
            else None,
            (request.data.get("description") or "") if "description" in request.data else None,
        ):
            return res
        # Partial update — only touch fields the caller supplied.
        if "group_name" in request.data:
            new_name = (request.data.get("group_name") or "").strip().lower()
            if not new_name:
                return Response(
                    {"error": "group_name cannot be empty."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if (
                MentionGroupMaster.objects.filter(
                    team_id=group.team_id, group_name=new_name, is_deleted=False
                )
                .exclude(group_id=group_id)
                .exists()
            ):
                return Response(
                    {"error": "A mention group with this name already exists in the team."},
                    status=status.HTTP_409_CONFLICT,
                )
            group.group_name = new_name
        if "description" in request.data:
            group.description = request.data.get("description") or ""
        group.save()
        if policy_changed:
            actions.record_group_event(
                SecurityAction.ROLE_CHANGED,
                group,
                change="members_policy",
                members_policy=group.members_policy,
            )
        if state is not None:
            state = access.group_state(group, request.user.id)
            access.add_lock_places([group], {group.group_id: state}, request.user.id)

        member_ids = [
            str(uid)
            for uid in MentionGroupMembers.objects.filter(group_id=group_id).values_list(
                "user_id", flat=True
            )
        ]
        return Response(_serialize_group(group, member_ids, state), status=status.HTTP_200_OK)

    def delete(self, request):
        group_id = request.GET.get("group_id") or request.data.get("group_id")
        if not group_id:
            return Response(
                {"error": "group_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        group, err = _require_group(request, group_id)
        if err:
            return err
        state = _state_for(request, group)
        if state is not None and not access.may_edit_group(state, group):
            return _forbidden("Only the group's owners can delete it.", access.ERR_NOT_OWNER)
        # Soft-delete keeps existing message bodies stable; the resolve
        # endpoint returns an empty member set so live fan-out skips them.
        keep = request.data.get("keep_people", request.GET.get("keep_people", True))
        keep = keep if isinstance(keep, bool) else str(keep).lower() not in {"0", "false", "no"}
        try:
            with transaction.atomic():
                group.is_deleted = True
                group.save(update_fields=["is_deleted", "ts_updated_at"])
                # Linked places: keep everyone as plain members, or remove the people the group
                # brought in. Then the links go. A no-op while the switch is off.
                group_links.group_deleted(group, keep_people=keep)
        except group_links.GroupLinkRemovalError:
            return Response(
                {"error": "Could not remove everyone, nothing changed. Try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"groupId": group.group_id}, status=status.HTTP_200_OK)


class MentionGroupMembersView(AuthenticatedAPIView):
    """Member management. POST accepts a list of user_ids to add (idempotent
    — already-joined users are silently skipped). DELETE removes a single
    user from a group. GET lists the members of a group."""

    def post(self, request):
        group_id = request.data.get("group_id")
        user_ids = request.data.get("user_ids") or []
        claimed_adder = request.data.get("added_by")
        if not group_id or not user_ids:
            return Response(
                {"error": "group_id and user_ids are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if isinstance(user_ids, list) and (
            res := check_batch_size(user_ids, MAX_GROUP_MEMBERS_PER_ADD, "user_ids")
        ):
            return res

        group, err = _require_group(request, group_id)
        if err:
            return err
        # The group row is locked first, so the lock below is worked out from the links as they
        # are while this request writes, not as they were a moment before.
        with transaction.atomic():
            if actions.lock_group(group) is None:
                return Response(
                    {"error": "Mention group not found."}, status=status.HTTP_404_NOT_FOUND
                )
            return self._add_locked(request, group, group_id, user_ids, claimed_adder)

    def _add_locked(self, request, group, group_id, user_ids, claimed_adder):
        state = _state_for(request, group)
        if state is not None and not access.may_change_members(state):
            return _forbidden(
                state["lockReason"] or "Only the group's owners and managers can change members.",
                access.refusal_code_for_members(state),
            )

        # Same rule as `created_by` on the group: the adder is the caller.
        if claimed_adder is not None and not is_own_user_id(claimed_adder, request.user):
            return Response(
                {"error": "added_by must be your own user id."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # A group names colleagues. Any user id used to be accepted, so a member
        # could put someone from another team (or an id that is no user, a 500)
        # into the team's group, and an @group mention would then reach them.
        # Checked up front: one outsider and nothing is added.
        if not isinstance(user_ids, list) or not all(
            is_team_member(group.team_id, uid) for uid in user_ids
        ):
            return Response(
                {"error": "user_ids must all be members of this team."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing = set(
            MentionGroupMembers.objects.filter(group_id=group_id).values_list("user_id", flat=True)
        )
        existing_ids = {str(e) for e in existing}
        to_create = [
            MentionGroupMembers(
                team_id=group.team_id,
                group_id=group_id,
                user_id=uid,
                added_by_id=request.user.id,
            )
            for uid in user_ids
            if str(uid) not in existing_ids
        ]
        # Every new person is added to every linked place, so the work of one request is bounded.
        if state is not None and state["linkCount"] and to_create:
            cap = max(1, group_links.MAX_LINKED_ADDS_PER_REQUEST // state["linkCount"])
            if len(to_create) > cap:
                return Response(
                    {
                        "error": f"This group is linked to places: add at most {cap} people "
                        "at a time.",
                        "limit": cap,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if to_create:
            with transaction.atomic():
                MentionGroupMembers.objects.bulk_create(to_create, ignore_conflicts=True)
                # A department's chat takes its group's members (MIP-1708). Removal, below,
                # does not take them out again.
                add_group_members_to_chat(
                    group,
                    [m.user_id for m in to_create],
                    announce=not announced_by_sockets(request),
                )
                # Linked places take the new members in (MIP-2939); a no-op while the switch is off.
                group_links.users_added_to_group(group, [m.user_id for m in to_create])

        all_member_ids = [
            str(uid)
            for uid in MentionGroupMembers.objects.filter(group_id=group_id).values_list(
                "user_id", flat=True
            )
        ]
        return Response(
            {
                "groupId": int(group_id),
                "memberUserIds": all_member_ids,
                "memberCount": len(all_member_ids),
            },
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request):
        group_id = request.GET.get("group_id") or request.data.get("group_id")
        user_id = request.GET.get("user_id") or request.data.get("user_id")
        if not user_id:
            return Response(
                {"error": "group_id and user_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        group, err = _require_group(request, group_id)
        if err:
            return err
        with transaction.atomic():
            # Locked before the links are read, so a link made at the same moment is not missed.
            if actions.lock_group(group) is None:
                return Response(
                    {"error": "Mention group not found."}, status=status.HTTP_404_NOT_FOUND
                )
            state = _state_for(request, group)
            # Leaving a group yourself only takes away your own access, so it is always allowed.
            if (
                state is not None
                and str(user_id) != str(request.user.id)
                and not access.may_change_members(state)
            ):
                return _forbidden(
                    state["lockReason"]
                    or "Only the group's owners and managers can change members.",
                    access.refusal_code_for_members(state),
                )
            MentionGroupMembers.objects.filter(group_id=group_id, user_id=user_id).delete()
            # Access that came only through this group goes with it (decision A).
            group_links.users_removed_from_group(group, [user_id])
        remaining = [
            str(uid)
            for uid in MentionGroupMembers.objects.filter(group_id=group_id).values_list(
                "user_id", flat=True
            )
        ]
        return Response(
            {"groupId": int(group_id), "memberUserIds": remaining, "memberCount": len(remaining)},
            status=status.HTTP_200_OK,
        )

    def get(self, request):
        group_id = request.GET.get("group_id")
        _, err = _require_group(request, group_id)
        if err:
            return err
        member_ids = [
            str(uid)
            for uid in MentionGroupMembers.objects.filter(group_id=group_id).values_list(
                "user_id", flat=True
            )
        ]
        return Response(
            {
                "groupId": int(group_id),
                "memberUserIds": member_ids,
                "memberCount": len(member_ids),
            },
            status=status.HTTP_200_OK,
        )


class MentionGroupRolesView(AuthenticatedAPIView):
    """Set or clear a person's role in a group: `{group_id, user_id, role: "owner"|"manager"|null}`.
    Owners and team admins only. Not available while the links switch is off for the team."""

    def post(self, request):
        group, err = _require_group(request, request.data.get("group_id"))
        if err:
            return err
        state = _state_for(request, group)
        if state is None:
            return Response({"error": "Not available."}, status=status.HTTP_404_NOT_FOUND)
        if not access.may_administer(state):
            return _forbidden("Only the group's owners can change roles.", access.ERR_NOT_OWNER)
        user_id = as_uuid(request.data.get("user_id"))
        role = request.data.get("role")
        if user_id is None or role not in (None, *MentionGroupRole.ROLES):
            return Response(
                {"error": "user_id and role ('owner', 'manager' or null) are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            actions.set_member_role(request.user.id, group, user_id, role)
        except actions.GroupActionRefused as refused:
            return Response({"error": refused.message, **refused.extra}, status=refused.status)
        new_state = access.group_state(group, request.user.id)
        access.add_lock_places([group], {group.group_id: new_state}, request.user.id)
        return Response(
            _serialize_group(group, _member_ids(group), new_state),
            status=status.HTTP_200_OK,
        )


def _member_ids(group):
    return [
        str(uid)
        for uid in MentionGroupMembers.objects.filter(group_id=group.group_id).values_list(
            "user_id", flat=True
        )
    ]


class MentionGroupResolveView(AuthenticatedAPIView):
    """Bulk-resolve group ids to their member user_ids. Used by the Flask
    mention pipeline to fan-out a single @group mention into per-user
    Mention rows. Soft-deleted groups resolve to an empty list so the
    fan-out silently skips them; the inline token still renders in the
    body via its persisted props.

    A group resolves to the people who are members of ITS team now, not to
    everyone ever added to it (MIP-1030): the members come back as the
    notification recipients, so one who has left the team, or was added before
    `user_ids` had to be team members, would be told about the team's work.
    `team_id` (optional) narrows the groups to the team the mention was written
    in, so a caller who belongs to two teams cannot pull the other team's roster
    into this one's fan-out."""

    def post(self, request):
        group_ids = request.data.get("group_ids") or []
        if not isinstance(group_ids, list):
            return Response(
                {"error": "group_ids must be a list."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not group_ids:
            return Response({"resolved": {}}, status=status.HTTP_200_OK)

        # Only return memberships for non-deleted groups the CALLER can
        # see. This endpoint takes a list of ids and returns member sets
        # wholesale, so without the team filter it is the fastest way to
        # enumerate several teams' org charts in one request — and the
        # sockets service calls it with the user's own JWT, so scoping
        # here covers that path too.
        # A group id is a number; text, a list or an object names no group.
        keys = [key for key in (as_int(g) for g in group_ids) if key is not None]
        groups = MentionGroupMaster.objects.filter(group_id__in=keys, is_deleted=False).filter(
            team_id__in=TeamMembers.objects.filter(
                attendee=request.user, is_deleted=False
            ).values_list("team_id", flat=True)
        )
        team_id = request.data.get("team_id")
        if team_id not in (None, ""):
            team = as_uuid(team_id)
            groups = groups.filter(team_id=team) if team is not None else groups.none()
        live_groups = set(groups.values_list("group_id", flat=True))
        rows = (
            MentionGroupMembers.objects.filter(group_id__in=live_groups)
            .filter(
                Exists(
                    TeamMembers.objects.filter(
                        team_id=OuterRef("group__team_id"),
                        attendee_id=OuterRef("user_id"),
                        is_deleted=False,
                    )
                )
            )
            .values_list("group_id", "user_id")
        )
        resolved = defaultdict(list)
        for gid, uid in rows:
            resolved[str(gid)].append(str(uid))
        # Ensure every requested id appears in the response (empty list
        # for deleted or unknown ids) so the caller can blindly iterate.
        for gid in group_ids:
            resolved.setdefault(str(gid), [])
        return Response({"resolved": dict(resolved)}, status=status.HTTP_200_OK)
