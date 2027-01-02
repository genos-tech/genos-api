import time
from collections import defaultdict

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Exists, Max, OuterRef, Q
from django.db.models.functions import Lower
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import ExternalGrant, TeamMaster, TeamMembers
from origin.models.project.prj_models import *
from origin.search_engine.acl_dirty import mark_projects_dirty
from origin.serializers.project.prj_serializers import *
from origin.services import huddles, stored_files
from origin.services.archive import archived_project_response
from origin.services.custom_fields import CUSTOM_FIELD_TYPES, validate_field_options
from origin.services.external_grants import external_objects_for_member
from origin.services.first_project import ensure_own_project
from origin.services.hidden_scope import (
    project_code_visibly_taken,
    project_name_taken_for,
    taken_project_codes,
    visible_projects_q,
)
from origin.services.member_removal import count_open_work, withdraw_requests_on_project_exit
from origin.services.member_roles import (
    GUEST,
    OWNER,
    VIEWER,
    can_manage,
    resolve_project_role,
)
from origin.services.project_catalog import (
    CatalogRefused,
    clean_label_color,
    create_label,
    invalidate_label_project_list,
    replace_project_labels,
)
from origin.services.project_code import derive_project_code
from origin.services.project_delete import delete_project
from origin.services.project_list_cache import project_list_key
from origin.services.project_manage import (
    CODE_ATTEMPTS,
    PROJECT_CODE_RE,
    ProjectRefused,
    change_member_role,
    name_too_long,
    new_system_user,
    project_chats,
    remove_member,
    set_project_code,
    set_project_name,
    set_project_working_days,
)
from origin.services.project_status_actions import (
    create_action,
    delete_action,
    list_actions,
    reorder_actions,
    update_action,
)
from origin.services.project_statuses import (
    StatusError,
    create_status,
    delete_status,
    ensure_project_statuses,
    list_statuses,
    reorder_statuses,
    serialize_status,
    update_status,
)
from origin.services.realtime_push import push_membership_removed
from origin.services.request_notices import tell_approved
from origin.services.security_events import record_security_event, user_label
from origin.services.share_roles import view_only_project_response
from origin.services.task_card_post import schedule_list_refresh
from origin.services.workspace_changes import record as record_workspace_change
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.forged_fields import refuse_forged_fields
from origin.views.utils.inbox_approval import (
    JOIN_PROJECT_REQUEST,
    already_answered,
    is_still_open,
    load_request_item,
    locked,
    mark_approved,
    mark_approved_if_open,
    not_found,
    refuse_or_repeat,
)
from origin.views.utils.request_validators import (
    as_int,
    as_uuid,
    body_object,
    is_own_user_id,
    require_fields,
    validate_request_data,
)
from origin.views.utils.roster_fields import shown_location
from origin.views.utils.scope_guards import (
    guest_project_ids,
    is_guest,
    is_project_member,
    is_team_member,
    require_project_member_or_response,
    require_team_member_or_response,
    team_standing,
)
from origin.views.utils.upload_validation import check_image_upload

# What a project create takes from the body, and what the server holds back
# (MIP-1018). The serializer is `fields = "__all__"`, so every column the body
# named used to be written: `is_deleted: true` made a deleted project, and the
# image path, the per-project rules and the template defaults were set around
# the endpoints that validate them. The app sends `team`, `project_name`,
# `owner`, `is_private` and, from the create modal, `project_system_user`.
# `code` is the one optional extra: it is checked like `PUT code` is.
CREATE_PROJECT_FIELDS = ("team", "project_name", "is_private", "is_hidden")
CREATE_PROJECT_SERVER_VALUES = {
    "is_deleted": False,
    "profile_image_file_name": None,
    "profile_image_url": None,
    "default_task_template": None,
    "default_milestone_template": None,
    "task_field_rules": {},
    "board_columns_per_status": False,
    "working_days": list(DEFAULT_WORKING_DAYS),
    "project_system_user": None,
}


class ProjectMasterView(AuthenticatedAPIView):
    def put(self, request):
        """Update editable project fields: `code`, `project_name`,
        `working_days` (owner or editor), and `owner_id`. `code` is open to any caller (display-id prefix);
        `project_name` and `owner_id` are gated to the project owner so
        the existing owner can hand off before leaving. The new owner
        must already be on the project's team and a member of the project."""
        project_id = request.data.get("project_id")
        new_code = request.data.get("code")
        new_name = request.data.get("project_name")
        new_owner_id = request.data.get("owner_id")
        new_private = request.data.get("is_private")
        new_hidden = request.data.get("is_hidden")
        new_working_days = request.data.get("working_days")
        if not project_id:
            return Response(
                {"error": "project_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            project = ProjectMaster.objects.get(project_id=project_id)
        except ProjectMaster.DoesNotExist:
            return Response(
                {"error": "Project not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Gate split three ways. `code` used to be open to ANY
        # authenticated caller — not even project membership was checked
        # — so anyone could rewrite any project's display-id prefix. It
        # joins rename under owner/editor. Transfer stays owner-only.
        actor_role = resolve_project_role(project, request.user.id)
        # A caller outside the project learns nothing about it, not even its name or that it
        # exists (MIP-1699): the response below is the whole project row.
        if actor_role == VIEWER and not is_project_member(project.project_id, request.user.id):
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        managed_edits = (new_code, new_name, new_owner_id, new_working_days)
        if any(value is not None for value in managed_edits) and not can_manage(actor_role):
            return Response(
                {"error": "Only the project owner or an editor can edit the project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if new_owner_id is not None and actor_role != OWNER:
            return Response(
                {"error": "Only the project owner can transfer ownership."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Private and Hidden are the owner's switches (MIP-1699), like archive.
        if (new_private is not None or new_hidden is not None) and actor_role != OWNER:
            return Response(
                {"error": "Only the project owner can change who can see the project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        for value in (new_private, new_hidden):
            if value is not None and not isinstance(value, bool):
                return Response(
                    {"error": "is_private and is_hidden must be true or false."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        # Computed now so a refused request changes nothing; written after the rest is applied.
        privacy_change = None
        if new_private is not None or new_hidden is not None:
            next_private = project.is_private if new_private is None else new_private
            next_hidden = project.is_hidden if new_hidden is None else new_hidden
            if not next_private:
                if new_hidden:
                    return Response(
                        {"error": "Only a private project can be hidden."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                # Making a project public also unhides it.
                next_hidden = False
            if (next_private, next_hidden) != (project.is_private, project.is_hidden):
                privacy_change = (next_private, next_hidden)

        # One transaction: a field refused after another was written takes that write back
        # (MIP-3541). A refusal in here has to be raised, not returned, or the block commits.
        try:
            with transaction.atomic():
                self._apply_update(
                    request,
                    project,
                    code=new_code,
                    name=new_name,
                    working_days=new_working_days,
                    owner_id=new_owner_id,
                    privacy=privacy_change,
                )
        except ProjectRefused as refused:
            return Response({"error": refused.message}, status=refused.status)

        return Response(ProjectMasterSerializer(project).data, status=status.HTTP_200_OK)

    @staticmethod
    def _apply_update(request, project, *, code, name, working_days, owner_id, privacy):
        """Write what `put` has let through. Raises `ProjectRefused`."""
        if code is not None:
            set_project_code(project, code, request.user.id)
        if name is not None:
            set_project_name(project, name, request.user.id)
        if working_days is not None:
            set_project_working_days(project, working_days)

        # Authorization for the owner transfer happened above (owner only).
        # What is left here is validation.
        if owner_id is not None and str(owner_id) != str(project.owner.id):
            is_member = ProjectMembers.objects.filter(
                team=project.team_id,
                project=project.project_id,
                attendee_id=owner_id,
            ).exists()
            if not is_member:
                raise ProjectRefused("The new owner must already be a member of the project.", 400)
            # A guest has a member row and no team row (MIP-4330).
            if project.team_id is not None and not is_team_member(project.team_id, owner_id):
                raise ProjectRefused("The new owner must be on the project's team.", 400)
            previous_owner_id = project.owner_id
            project.owner_id = owner_id
            project.save(update_fields=["owner", "ts_updated_at"])
            record_workspace_change(
                team_id=project.team_id,
                project_id=project.project_id,
                entity_kind="project",
                entity_id=project.project_id,
                action="update",
                fields=["owner"],
            )
            # The owner is on the search ACL of the project's tasks with no member row of their
            # own (MIP-1591): the hand-over changes who that is, and no member row moved.
            mark_projects_dirty([project.project_id])
            record_security_event(
                SecurityAction.OWNER_TRANSFERRED,
                request=request,
                team_id=project.team_id,
                target_type="project",
                target_id=project.project_id,
                target_label=project.project_name,
                metadata={
                    "from_user_id": str(previous_owner_id),
                    "to_user_id": str(project.owner_id),
                    "to_user": user_label(project.owner_id),
                },
            )

        if privacy is not None:
            project.is_private, project.is_hidden = privacy
            project.save(update_fields=["is_private", "is_hidden", "ts_updated_at"])

    def post(self, request):
        # `team` arrives in the request body and was never checked, so a
        # project could be planted in another tenant — where it then
        # shows up in their project list and carries a PM channel.
        if res := require_team_member_or_response(request.user, request.data.get("team")):
            return res
        # The default parsers accept multipart and the serializer writes every
        # model field, so a file here would be stored as the project image
        # without `ProjectProfileImageView`'s checks.
        if request.FILES:
            return Response(
                {"error": "Set the project image with /api/v2/project/profile/image/."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Auto-derive a unique-per-team `code` if the caller didn't
        # supply one. The code is the prefix in human-readable task
        # display IDs (e.g. "GEN-42"). Users can edit it later from
        # project settings.
        # The project's owner is the caller (MIP-1016). `owner` used to be
        # written from the body unchecked, so a team member could create a
        # project owned by anybody, including someone outside the team, who
        # then held it (read its roster, renamed it) while the creator was
        # left a viewer. The app sends the caller's own id, which is still
        # accepted; anybody else's is refused, not silently replaced.
        claimed_owner = request.data.get("owner")
        if claimed_owner is not None and not is_own_user_id(claimed_owner, request.user):
            return Response(
                {"error": "owner must be your own user id."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # The server's columns are not the client's (MIP-1018): the server's own
        # value is accepted and unused, anything else is refused.
        if res := refuse_forged_fields(request.data, CREATE_PROJECT_SERVER_VALUES):
            return res
        data = {key: request.data.get(key) for key in CREATE_PROJECT_FIELDS if key in request.data}
        data["owner"] = request.user.pk
        # The serializer saves a number as its text, so it is handled as text from here.
        if type(data.get("project_name")) in (int, float):
            data["project_name"] = str(data["project_name"])
        if "is_hidden" in data and (
            not isinstance(data["is_hidden"], bool)
            or (data["is_hidden"] and data.get("is_private") is not True)
        ):
            return Response(
                {"error": "Only a private project can be hidden."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if request.data.get("code"):
            code = str(request.data.get("code")).strip().upper()
            if not PROJECT_CODE_RE.match(code):
                return Response(
                    {"error": "Code must be 2-6 uppercase letters/digits, starting with a letter."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            data["code"] = code
        team_id = data.get("team")
        taken = taken_project_codes(team_id)
        if data.get("code") and data["code"] in taken:
            # A code only a hidden project uses is replaced by a free one, never refused (a
            # refusal would confirm that hidden project, MIP-1935); a code a visible project
            # uses stays refused by the serializer below.
            if not project_code_visibly_taken(team_id, data["code"], request.user.id):
                data["code"] = derive_project_code(data["code"], taken)
        if not data.get("code"):
            data["code"] = derive_project_code(data.get("project_name", "") or "", taken)
        # Names are not unique in the database (MIP-1935): only a project the caller can see
        # counts as a duplicate.
        if isinstance(data.get("project_name"), str):
            # The serializer trims it on save, so the check must see the trimmed name.
            data["project_name"] = data["project_name"].strip()
            if too_long := name_too_long(data["project_name"]):
                return Response(
                    {"project_name": [too_long], "hint": too_long},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if isinstance(data.get("project_name"), str) and project_name_taken_for(
            team_id, data["project_name"], request.user.id
        ):
            return Response(
                {
                    "project_name": ["Another project in this team already uses that name."],
                    "hint": "Try with different project_name",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Two creates can read the same free code; the database lets one win and the other takes
        # the next free code (MIP-1957), each try in its own savepoint.
        for attempt in range(CODE_ATTEMPTS):
            serializer = ProjectMasterSerializer(data=data)
            if not serializer.is_valid():
                break
            # The project's own system user is made here, with the project
            # and after the body has validated, so a refused create leaves
            # no stray account and no client can mint one (MIP-1031). The
            # address is the server's too (`<team id>-<name>@genos.tech`); a
            # client-chosen one could reserve anyone's real address.
            try:
                with transaction.atomic():
                    team = serializer.validated_data["team"]
                    system_user = new_system_user(team, serializer.validated_data["project_name"])
                    project = serializer.save(project_system_user=system_user)
                    TeamMembers.objects.get_or_create(team=team, attendee=system_user)
                    record_workspace_change(
                        team_id=project.team_id,
                        project_id=project.project_id,
                        entity_kind="project",
                        entity_id=project.project_id,
                        action="create",
                    )
            except IntegrityError:
                if attempt == CODE_ATTEMPTS - 1:
                    raise
                data["code"] = derive_project_code(data["code"], taken_project_codes(team_id))
                continue
            return Response(serializer.data, status=status.HTTP_201_CREATED)

        error = serializer.errors
        error["hint"] = "Try with different project_name"
        return Response(error, status=status.HTTP_400_BAD_REQUEST)

    def get(self, request):

        data = {
            "team_id": request.GET.get("team_id"),
            "project_id": request.GET.get("project_id"),
        }

        if res := validate_request_data(data):
            return res
        # Returns the project's full member roster, emails included, and
        # was resolved by a sequential integer alone.
        if res := require_project_member_or_response(request.user, data["project_id"]):
            return res

        project_data = ProjectMaster.objects.filter(Q(project_id=data["project_id"])).values()

        if len(project_data) == 1:
            project_data = project_data[0]

            raw_project_members = (
                ProjectMembers.objects.filter(Q(project_id=data["project_id"]))
                .values(
                    "team__team_id",
                    "team__team_name",
                    "attendee__id",
                    "attendee__username",
                    "attendee__email",
                    "attendee__profile_image_file_name",
                    "attendee__is_offline_forced",
                    "attendee__role",
                    "member_role",
                    "attendee__current_location",
                    "attendee__timezone",
                    "attendee__location_shared",
                    "attendee__about_me",
                    "attendee__custom_status",
                    "attendee__ts_created_at",
                    "attendee__is_system_user",
                )
                .order_by("attendee__username", "attendee__id")
            )

            caller_id = request.user.id
            project_members = []
            project_guests = []
            for attendee in raw_project_members:
                # `ProjectMembers` has no `is_deleted` column (removal is a
                # hard delete), but leaving/being removed from the TEAM
                # doesn't cascade into every project's roster the same way —
                # only `LeaveTeamView`'s self-leave path does. Re-check
                # membership here so a stale row from another removal path
                # can't outlive the team relationship it depends on.
                rows = project_members
                if not is_team_member(attendee["team__team_id"], attendee["attendee__id"]):
                    # A guest never has a team row, and is in the project all the same
                    # (MIP-4315): listed beside the roster, which stays the team's people.
                    if attendee["member_role"] != GUEST:
                        continue
                    rows = project_guests
                is_self = str(attendee["attendee__id"]) == str(caller_id)
                location_shared = attendee["attendee__location_shared"]
                rows.append(
                    {
                        "teamId": attendee["team__team_id"],
                        "teamName": attendee["team__team_name"],
                        "userId": attendee["attendee__id"],
                        "userName": attendee["attendee__username"],
                        "userEmail": attendee["attendee__email"],
                        "avatarImgPath": attendee["attendee__profile_image_file_name"],
                        "isOfflineForced": (
                            attendee["attendee__is_offline_forced"]
                            if attendee["attendee__is_offline_forced"]
                            else ""
                        ),
                        "role": (attendee["attendee__role"] if attendee["attendee__role"] else ""),
                        # Permission role. Distinct from "role" above
                        # (job title). The owner's row reads "viewer";
                        # the client overlays "owner" via ownerUserId.
                        "memberRole": attendee["member_role"],
                        # Blanked for a member who turned off location sharing,
                        # except on their own card. See shown_location.
                        "currentLocation": shown_location(
                            attendee["attendee__current_location"], location_shared, is_self
                        ),
                        "timezone": shown_location(
                            attendee["attendee__timezone"], location_shared, is_self
                        ),
                        "aboutMe": attendee["attendee__about_me"] or "",
                        "customStatus": (
                            attendee["attendee__custom_status"]
                            if attendee["attendee__custom_status"]
                            else ""
                        ),
                        "tsLastSeen": "",
                        "tsJoined": attendee["attendee__ts_created_at"],
                    }
                )

            # A guest is from outside the team: their row names them, as the project's chat
            # does, and carries none of the profile a teammate sees.
            for guest in project_guests:
                guest.update(role="", currentLocation="", timezone="", aboutMe="", customStatus="")

            # Labels currently assigned to THIS project. Uncached
            # endpoint (the profile modal refetches on every open), so
            # unlike `ProjectsView` there's nothing to invalidate here.
            project_labels = [
                _label_payload(assignment.label)
                for assignment in ProjectLabelAssignment.objects.filter(
                    project=project_data["project_id"]
                )
                .select_related("label")
                .order_by("label__name")
            ]

            res = {
                "projectId": project_data["project_id"],
                "projectName": project_data["project_name"],
                # The team that owns the project — not necessarily the team
                # the caller is in, now that a project shared with another
                # team opens from that team's own list. The client needs it
                # to keep host-only controls (offering the project onward)
                # off a guest's copy of this modal.
                "teamId": project_data["team_id"],
                "code": project_data.get("code"),
                "ownerUserId": project_data["owner_id"],
                "profileImagePath": project_data["profile_image_file_name"],
                "isPrivate": project_data["is_private"],
                "isHidden": project_data["is_hidden"],
                "archived": project_data["archived_at"] is not None,
                "workingDays": project_data["working_days"],
                "tsCreatedAt": project_data["ts_created_at"],
                "projectMembers": project_members,
                "projectGuestIds": [guest["userId"] for guest in project_guests],
                "projectGuests": project_guests,
                "projectLabels": project_labels,
            }

            return Response(res, status=status.HTTP_200_OK)
        else:
            return Response(
                {"error": "Project not found"},
                status=status.HTTP_400_BAD_REQUEST,
            )

    def delete(self, request):
        request_user_id = request.user.id
        team_id = request.GET.get("team_id")
        project_id = request.GET.get("project_id")

        if not team_id or not project_id:
            return Response(
                {"error": "Both 'team_id' and 'project_id' are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            target_project = ProjectMaster.objects.get(team=team_id, project_id=project_id)
            # Someone outside the project gets the same 404 as a missing
            # one; the owner-only message below would confirm it exists.
            if not is_project_member(target_project.project_id, request_user_id):
                raise ProjectMaster.DoesNotExist
            if target_project.owner and str(request_user_id) == str(target_project.owner.id):
                # An archive is read-only and deleting is a content change: unarchive first
                # (MIP-1693). Members leaving or being removed stay allowed elsewhere.
                if target_project.archived_at is not None:
                    return archived_project_response(target_project.project_id)
                # Why the PM channel is soft-deleted and released first is in the service.
                delete_project(target_project)
                return Response(
                    {"message": f"Project `{project_id}` deleted successfully."},
                    status=status.HTTP_204_NO_CONTENT,
                )
            else:
                return Response(
                    {"message": "Only project owner can delete the project."},
                    status=status.HTTP_200_OK,
                )
        except ProjectMaster.DoesNotExist:
            return Response(
                {"message": "Project not found."},
                status=status.HTTP_404_NOT_FOUND,
            )


class FirstProjectView(AuthenticatedAPIView):
    """`POST /project/first/` `{team_id, name}`: the plain project a new person writes their first
    task in, made now when they have none (MIP-4355, see `services/first_project`).

    200 `{projectId, created}`. The owner is always the caller, `name` is the app's word in the
    person's language. A demo account gets 409: its workspace is not the person's.
    """

    def post(self, request):
        body = body_object(request)
        team_id = body.get("team_id")
        if res := require_team_member_or_response(request.user, team_id):
            return res
        if request.user.is_demo:
            return Response({"reason": "demo"}, status=status.HTTP_409_CONFLICT)
        project, created = ensure_own_project(
            request.user, team_id, body.get("name"), request=request
        )
        return Response({"projectId": project.project_id, "created": created})


class CheckProjectExistsView(AuthenticatedAPIView):
    def get(self, request):
        team_id = request.GET.get("team_id", None)
        project_name = request.GET.get("project_name", None)

        if not project_name or not team_id:
            return Response(
                {"error": "Both team_id and project_name are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # A yes/no on any team's project names is an oracle on another
        # tenant's plans, so only the team's own members may ask.
        if res := require_team_member_or_response(request.user, team_id):
            return res

        # Only a project the caller can see: a hidden one answers false, or this is a yes/no
        # oracle on its name (MIP-1935).
        exists = project_name_taken_for(team_id, project_name.strip(), request.user.id)

        return Response({"project_exists": exists}, status=status.HTTP_200_OK)


def _host_team_names(external_grants: dict) -> dict:
    """team_id -> team name, for the teams owning the shared rows."""
    if not external_grants:
        return {}
    owner_ids = {str(g.owner_team_id) for g in external_grants.values()}
    return {
        str(team_id): name
        for team_id, name in TeamMaster.objects.filter(team_id__in=owner_ids).values_list(
            "team_id", "team_name"
        )
    }


def _external_fields(external_grants: dict, host_names: dict, object_id) -> dict:
    """The three fields that mark a row as somebody else's.

    Absent rather than false on an ordinary row: every list this appears in
    is cached and sent to every member, and a field that is always present
    invites a client to trust `isExternal === false` as "definitely mine"
    on a payload that predates the field.
    """
    grant = external_grants.get(str(object_id))
    if grant is None:
        return {}
    owner_team_id = str(grant.owner_team_id)
    return {
        "isExternal": True,
        "hostTeamId": owner_team_id,
        "hostTeamName": host_names.get(owner_team_id, ""),
    }


class ProjectsView(AuthenticatedAPIView):
    def get(self, request):
        team_id = request.GET.get("team_id")
        # `attendee_id` came from the query string and drove both the
        # `isJoined` annotation and the CACHE KEY, so naming someone else
        # returned their view of the team — and poisoned a shared key
        # with it. Identity comes from the token now; the parameter is
        # still accepted (the client sends it) but only checked.
        attendee_id = str(request.user.id)
        claimed = request.GET.get("attendee_id")
        if claimed and str(claimed) != attendee_id:
            return Response(
                {"error": "Only the data owner can request."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Deliberately NOT narrowed to the caller's own projects: the
        # list is how someone finds a project to ask to join
        # (`ModalJoinProject`), and `isJoined` is the annotation that
        # makes that flow work. Team membership is the right gate — it
        # keeps other tenants out without removing the product
        # behaviour.
        # An outsider gets a NARROWED list rather than a 404. A guest —
        # including a cross-team participant on a shared project, who is
        # one by construction — otherwise has no way to see the project
        # they were admitted to: every other project endpoint keys on
        # project membership, but this one is how the sidebar learns the
        # project exists at all.
        #
        # Narrowed, not gated: the unnarrowed list is deliberately the
        # whole team's projects because it is the "find a project to ask
        # to join" surface (`ModalJoinProject`). That is a members-only
        # affordance — an outsider enumerating the host's projects is the
        # roster-exposure failure in a different costume.
        visible_project_ids = None
        # Membership is decided ONCE, before the cache is read: a removed
        # member must not be handed the list that was cached while they
        # still belonged. The cache sits right below it for the opposite
        # reason: the shared-project lookup further down is only needed to
        # BUILD the list, so a hit skips it (the cached list already holds
        # whatever it found).
        team_is_live, is_member = team_standing(team_id, attendee_id)
        if is_member:
            # A deleted team is not found. Not the plain guard
            # (`require_team_member_or_response`): a guest goes on below.
            if not team_is_live:
                return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
        else:
            visible_project_ids = guest_project_ids(team_id, attendee_id)
            if not visible_project_ids:
                return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        # Archived projects are hidden unless the caller asks for them (MIP-1693). The flag is part of
        # the cache key, so the two answers never share an entry.
        include_archived = request.GET.get("include_archived") in ("1", "true", "True")
        cache_key = project_list_key(team_id, attendee_id, include_archived=include_archived)
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached, status=status.HTTP_200_OK)

        # Projects another team shared with THIS team, that this person was
        # admitted to. They belong in the caller's own list: a shared
        # project is work you do, and requiring people to notice the host
        # company in their team switcher and change teams to reach it meant
        # nobody found it at all. Keyed per-person, so a colleague who was
        # never admitted still sees nothing.
        external_grants = {}
        if is_member:
            external_grants = external_objects_for_member(
                ExternalGrant.ObjectType.PROJECT, team_id, attendee_id
            )

        # Deliberately not scoped by `team`: the row that matters for an
        # external project is the one written against the HOST team, and
        # scoping here would report every shared project as un-joined.
        member_exists_subquery = ProjectMembers.objects.filter(
            project=OuterRef("project_id"), attendee=attendee_id
        )

        owned_or_shared = Q(team=team_id)
        if external_grants:
            owned_or_shared |= Q(project_id__in=list(external_grants.keys()))
        projects = (
            ProjectMaster.objects.filter(owned_or_shared)
            # A hidden project is listed to its members only (MIP-1699).
            .filter(visible_projects_q(attendee_id))
            .annotate(is_joined=Exists(member_exists_subquery))
            .order_by("ts_updated_at")
            .reverse()
        )
        if visible_project_ids is not None:
            projects = projects.filter(project_id__in=visible_project_ids)
        if not include_archived:
            projects = projects.filter(archived_at__isnull=True)
        project_tags = defaultdict(list)
        for project_tag in (
            ProjectTags.objects.filter(team=team_id).order_by("ts_updated_at").reverse()
        ):
            # `project_id` is the column the row already holds; `.project`
            # would load the whole project once per tag row.
            if project_tag.project_id is not None:
                project_tags[project_tag.project_id].append(
                    {
                        "tagName": project_tag.tag_name,
                        "tagColor": project_tag.tag_color,
                        "tagTextColor": project_tag.tag_text_color,
                    }
                )

        # Team-scoped labels applied to each project (the sidebar chips).
        # One grouped query over the join table — `select_related("label")`
        # keeps it off the N+1 path. Same shape as the `project_tags` loop
        # above, but note these are a DIFFERENT axis: `projectTags` are
        # tags for the TASKS inside a project, `projectLabels` tag the
        # project itself.
        project_labels = defaultdict(list)
        for assignment in (
            ProjectLabelAssignment.objects.filter(label__team=team_id)
            .select_related("label")
            .order_by("label__name")
        ):
            project_labels[assignment.project_id].append(_label_payload(assignment.label))

        # The owning team's name, for the "shared by <team>" label. Looked
        # up once here rather than per row, and only when there is
        # something external in the list at all.
        host_names = _host_team_names(external_grants)
        team_projects = [
            {
                "projectId": project.project_id,
                "projectName": str(project.project_name),
                "projectTags": project_tags[project.project_id],
                "projectLabels": project_labels[project.project_id],
                "isPrivate": project.is_private,
                "isHidden": project.is_hidden,
                "workingDays": project.working_days,
                "isJoined": project.is_joined,
                # Archived projects come back only with `include_archived=true` (MIP-1693); the
                # row says so itself (MIP-1853), so the client needs no second request.
                "archived": project.archived_at is not None,
                "archivedAt": project.archived_at.isoformat() if project.archived_at else None,
                # The FK column, not `project_system_user.id`: that loaded
                # the user once per project. Null (a deleted system user)
                # reads as null rather than failing the whole list.
                "systemUserId": project.project_system_user_id,
                # Named so the client can badge the row and, more
                # importantly, address the host team when it loads the
                # project's tasks — those endpoints are still scoped to the
                # team that OWNS the project.
                **_external_fields(external_grants, host_names, project.project_id),
            }
            for project in projects
        ]

        cache.set(cache_key, team_projects, timeout=60)
        return Response(team_projects, status=status.HTTP_200_OK)


def _record_project_member(action, request, project, attendee_id, *, via: str) -> None:
    # Joined or left by hand (MIP-2939): a group link keeps a person who was invited by hand, and
    # never puts back one who left. No-ops while no link holds them.
    from origin.services import group_links

    if action == SecurityAction.MEMBER_ADDED:
        group_links.mark_by_hand("project", project.project_id, attendee_id)
    elif action == SecurityAction.MEMBER_REMOVED:
        group_links.mark_excluded("project", project.project_id, attendee_id)
    record_security_event(
        action,
        request=request,
        team_id=project.team_id,
        target_type="user",
        target_id=attendee_id,
        target_label=user_label(attendee_id),
        metadata={"project_id": project.project_id, "project": project.project_name, "via": via},
    )


class JoinProjectView(AuthenticatedAPIView):
    """Add a member to a project.

    Like `TeamMembersView.post`, this performed NO authorization: any
    authenticated user could add anyone to any project by id, and project
    PKs are sequential integers so they need no guessing. `LeaveProjectView`
    directly below has always self-checked, which made the asymmetry
    plain once someone looked.

    Who may add is deliberately ANY project member, not just owner/editor
    — that is the documented project policy (see
    `tests/test_project_member_roles.py`), and narrowing it here would
    remove a capability every project member has today. The new
    requirements are only that the actor is inside the project, and that
    the person being added is already in the team, so a project cannot be
    used to pull in a total outsider.

    ONE case is exempt from "the actor is inside the project": a team
    member joining a PUBLIC project by themselves. That is what public
    means here — the project is listed to the whole team with a Join
    button (`ModalJoinProject`), and gating it on prior membership made
    the button a guaranteed 404. Private projects keep the request →
    owner-approval flow (`JoinProjectFromInboxView`); a non-team-member
    still gets the same 404 as before, so the relaxation cannot be used
    to discover projects from outside the team.

    Adding a member has a side effect worth remembering: the
    `_sync_pm_channel_member` signal mirrors the row into the project's
    PM channel, so this grants chat access too.
    """

    def post(self, request):
        team_id = request.data.get("team_id")
        project_id = request.data.get("project_id")
        attendee_id = request.data.get("attendee_id")
        if not team_id or not project_id or not attendee_id:
            return Response(
                {"error": "team_id, project_id, and attendee_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The project must really live in the named team; otherwise the
        # team_id below is just a claim the caller made up. A project id is a number and a
        # team id a UUID: anything else names nothing, so it gets the 404 a missing project
        # gets, not a 500 at the lookup.
        project = None
        if as_int(project_id) is not None and as_uuid(team_id) is not None:
            project = ProjectMaster.objects.filter(
                project_id=project_id, team=team_id, is_deleted=False, team__is_deleted=False
            ).first()
        # Self-service join of a public project (see the class docstring).
        # Team membership is required HERE rather than left to the 403
        # below so that an outsider still gets the indistinguishable 404
        # instead of a 403 that confirms the project id is real.
        is_public_self_join = (
            project is not None
            and not project.is_private
            and str(attendee_id) == str(request.user.id)
            and is_team_member(team_id, request.user.id)
        )
        # 404 for "not yours" as well as "not there" — a 403 would
        # confirm the id names a real project (channel_views convention).
        if project is None or not (
            is_public_self_join or is_project_member(project_id, request.user.id)
        ):
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        # Staffing the project is for the team that owns it. Any project
        # MEMBER may add someone (the documented project policy), but a
        # member from outside the team is an external participant, and
        # letting them add host employees to the host's own project would
        # be the grant working in reverse. They have a roster of their own
        # — `add_external_participants`, clamped to the grant's ceiling and
        # limited to their own colleagues.
        if not is_team_member(team_id, request.user.id):
            return Response(
                {"error": "Only members of this team can add project members."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # System users are attached by the project-creation flow and
        # never hold a team membership row of their own at this point.
        # A malformed attendee id names nobody: it gets the answer a stranger gets, not a
        # 500 at the lookup.
        attendee_is_id = as_uuid(attendee_id) is not None
        is_system = (
            attendee_is_id
            and CustomUser.objects.filter(id=attendee_id, is_system_user=True).exists()
        )
        if not is_system and not (attendee_is_id and is_team_member(team_id, attendee_id)):
            return Response(
                {"error": "Only members of this team can be added to the project."},
                status=status.HTTP_403_FORBIDDEN,
            )

        data = {
            "team": team_id,
            "project": project_id,
            "attendee": attendee_id,
        }
        serializer = ProjectMembersSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            if not is_system:
                _record_project_member(
                    SecurityAction.MEMBER_ADDED,
                    request,
                    project,
                    attendee_id,
                    via="self_join" if is_public_self_join else "direct",
                )
            return Response(serializer.data, status=status.HTTP_201_CREATED)

        error = serializer.errors
        error["hint"] = f"Failed to join project: {project_id}"
        return Response(error, status=status.HTTP_400_BAD_REQUEST)


class LeaveProjectView(AuthenticatedAPIView):
    """Hard-delete the requester's project membership.

    Project owners cannot leave (would orphan the project). `ProjectMembers`
    has no soft-delete flag, so removing the row is the canonical exit;
    re-join goes through the existing `JoinProjectView` which simply
    inserts a fresh row.
    """

    def post(self, request):
        team_id = request.data.get("team_id")
        project_id = request.data.get("project_id")
        attendee_id = request.data.get("attendee_id")
        if not team_id or not project_id or not attendee_id:
            return Response(
                {"error": "team_id, project_id, and attendee_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if str(request.user.id) != str(attendee_id):
            return Response(
                {"error": "You can only leave a project on your own behalf."},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            project = ProjectMaster.objects.get(project_id=project_id, team=team_id)
        except ProjectMaster.DoesNotExist:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        if project.owner and str(project.owner.id) == str(attendee_id):
            return Response(
                {"error": "The project owner cannot leave the project."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            # Their pending request closes with the membership, and first: an approval holds its
            # request's lock while it grants, so this waits for one in flight.
            withdraw_requests_on_project_exit(project.team_id, attendee_id, project.project_id)
            deleted, _ = ProjectMembers.objects.filter(
                team=team_id, project=project_id, attendee=attendee_id
            ).delete()
            if deleted == 0:
                transaction.set_rollback(True)
        if deleted == 0:
            # A hidden project reads as a missing one to a non-member (MIP-1947).
            message = (
                "Project not found."
                if project.is_hidden
                else "You are not a member of this project."
            )
            return Response({"error": message}, status=status.HTTP_404_NOT_FOUND)
        # Their open sockets leave the project's rooms now (MIP-2706): a second tab or device
        # kept receiving task events and the project chat until it reconnected.
        push_membership_removed(
            user_id=attendee_id,
            team_id=project.team_id,
            scope="project",
            project_ids=[project.project_id],
            channels=project_chats(project.project_id),
        )
        huddles.after_access_lost([attendee_id])
        _record_project_member(
            SecurityAction.MEMBER_REMOVED, request, project, attendee_id, via="left"
        )
        return Response(
            {"team_id": team_id, "project_id": project_id, "attendee_id": attendee_id},
            status=status.HTTP_200_OK,
        )


class JoinProjectFromInboxView(AuthenticatedAPIView):
    """Approve a join-project request from the inbox.

    The item is the authorization, so it has to be a real request (MIP-940, see
    `inbox_approval`): addressed to the caller, sent by someone else, of the
    join-project type, and still pending. The project comes from the ITEM and
    must be in the item's team, and the caller must be allowed to add people to
    it. Before, a request addressed to yourself added you to any project in
    your own team, or to another team's given its id.
    """

    def post(self, request):
        item, error = load_request_item(request, item_type=JOIN_PROJECT_REQUEST)
        if error is not None:
            return error

        try:
            project_id = int((item.item_optionals or {}).get("project_id"))
        except (TypeError, ValueError, AttributeError):
            return not_found()
        project = ProjectMaster.objects.filter(team_id=item.team_id, project_id=project_id).first()
        if project is None or not can_manage(resolve_project_role(project, request.user.id)):
            return not_found()
        if res := view_only_project_response(project.project_id, request.user.id):
            return res

        attendee_id = str(item.sender_id)
        data = {"team": str(item.team_id), "project": project.project_id, "attendee": attendee_id}
        project_name = project.project_name
        notice_link = {"project_id": project.project_id, "project_name": project_name}
        membership = ProjectMembers.objects.filter(
            team_id=item.team_id, project_id=project.project_id, attendee_id=attendee_id
        )

        # Already in: nothing to add. This is also the repeated click.
        if membership.exists():
            data["projectName"] = project_name
            with transaction.atomic():
                if mark_approved_if_open(item):
                    tell_approved(item, request.user, project_name, notice_link)
                else:
                    data["answeredNow"] = False  # answered before this call
            if "answeredNow" not in data or item.request_status == "approved":
                data["noticeSent"] = True
            return Response(data, status=status.HTTP_201_CREATED)

        if not is_still_open(item):
            return already_answered()
        # The requester may have left the team since they asked.
        if not (is_team_member(item.team_id, attendee_id) or is_guest(item.team_id, attendee_id)):
            return Response(
                {"error": "The requester is no longer in the team."},
                status=status.HTTP_409_CONFLICT,
            )

        with transaction.atomic():
            row = locked(item)
            if not is_still_open(row):
                # Approved by another call since the check above.
                return refuse_or_repeat(
                    row,
                    request.user,
                    {**data, "projectName": project_name},
                    still_granted=membership.exists,
                )
            serializer = ProjectMembersSerializer(data=data)
            if serializer.is_valid():
                serializer.save()
                mark_approved(item)
                tell_approved(item, request.user, project_name, notice_link)
        if not serializer.errors:
            _record_project_member(
                SecurityAction.MEMBER_ADDED,
                request,
                project,
                attendee_id,
                via="join_request",
            )
            res = serializer.data
            res["projectName"] = project_name
            res["noticeSent"] = True
            return Response(res, status=status.HTTP_201_CREATED)

        error = serializer.errors
        error["hint"] = f"Failed to join project: {project.project_id}"
        return Response(error, status=status.HTTP_400_BAD_REQUEST)


class ProjectMembersView(AuthenticatedAPIView):
    """The roster of one project.

    The previous guard could not do its job, three ways over:

        _project_id = ProjectMembers.objects.filter(Q(attendee=user_id)).values("project")
        if len(_project_id) > 0 and _project_id[0]["project"] != project_id:

    it inspected only `[0]` — the caller's FIRST membership row, in
    whatever order the DB returned — so anyone in two or more projects
    passed whenever the ordering was kind; it compared an `int` PK
    against the `str` from the query string, which is unequal for
    essentially every caller; and `len == 0` short-circuited it
    entirely, so a user in NO projects could read any project's roster.
    It also keyed on a client-supplied `user_id` rather than the token.

    Replaced with the membership check it was reaching for.
    """

    def get(self, request):
        project_id = request.GET.get("project_id")

        if not project_id:
            return Response(
                {"error": "project_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if res := require_project_member_or_response(request.user, project_id):
            return res

        # Deleted accounts are soft-deleted and anonymised, not removed, so
        # their ProjectMembers rows survive — filter them out here (the
        # `attendee` FK is nullable, so this also drops any orphaned row).
        attendees = (
            ProjectMembers.objects.filter(project=project_id, attendee__is_deleted=False)
            .select_related("attendee")
            .values("attendee__id", "attendee__username")
        )

        project_members = list(attendees)

        return Response({"project_members": project_members}, status=status.HTTP_200_OK)


def _project_team_id(project_id):
    """The project's own team: tag rows can carry NULL or another team, the change log must not."""
    return (
        ProjectMaster.objects.filter(project_id=project_id)
        .values_list("team_id", flat=True)
        .first()
    )


class ProjectTagsView(AuthenticatedAPIView):
    """Task-tag vocabulary for one project.

    All three write verbs resolved the project from a sequential integer
    with no membership check, so anyone could add, rename or delete tags
    in any project — a small blast radius on its own, but tags drive task
    filtering, so deleting them reshapes somebody else's board.
    """

    def post(self, request):
        body = body_object(request)
        # `project_id` is the first read, and the member check refuses a missing one.
        if res := require_project_member_or_response(request.user, body.get("project_id")):
            return res
        if res := archived_project_response(body.get("project_id"), request.user.id):
            return res
        # The rest were `request.data[...]`: a KeyError (500) when missing.
        if res := require_fields(body, "team_id", "tag_name", "tag_color", "tag_text_color"):
            return res
        # The tag belongs to the project's own team, whatever `team_id` the body names: it
        # would otherwise file the tag, and its change-log row, under another team (MIP-1889).
        project_team_id = (
            ProjectMaster.objects.filter(project_id=body["project_id"])
            .values_list("team_id", flat=True)
            .first()
        )
        with transaction.atomic():
            # The highest id plus one: a count repeats an id once a tag was deleted, and the
            # change log would then show two tags as one entity.
            highest = ProjectTags.objects.filter(project=body["project_id"]).aggregate(
                m=Max("tag_id")
            )["m"]
            data = {
                "team": project_team_id,
                "project": body["project_id"],
                "tag_id": (highest or 0) + 1,
                "tag_name": body["tag_name"],
                "tag_color": body["tag_color"],
                "tag_text_color": body["tag_text_color"],
            }
            serializer = ProjectTagsSerializer(data=data)
            if serializer.is_valid():
                tag = serializer.save()
                # Same transaction as the tag: a failing audit row leaves no tag behind.
                record_workspace_change(
                    team_id=project_team_id,
                    project_id=tag.project_id,
                    entity_kind="tag",
                    entity_id=tag.tag_id,
                    action="create",
                )
                return Response(serializer.data, status=status.HTTP_201_CREATED)

        error = serializer.errors
        return Response(error, status=status.HTTP_400_BAD_REQUEST)

    def get(self, request):
        team_id = request.GET.get("team_id")
        project_id = request.GET.get("project_id")

        if not team_id or not project_id:
            return Response(
                {"error": "team_id and project_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The sibling `post` on this very class already guards this way.
        # The read did not, so any authenticated user could enumerate the
        # tag vocabulary of any project by id — which is a fair sketch of
        # what a team is working on, and a walkable integer id.
        if res := require_project_member_or_response(request.user, project_id):
            return res

        tags = (
            ProjectTags.objects.filter(team=team_id, project=project_id)
            .order_by("ts_updated_at")
            .reverse()
            .values("tag_name", "tag_color", "tag_text_color")
        )

        response_body = []
        for tag in tags:
            response_body.append(
                {
                    "tagName": tag["tag_name"],
                    "tagColor": tag["tag_color"],
                    "tagTextColor": tag["tag_text_color"],
                }
            )

        return Response(response_body, status=status.HTTP_200_OK)

    def put(self, request):
        body = body_object(request)
        project_id = body.get("project_id")
        old_tag_name = body.get("old_tag_name")

        if not project_id or not old_tag_name:
            return Response(
                {"error": "project_id and old_tag_name are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if res := require_project_member_or_response(request.user, project_id):
            return res
        if res := archived_project_response(project_id, request.user.id):
            return res

        tag = ProjectTags.objects.filter(project=project_id, tag_name=old_tag_name).first()

        if not tag:
            return Response(
                {"error": "Tag not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Three non-null text columns: `null` was an IntegrityError (500) at the save.
        for field in ("tag_name", "tag_color", "tag_text_color"):
            if field in body and not isinstance(body[field], str):
                return Response(
                    {"error": f"{field} must be text."}, status=status.HTTP_400_BAD_REQUEST
                )

        before = {f: getattr(tag, f) for f in ("tag_name", "tag_color", "tag_text_color")}
        if "tag_name" in body:
            tag.tag_name = body["tag_name"]
        if "tag_color" in body:
            tag.tag_color = body["tag_color"]
        if "tag_text_color" in body:
            tag.tag_text_color = body["tag_text_color"]
        changed_tag_fields = [f for f in before if getattr(tag, f) != before[f]]
        with transaction.atomic():
            tag.save()
            if changed_tag_fields:
                record_workspace_change(
                    team_id=_project_team_id(tag.project_id),
                    project_id=tag.project_id,
                    entity_kind="tag",
                    entity_id=tag.tag_id,
                    action="update",
                    fields=changed_tag_fields,
                )

        # Also update all tasks that reference this tag by old name
        if "tag_name" in body and body["tag_name"] != old_tag_name:
            from origin.models.task.task_models import TaskMaster

            tasks = TaskMaster.objects.filter(
                project=project_id, tags__contains=[{"tagName": old_tag_name}]
            )
            for task in tasks:
                updated_tags = []
                for t in task.tags:
                    if t.get("tagName") == old_tag_name:
                        updated_tags.append(
                            {
                                "tagName": body["tag_name"],
                                "tagColor": body.get("tag_color", tag.tag_color),
                                "tagTextColor": body.get("tag_text_color", tag.tag_text_color),
                            }
                        )
                    else:
                        updated_tags.append(t)
                task.tags = updated_tags
                # `auto_now` is written only for a field named in update_fields.
                # Without ts_updated_at the delta refresh never sends this row.
                task._quiet_row_change = True
                task.save(update_fields=["tags", "ts_updated_at"])
            schedule_list_refresh(tag.project_id, [task.task_id for task in tasks])
        elif "tag_color" in body or "tag_text_color" in body:
            from origin.models.task.task_models import TaskMaster

            tasks = TaskMaster.objects.filter(
                project=project_id, tags__contains=[{"tagName": tag.tag_name}]
            )
            for task in tasks:
                updated_tags = []
                for t in task.tags:
                    if t.get("tagName") == tag.tag_name:
                        updated_tags.append(
                            {
                                "tagName": tag.tag_name,
                                "tagColor": tag.tag_color,
                                "tagTextColor": tag.tag_text_color,
                            }
                        )
                    else:
                        updated_tags.append(t)
                task.tags = updated_tags
                # `auto_now` is written only for a field named in update_fields.
                # Without ts_updated_at the delta refresh never sends this row.
                task._quiet_row_change = True
                task.save(update_fields=["tags", "ts_updated_at"])
            schedule_list_refresh(tag.project_id, [task.task_id for task in tasks])

        return Response(
            {
                "tagName": tag.tag_name,
                "tagColor": tag.tag_color,
                "tagTextColor": tag.tag_text_color,
            },
            status=status.HTTP_200_OK,
        )

    def delete(self, request):
        project_id = request.data.get("project_id")
        tag_name = request.data.get("tag_name")

        if not project_id or not tag_name:
            return Response(
                {"error": "project_id and tag_name are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if res := require_project_member_or_response(request.user, project_id):
            return res
        if res := archived_project_response(project_id, request.user.id):
            return res

        tag = ProjectTags.objects.filter(project=project_id, tag_name=tag_name).first()

        if not tag:
            return Response(
                {"error": "Tag not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        with transaction.atomic():
            tag.delete()
            record_workspace_change(
                team_id=_project_team_id(tag.project_id),
                project_id=tag.project_id,
                entity_kind="tag",
                entity_id=tag.tag_id,
                action="delete",
            )

        # Remove the tag from all tasks that reference it
        from origin.models.task.task_models import TaskMaster

        tasks = TaskMaster.objects.filter(
            project=project_id, tags__contains=[{"tagName": tag_name}]
        )
        for task in tasks:
            task.tags = [t for t in task.tags if t.get("tagName") != tag_name]
            # See the rename above: ts_updated_at puts the row in the delta.
            task._quiet_row_change = True
            task.save(update_fields=["tags", "ts_updated_at"])
        schedule_list_refresh(tag.project_id, [task.task_id for task in tasks])

        return Response(status=status.HTTP_204_NO_CONTENT)


class ProjectTaskTemplateView(AuthenticatedAPIView):
    """CRUD for project-scoped custom task/milestone body templates.

    Shared project-wide and managed by any project member (same trust
    model as ProjectTags). Unlike tag rename/delete, edit/delete here
    NEVER touch existing tasks: a template's body is copied into the
    task at creation, so no task holds a reference to rewrite.
    """

    @staticmethod
    def _is_member(project_id, user):
        # A project id is a number; anything else is no project of theirs.
        return (
            as_int(project_id) is not None
            and ProjectMembers.objects.filter(project=project_id, attendee=user).exists()
        )

    @staticmethod
    def _find(template_id, project_id):
        """The template, or None. An id that is not a number names no template."""
        key = as_int(template_id)
        if key is None:
            return None
        return ProjectTaskTemplate.objects.filter(id=key, project=project_id).first()

    @staticmethod
    def _name_text(raw):
        """The trimmed name; `""` when there is none; None when it is not text.

        What `(raw or "").strip()` did for every value that did not crash: a missing,
        null, empty or falsy one is no name. A number, a list or an object was an
        AttributeError (500).
        """
        if not raw:
            return ""
        return raw.strip() if isinstance(raw, str) else None

    @staticmethod
    def _serialize(template):
        return {
            "id": template.id,
            "templateName": template.template_name,
            "body": template.body,
            "createdBy": template.created_by_id,
            "tsUpdatedAt": template.ts_updated_at,
        }

    def post(self, request):
        project_id = request.data.get("project_id")
        template_name = self._name_text(request.data.get("template_name"))
        if template_name is None:
            return Response(
                {"error": "template_name must be text."}, status=status.HTTP_400_BAD_REQUEST
            )
        body = request.data.get("body")

        if not project_id or not template_name or body is None:
            return Response(
                {"error": "project_id, template_name and body are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project_id, request.user.id):
            return res

        data = {
            "team": request.data.get("team_id"),
            "project": project_id,
            "template_name": template_name,
            "body": body,
            "created_by": request.user.id,
        }
        serializer = ProjectTaskTemplateSerializer(data=data)
        if serializer.is_valid():
            instance = serializer.save()
            return Response(self._serialize(instance), status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def get(self, request):
        team_id = request.GET.get("team_id")
        project_id = request.GET.get("project_id")

        if not team_id or not project_id:
            return Response(
                {"error": "team_id and project_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )

        templates = (
            ProjectTaskTemplate.objects.filter(team=team_id, project=project_id)
            .order_by("ts_updated_at")
            .reverse()
        )
        return Response(
            [self._serialize(t) for t in templates],
            status=status.HTTP_200_OK,
        )

    def put(self, request):
        template_id = request.data.get("id")
        project_id = request.data.get("project_id")

        if not template_id or not project_id:
            return Response(
                {"error": "id and project_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project_id, request.user.id):
            return res

        template = self._find(template_id, project_id)
        if not template:
            return Response(
                {"error": "Template not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if "template_name" in request.data:
            name = self._name_text(request.data.get("template_name"))
            if name is None:
                return Response(
                    {"error": "template_name must be text."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not name:
                return Response(
                    {"error": "template_name cannot be empty."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            template.template_name = name
        if "body" in request.data:
            template.body = request.data.get("body")

        # Surface a duplicate name as a clean 400 rather than a 500. The
        # unique (project, template_name) constraint is DB-enforced.
        try:
            template.save()
        except IntegrityError:
            return Response(
                {"error": "A template with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Deliberately does NOT touch TaskMaster: a template's body is
        # copied into tasks at creation, so no existing task references
        # this template. (This is the key difference from tag rename,
        # which rewrites every referencing task.)
        return Response(self._serialize(template), status=status.HTTP_200_OK)

    def delete(self, request):
        template_id = request.data.get("id")
        project_id = request.data.get("project_id")

        if not template_id or not project_id:
            return Response(
                {"error": "id and project_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project_id, request.user.id):
            return res

        template = self._find(template_id, project_id)
        if not template:
            return Response(
                {"error": "Template not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        template.delete()
        # Plain row delete — existing tasks created from this template
        # keep their bodies.
        return Response(status=status.HTTP_204_NO_CONTENT)


# The dimensions of the task filter bar, as the frontend's
# `StoredTaskFilters` names them. Used to strip a saved-filter blob down
# to keys we recognize: the client is the source of truth for what a
# label MEANS (it rehydrates against its own predefined lists), but the
# server still refuses to store arbitrary keys, so a future client can't
# quietly park unrelated state in here.
#
# Every key here is OPTIONAL, and this list is the only place a new
# dimension has to be added — a blob is stored as whatever subset of these
# it carries, so an older client's filter (missing a newer dimension) is
# stored and returned unchanged, and the client falls that dimension back
# to "All" when it applies it. The converse is the failure this list
# causes when it falls behind the frontend: a dimension the client sends
# but this tuple omits is silently dropped on write, so the selection
# round-trips as empty with no error anywhere.
#
# `status` is optional for a second, deliberate reason — see the
# ProjectSavedTaskFilter docstring: a filter saved from the sprint board
# omits it because that surface hides the dimension.
SAVED_TASK_FILTER_KEYS = (
    "status",
    # The project's own statuses picked in the status filter, by id (MIP-2495).
    "statusIds",
    "tags",
    "priorities",
    "effortLevels",
    "sprintKeys",
    "milestoneKeys",
    "memberKeys",
)


def _clean_saved_task_filters(raw):
    """Normalize a saved-filter blob to `{known key: list}`.

    Rejects a non-dict outright. Per-key, keeps only lists of
    strings/numbers and drops everything else, mirroring the frontend's
    per-field shape guard in `readStoredFilters` — a half-malformed blob
    contributes the dimensions it does have rather than failing the whole
    save. Returns None when `raw` isn't a dict at all.
    """
    if not isinstance(raw, dict):
        return None
    cleaned = {}
    for key in SAVED_TASK_FILTER_KEYS:
        value = raw.get(key)
        if not isinstance(value, list):
            continue
        if not all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in value):
            continue
        cleaned[key] = value
    return cleaned


class ProjectSavedTaskFilterView(AuthenticatedAPIView):
    """CRUD for project-scoped named task-filter selections.

    Shared project-wide and managed by any project member (same trust
    model as ProjectTags / ProjectTaskTemplate). Nothing here is
    referenced by a task, so edit/delete never touch task data.

    "Save over the existing name" is a PUT, not a POST: the unique
    (project, filter_name) constraint makes a same-name POST a 400, and
    the client resolves a name collision to a PUT instead. Renaming is
    the same PUT with only `filter_name`.
    """

    @staticmethod
    def _is_member(project_id, user):
        # A project id is a number; anything else is no project of theirs.
        return (
            as_int(project_id) is not None
            and ProjectMembers.objects.filter(project=project_id, attendee=user).exists()
        )

    @staticmethod
    def _serialize(row):
        return {
            "id": row.filter_id,
            "filterName": row.filter_name,
            "filters": row.filters or {},
            "createdBy": row.created_by_id,
            "tsUpdatedAt": row.ts_updated_at,
        }

    def post(self, request):
        project_id = request.data.get("project_id")
        filter_name = (request.data.get("filter_name") or "").strip()
        filters = _clean_saved_task_filters(request.data.get("filters"))

        if not project_id or not filter_name or filters is None:
            return Response(
                {"error": "project_id, filter_name and filters are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project_id, request.user.id):
            return res

        data = {
            "team": request.data.get("team_id"),
            "project": project_id,
            "filter_name": filter_name,
            "filters": filters,
            "created_by": request.user.id,
        }
        serializer = ProjectSavedTaskFilterSerializer(data=data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        # The unique (project, filter_name) constraint is DB-enforced;
        # surface a collision as a clean 400 so the client can offer
        # "overwrite?" instead of showing a 500.
        try:
            instance = serializer.save()
        except IntegrityError:
            return Response(
                {"error": "A saved filter with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self._serialize(instance), status=status.HTTP_201_CREATED)

    def get(self, request):
        team_id = request.GET.get("team_id")
        project_id = request.GET.get("project_id")

        if not team_id or not project_id:
            return Response(
                {"error": "team_id and project_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Name order, not recency: this list is a menu the user scans by
        # name, so a stable alphabetical order beats one that reshuffles
        # every time a teammate edits a filter.
        #
        # Ordered on Lower(name) explicitly rather than the bare column.
        # A plain `order_by("filter_name")` defers to the database
        # collation, which put "alpha" before "Mango" on Postgres but
        # would sort ASCII (every capital first) elsewhere — a menu whose
        # order depends on the deployment's locale is a bug waiting for a
        # confused user, so pin the case-insensitive intent here.
        rows = ProjectSavedTaskFilter.objects.filter(team=team_id, project=project_id).order_by(
            Lower("filter_name")
        )
        return Response([self._serialize(r) for r in rows], status=status.HTTP_200_OK)

    def put(self, request):
        filter_id = request.data.get("id")
        project_id = request.data.get("project_id")

        if not filter_id or not project_id:
            return Response(
                {"error": "id and project_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project_id, request.user.id):
            return res

        row = ProjectSavedTaskFilter.objects.filter(filter_id=filter_id, project=project_id).first()
        if not row:
            return Response(
                {"error": "Saved filter not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Both fields are independently optional: a rename sends only
        # `filter_name`, an overwrite-in-place sends only `filters`.
        if "filter_name" in request.data:
            name = (request.data.get("filter_name") or "").strip()
            if not name:
                return Response(
                    {"error": "filter_name cannot be empty."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            row.filter_name = name
        if "filters" in request.data:
            filters = _clean_saved_task_filters(request.data.get("filters"))
            if filters is None:
                return Response(
                    {"error": "filters must be an object."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            row.filters = filters

        try:
            row.save()
        except IntegrityError:
            return Response(
                {"error": "A saved filter with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(self._serialize(row), status=status.HTTP_200_OK)

    def delete(self, request):
        filter_id = request.data.get("id")
        project_id = request.data.get("project_id")

        if not filter_id or not project_id:
            return Response(
                {"error": "id and project_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project_id, request.user.id):
            return res

        row = ProjectSavedTaskFilter.objects.filter(filter_id=filter_id, project=project_id).first()
        if not row:
            return Response(
                {"error": "Saved filter not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        row.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ProjectTemplateDefaultsView(AuthenticatedAPIView):
    """Per-project default body template, one for tasks (and subtasks) and
    one for milestones. The value is a create-form picker string (a
    built-in id or a custom "custom:{id}") — see ProjectMaster. Any
    project member may read or set them, mirroring the template CRUD.
    """

    @staticmethod
    def _is_member(project_id, user):
        # A project id is a number; anything else is no project of theirs.
        return (
            as_int(project_id) is not None
            and ProjectMembers.objects.filter(project=project_id, attendee=user).exists()
        )

    @staticmethod
    def _payload(project):
        return {
            "task": project.default_task_template,
            "milestone": project.default_milestone_template,
        }

    def get(self, request):
        project_id = request.GET.get("project_id")
        if not project_id:
            return Response(
                {"error": "project_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        project = ProjectMaster.objects.filter(project_id=project_id).first()
        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._payload(project), status=status.HTTP_200_OK)

    def put(self, request):
        project_id = request.data.get("project_id")
        kind = request.data.get("kind")
        # `value` may be omitted / null to CLEAR a default (fall back to
        # the built-in). An empty string is normalized to None.
        value = request.data.get("value") or None

        if not project_id or kind not in ("task", "milestone"):
            return Response(
                {"error": "project_id and kind ('task'|'milestone') are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project_id, request.user.id):
            return res
        project = ProjectMaster.objects.filter(project_id=project_id).first()
        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        field = "default_task_template" if kind == "task" else "default_milestone_template"
        setattr(project, field, value)
        project.save(update_fields=[field, "ts_updated_at"])
        return Response(self._payload(project), status=status.HTTP_200_OK)


class ProjectTaskFieldRulesView(AuthenticatedAPIView):
    """Required/default rules for the metadata fields of tasks and
    milestones created under a project (ProjectMaster.task_field_rules).
    GET is member-gated — every member's create form needs the rules
    (and ownerUserId, so the client can gate the customize UI without a
    second fetch). PUT is gated on `can_manage(resolve_project_role(...))`:
    the project's OWNER or an EDITOR may configure the rules (not only the
    owner: `ownerUserId` is the client's hint for the menu, the gate is the
    role). It shape-validates the whole blob, which it replaces atomically
    (an empty dict clears all rules). Enforcement is by the app's forms:
    this endpoint and the task/milestone creation endpoints never consult
    the rules. The agent and MCP tools hold their callers to them while the
    flag `AGENT_PARITY_FOLLOWUPS` is on (`agent/tools/project_field_rules.py`).
    """

    ALLOWED_PRIORITY = {"Minimal", "Low", "Normal", "High", "Critical"}
    ALLOWED_EFFORT = {"Minimal", "Low", "Moderate", "High", "Extensive"}
    # NOTE: no "sprint" (dropped from the feature), no "status" (always
    # auto-set to "Open" at creation — never customizable), and no
    # "project" (always required, never stored).
    ALLOWED_FIELDS = {
        "dueDate",
        "effortLevel",
        "priority",
        "tags",
        "reporter",
        "assignee",
    }

    @staticmethod
    def _is_member(project_id, user):
        # A project id is a number; anything else is no project of theirs.
        return (
            as_int(project_id) is not None
            and ProjectMembers.objects.filter(project=project_id, attendee=user).exists()
        )

    @staticmethod
    def _payload(project, user_id):
        return {
            "rules": project.task_field_rules or {},
            "ownerUserId": str(project.owner.id) if project.owner else None,
            # The caller's own right to PUT (owner or editor), so the client shows the
            # customize menu to exactly the people the API accepts (MIP-2336).
            "canManage": can_manage(resolve_project_role(project, user_id)),
        }

    @classmethod
    def _validate_default(cls, field, cfg):
        """Per-field default-value checks. Returns an error string or None."""
        if field == "dueDate":
            offset = cfg.get("defaultOffsetDays")
            # bool is an int subclass — reject it explicitly.
            if offset is not None and (
                isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 3650
            ):
                return "'defaultOffsetDays' must be null or an integer between 0 and 3650."
            return None
        if field == "tags":
            names = cfg.get("defaultTagNames")
            if names is None:
                return None
            if not isinstance(names, list) or any(not isinstance(n, str) or not n for n in names):
                return "'defaultTagNames' must be a list of non-empty strings."
            return None
        default = cfg.get("default")
        if default is None:
            return None
        if field in ("effortLevel", "priority"):
            allowed = {
                "effortLevel": cls.ALLOWED_EFFORT,
                "priority": cls.ALLOWED_PRIORITY,
            }[field]
            if default not in allowed:
                return f"'{default}' is not a valid default for '{field}'."
            return None
        # assignee / reporter: "creator" or a user id. Ids are validated
        # shape-only — the client drops ids that left the team live.
        if not isinstance(default, str) or not default:
            return f"'default' for '{field}' must be null, 'creator', or a user id."
        return None

    @classmethod
    def _validate(cls, rules):
        """Whitelist-validate the whole blob. Returns an error string or None."""
        if not isinstance(rules, dict):
            return "rules must be an object."
        for field, cfg in rules.items():
            if field not in cls.ALLOWED_FIELDS:
                return f"Unknown field '{field}'."
            if not isinstance(cfg, dict):
                return f"Config for '{field}' must be an object."
            allowed_cfg = {"required"}
            if field == "dueDate":
                allowed_cfg |= {"defaultOffsetDays"}
            elif field == "tags":
                allowed_cfg |= {"defaultTagNames"}
            else:
                allowed_cfg |= {"default"}
            for key in cfg:
                if key not in allowed_cfg:
                    return f"Unknown key '{key}' for '{field}'."
            if "required" in cfg and not isinstance(cfg["required"], bool):
                return f"'required' for '{field}' must be a boolean."
            if err := cls._validate_default(field, cfg):
                return err
        return None

    def get(self, request):
        project_id = request.GET.get("project_id")
        if not project_id:
            return Response(
                {"error": "project_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        project = ProjectMaster.objects.filter(project_id=project_id).first()
        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._payload(project, request.user.id), status=status.HTTP_200_OK)

    def put(self, request):
        project_id = request.data.get("project_id")
        rules = request.data.get("rules")
        if not project_id or rules is None:
            return Response(
                {"error": "project_id and rules are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        project = ProjectMaster.objects.filter(project_id=project_id).first()
        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_manage(resolve_project_role(project, request.user.id)):
            return Response(
                {"error": "Only the project owner or an editor can configure task field rules."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project.project_id, request.user.id):
            return res
        if err := self._validate(rules):
            return Response({"error": err}, status=status.HTTP_400_BAD_REQUEST)
        project.task_field_rules = rules
        project.save(update_fields=["task_field_rules", "ts_updated_at"])
        return Response(self._payload(project, request.user.id), status=status.HTTP_200_OK)


class ProjectCustomFieldsView(AuthenticatedAPIView):
    """CRUD for per-project custom task fields (ProjectCustomField).

    GET is member-gated — every member's task preview / table renders
    the fields (the response also carries `canManage` so the client can
    gate the manage UI without a second fetch). Mutations are gated on
    `can_manage(resolve_project_role(...))` — owner or editor — matching
    ProjectTaskFieldRulesView's PUT.

    Field VALUES live on `TaskMaster.custom_field_values`; nothing here
    ever touches task rows. Deleting a field (or removing an option)
    deliberately leaves orphaned entries in task JSON — readers resolve
    against the live defs and drop unknowns. That no-cascade rule is the
    same one ProjectTaskTemplateView pins with tests, and the reason
    values reference option IDS instead of labels (see ProjectLabel's
    docstring for the denormalization lesson).
    """

    @staticmethod
    def _is_member(project_id, user):
        # A project id is a number; anything else is no project of theirs.
        return (
            as_int(project_id) is not None
            and ProjectMembers.objects.filter(project=project_id, attendee=user).exists()
        )

    @staticmethod
    def _serialize(field):
        return {
            "fieldId": field.field_id,
            "fieldName": field.field_name,
            "fieldType": field.field_type,
            "options": field.options or [],
            "sortOrder": field.sort_order,
        }

    @classmethod
    def _field_list_payload(cls, project, user_id):
        fields = ProjectCustomField.objects.filter(project=project).order_by(
            "sort_order", "field_id"
        )
        return {
            "fields": [cls._serialize(f) for f in fields],
            "canManage": can_manage(resolve_project_role(project, user_id)),
        }

    def _load_project_for_mutation(self, request):
        """Shared mutation preamble: resolve the project and enforce the
        manage gate. Returns (project, None) or (None, error_response)."""
        project_id = request.data.get("project_id")
        if not project_id:
            return None, Response(
                {"error": "project_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        project = ProjectMaster.objects.filter(project_id=project_id).first()
        if not project:
            return None, Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_manage(resolve_project_role(project, request.user.id)):
            return None, Response(
                {"error": "Only the project owner or an editor can manage custom fields."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project.project_id, request.user.id):
            return None, res
        return project, None

    def get(self, request):
        project_id = request.GET.get("project_id")
        if not project_id:
            return Response(
                {"error": "project_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not self._is_member(project_id, request.user):
            return Response(
                {"error": "Not a member of this project."},
                status=status.HTTP_403_FORBIDDEN,
            )
        project = ProjectMaster.objects.filter(project_id=project_id).first()
        if not project:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(
            self._field_list_payload(project, request.user.id), status=status.HTTP_200_OK
        )

    def post(self, request):
        project, err = self._load_project_for_mutation(request)
        if err:
            return err

        field_name = (request.data.get("field_name") or "").strip()
        field_type = request.data.get("field_type")
        options = request.data.get("options") or []

        if not field_name:
            return Response(
                {"error": "field_name is required."}, status=status.HTTP_400_BAD_REQUEST
            )
        if len(field_name) > 40:
            return Response(
                {"error": "field_name cannot exceed 40 characters."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if field_type not in CUSTOM_FIELD_TYPES:
            return Response(
                {"error": f"field_type must be one of {sorted(CUSTOM_FIELD_TYPES)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if field_type != "tag" and options:
            return Response(
                {"error": "Only tag fields carry options."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if err_msg := validate_field_options(options):
            return Response({"error": err_msg}, status=status.HTTP_400_BAD_REQUEST)

        next_order = ProjectCustomField.objects.filter(
            project=project
        ).count()  # append at the end; reorder normalizes indices anyway
        try:
            # Savepoint so a duplicate-name IntegrityError doesn't
            # poison an enclosing transaction (TestCase wraps each test
            # in one; the same applies to any future atomic caller).
            with transaction.atomic():
                field = ProjectCustomField.objects.create(
                    team=project.team,
                    project=project,
                    field_name=field_name,
                    field_type=field_type,
                    options=options,
                    sort_order=next_order,
                    created_by=request.user,
                )
        except IntegrityError:
            return Response(
                {"error": "A field with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self._serialize(field), status=status.HTTP_201_CREATED)

    def put(self, request):
        project, err = self._load_project_for_mutation(request)
        if err:
            return err

        # Bulk reorder: `{"project_id": ..., "order": [field_id, ...]}`.
        # Ids missing from the list keep their relative order after the
        # listed ones; unknown ids are ignored.
        if "order" in request.data:
            order = request.data.get("order")
            if not isinstance(order, list) or not all(
                isinstance(i, int) and not isinstance(i, bool) for i in order
            ):
                return Response(
                    {"error": "'order' must be a list of field ids."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            fields = list(
                ProjectCustomField.objects.filter(project=project).order_by(
                    "sort_order", "field_id"
                )
            )
            rank = {fid: idx for idx, fid in enumerate(order)}
            fields.sort(key=lambda f: (rank.get(f.field_id, len(order)), f.sort_order, f.field_id))
            for idx, f in enumerate(fields):
                if f.sort_order != idx:
                    f.sort_order = idx
                    f.save(update_fields=["sort_order", "ts_updated_at"])
            return Response(
                self._field_list_payload(project, request.user.id), status=status.HTTP_200_OK
            )

        field_id = request.data.get("field_id")
        if not field_id:
            return Response({"error": "field_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        field = ProjectCustomField.objects.filter(field_id=field_id, project=project).first()
        if not field:
            return Response({"error": "Field not found."}, status=status.HTTP_404_NOT_FOUND)

        if "field_type" in request.data and request.data.get("field_type") != field.field_type:
            # Type changes would silently re-interpret every stored
            # value (a text value read as an option-id list, …). Create
            # a new field instead.
            return Response(
                {"error": "field_type cannot be changed after creation."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if "field_name" in request.data:
            name = (request.data.get("field_name") or "").strip()
            if not name:
                return Response(
                    {"error": "field_name cannot be empty."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if len(name) > 40:
                return Response(
                    {"error": "field_name cannot exceed 40 characters."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            field.field_name = name
        if "options" in request.data:
            if field.field_type != "tag":
                return Response(
                    {"error": "Only tag fields carry options."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            options = request.data.get("options") or []
            if err_msg := validate_field_options(options):
                return Response({"error": err_msg}, status=status.HTTP_400_BAD_REQUEST)
            # Removed options leave orphaned ids in task JSON by design
            # (readers drop them); renames/recolors need no task writes
            # at all because values reference ids.
            field.options = options

        try:
            with transaction.atomic():
                field.save()
        except IntegrityError:
            return Response(
                {"error": "A field with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self._serialize(field), status=status.HTTP_200_OK)

    def delete(self, request):
        project, err = self._load_project_for_mutation(request)
        if err:
            return err
        field_id = request.data.get("field_id")
        if not field_id:
            return Response({"error": "field_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        field = ProjectCustomField.objects.filter(field_id=field_id, project=project).first()
        if not field:
            return Response({"error": "Field not found."}, status=status.HTTP_404_NOT_FOUND)
        field.delete()
        # Task rows keep their (now orphaned) values — see the class
        # docstring. No task-table walk, ever.
        return Response(status=status.HTTP_204_NO_CONTENT)


class _ProjectStatusBase(AuthenticatedAPIView):
    """Shared gates of the project status endpoints (MIP-2492): any member reads; the owner or
    an editor changes; a project the caller is not on answers as a missing one."""

    def _project(self, request, project_id, *, write: bool):
        """`(project, None)` or `(None, response)`."""
        if not is_project_member(project_id, request.user.id, live_only=True):
            return None, Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        project = ProjectMaster.objects.get(project_id=project_id)
        if write:
            if not can_manage(resolve_project_role(project, request.user.id)):
                return None, Response(
                    {"error": "Only the project owner or an editor can manage statuses."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if res := archived_project_response(project.project_id):
                return None, res
        return project, None

    def _list(self, request, project, *, code=status.HTTP_200_OK):
        return Response(
            {
                "statuses": [serialize_status(r) for r in list_statuses(project)],
                "canManage": can_manage(resolve_project_role(project, request.user.id)),
                # The board's "one column per status" option (MIP-2495).
                "boardColumnsPerStatus": project.board_columns_per_status,
            },
            status=code,
        )

    @staticmethod
    def _refusal(exc: StatusError):
        return Response({"error": exc.message, "code": exc.code, **exc.extra}, status=exc.status)


class ProjectStatusListView(_ProjectStatusBase):
    """`projects/<id>/statuses/`: list, add one, reorder, and (PATCH) the board option.

    Reading writes nothing (MIP-2493): a project nobody set up lists no statuses, so opening a
    task never changes how its project looks. Adding or reordering writes the built-in rows
    first; the app's "set up" is a reorder with an empty `order`."""

    def get(self, request, project_id: int):
        project, err = self._project(request, project_id, write=False)
        if err:
            return err
        return self._list(request, project)

    def post(self, request, project_id: int):
        project, err = self._project(request, project_id, write=True)
        if err:
            return err
        try:
            row = create_status(
                project,
                name=request.data.get("name"),
                category=request.data.get("category"),
                color=request.data.get("color"),
                is_default=request.data.get("is_default", False),
                actor=request.user,
            )
        except StatusError as exc:
            return self._refusal(exc)
        return Response(serialize_status(row), status=status.HTTP_201_CREATED)

    def put(self, request, project_id: int):
        project, err = self._project(request, project_id, write=True)
        if err:
            return err
        try:
            ensure_project_statuses(project)
            reorder_statuses(project, request.data.get("order"))
        except StatusError as exc:
            return self._refusal(exc)
        return self._list(request, project)

    def patch(self, request, project_id: int):
        """`board_columns_per_status`: one board column per status (MIP-2495). The columns are
        the project's statuses, so turning it on writes the built-in rows first."""
        project, err = self._project(request, project_id, write=True)
        if err:
            return err
        wanted = request.data.get("board_columns_per_status")
        if not isinstance(wanted, bool):
            return Response(
                {"error": "board_columns_per_status must be true or false.", "code": "bad_value"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if wanted:
            ensure_project_statuses(project)
        if project.board_columns_per_status != wanted:
            project.board_columns_per_status = wanted
            project.save(update_fields=["board_columns_per_status", "ts_updated_at"])
        return self._list(request, project)


class ProjectStatusDetailView(_ProjectStatusBase):
    """`projects/<id>/statuses/<status_id>/`: rename, recolour, set the default, turn off or on
    (`archived`), delete. Each answers with the whole list, as one change can move the default
    off another row."""

    def patch(self, request, project_id: int, status_id: int):
        project, err = self._project(request, project_id, write=True)
        if err:
            return err
        allowed = ("name", "color", "is_default", "archived", "category")
        changes = {key: request.data.get(key) for key in allowed if key in request.data}
        try:
            update_status(project, status_id, changes)
        except StatusError as exc:
            return self._refusal(exc)
        return self._list(request, project)

    def delete(self, request, project_id: int, status_id: int):
        project, err = self._project(request, project_id, write=True)
        if err:
            return err
        replacement = request.data.get("replacement_status_id") or request.GET.get(
            "replacement_status_id"
        )
        try:
            delete_status(project, status_id, replacement_id=replacement)
        except StatusError as exc:
            return self._refusal(exc)
        return self._list(request, project)


class _ProjectStatusActionBase(_ProjectStatusBase):
    """The quick status buttons of a project (MIP-2603), behind the status endpoints' gates."""

    def _actions(self, request, project, *, code=status.HTTP_200_OK):
        return Response(
            {
                "actions": list_actions(project),
                "canManage": can_manage(resolve_project_role(project, request.user.id)),
                # Whether the buttons are offered at all: not in an archived project, nor to
                # someone it is shared with as View only.
                "canAct": archived_project_response(project.project_id) is None,
            },
            status=code,
        )


class ProjectStatusActionListView(_ProjectStatusActionBase):
    """`projects/<id>/status-actions/`: list, add one, reorder. Reading writes nothing."""

    def get(self, request, project_id: int):
        project, err = self._project(request, project_id, write=False)
        if err:
            return err
        return self._actions(request, project)

    def post(self, request, project_id: int):
        project, err = self._project(request, project_id, write=True)
        if err:
            return err
        try:
            create_action(
                project,
                before_id=request.data.get("before_status_id"),
                after_id=request.data.get("after_status_id"),
                title=request.data.get("title"),
                enabled=request.data.get("enabled", True),
            )
        except StatusError as exc:
            return self._refusal(exc)
        return self._actions(request, project, code=status.HTTP_201_CREATED)

    def put(self, request, project_id: int):
        project, err = self._project(request, project_id, write=True)
        if err:
            return err
        try:
            reorder_actions(project, request.data.get("order"))
        except StatusError as exc:
            return self._refusal(exc)
        return self._actions(request, project)


class ProjectStatusActionDetailView(_ProjectStatusActionBase):
    """`projects/<id>/status-actions/<action_id>/`: change or delete one. Each answers with the
    whole list."""

    def patch(self, request, project_id: int, action_id: int):
        project, err = self._project(request, project_id, write=True)
        if err:
            return err
        allowed = ("before_status_id", "after_status_id", "title", "enabled")
        changes = {key: request.data.get(key) for key in allowed if key in request.data}
        try:
            update_action(project, action_id, changes)
        except StatusError as exc:
            return self._refusal(exc)
        return self._actions(request, project)

    def delete(self, request, project_id: int, action_id: int):
        project, err = self._project(request, project_id, write=True)
        if err:
            return err
        try:
            delete_action(project, action_id)
        except StatusError as exc:
            return self._refusal(exc)
        return self._actions(request, project)


class ProjectProfileImageView(AuthenticatedAPIView):
    parser_classes = [MultiPartParser]

    def put(self, request):
        project_id = request.POST.get("project_id")
        profile_image = request.FILES.get("profile_image")

        data = {
            "project_id": project_id,
            "profile_image": profile_image,
        }

        if res := validate_request_data(data):
            return res

        # Tier size limit, then a raster sniff; stored under a generated
        # name. See `upload_validation`.
        upload, res = check_image_upload(request.user, profile_image)
        if res:
            return res

        try:
            project_data = ProjectMaster.objects.get(project_id=project_id)
        except (ProjectMaster.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        # This endpoint had NO authorization check at all — any
        # authenticated user could replace any project's avatar. The FE
        # never surfaced that, so the hole was invisible. Same class as
        # the team-image hole closed in the Team PR.
        if not can_manage(resolve_project_role(project_data, request.user.id)):
            return Response(
                {"error": "Only the project owner or an editor can change the project image."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := archived_project_response(project_data.project_id, request.user.id):
            return res

        previous = project_data.profile_image_url.name if project_data.profile_image_url else ""

        # Only update the FileField
        new_profile_image_data = {
            "profile_image_url": upload.file,
        }

        serializer = ProjectMasterSerializer(
            project_data, data=new_profile_image_data, partial=True
        )
        if serializer.is_valid():
            saved_user = serializer.save(profile_image_size_bytes=upload.size_bytes)

            # At this point, Django has stored the file, possibly renamed
            # Now get the actual stored filename
            stored_file_name = saved_user.profile_image_url.name.split("/")[-1]
            # Append `?v=<ms-timestamp>` so the served URL is unique per
            # upload — mirrors UserProfileImageView. The generated filename
            # already changes per upload; the suffix predates it, from when
            # the FE's fixed `profile.jpg` name could reuse one path on an
            # overwriting storage and the browser would serve the stale
            # cached avatar. The query string is ignored by media
            # path-matching, and the
            # `profile_image_url` FileField keeps the clean path. The
            # `_ensure_pm_channel_for_project` signal then carries this
            # busted string onto the PM `Channel.profile_image_url`.
            cache_buster = int(time.time() * 1000)
            saved_user.profile_image_file_name = (
                f"project_profiles/{project_id}/{stored_file_name}?v={cache_buster}"
            )
            saved_user.save(update_fields=["profile_image_file_name"])
            stored_files.remove_replaced(previous)

            return Response(ProjectMasterSerializer(saved_user).data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


def _label_payload(label):
    """Serialize one `ProjectLabel` into the frontend's camelCase shape.

    `labelId` is the contract: assignment and every mutation address a
    label by id, never by name. `ProjectTagsView` keys on `tag_name`,
    which is why a rename there has to rewrite every referencing task.
    """
    return {
        "labelId": label.label_id,
        "name": label.name,
        "color": label.color,
        "textColor": label.text_color,
    }


def _require_project_manager(request, project_id):
    """Resolve a project and assert the caller may manage it.

    Returns `(project, None)` on success or `(None, Response)` to return
    verbatim. The catalog is TEAM-shared and any project owner may edit
    it, so the gate is "you own the project you're acting from" — the UI
    only ever exposes these actions inside ModalProjectProfile, which
    always has a project in hand. Mirrors the 403 in
    `ProjectMasterView.put`: the UI hides the controls, and the server
    re-checks so a hand-crafted request can't bypass them.
    """
    if not project_id:
        return None, Response(
            {"error": "project_id is required."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        project = ProjectMaster.objects.get(project_id=project_id)
    except (ProjectMaster.DoesNotExist, ValueError, TypeError):
        return None, Response(
            {"error": "Project not found."},
            status=status.HTTP_404_NOT_FOUND,
        )
    if not can_manage(resolve_project_role(project, request.user.id)):
        return None, Response(
            {"error": "Only the project owner or an editor can manage project labels."},
            status=status.HTTP_403_FORBIDDEN,
        )
    if res := view_only_project_response(project.project_id, request.user.id):
        return None, res
    return project, None


# The invalidation lives with the other label operations; kept under its old name here.
_invalidate_label_project_list = invalidate_label_project_list


class ProjectLabelsView(AuthenticatedAPIView):
    """Team-scoped catalog of labels used to organize PROJECTS.

    GET is open to any member OF THAT TEAM (the chips render for
    everyone); every mutation is owner-gated via `_require_project_owner`.
    The docstring used to say "any authenticated team member" and the
    handler enforced only the first half of that.

    Note this is a different axis from `ProjectTagsView` — that one
    manages tags applied to TASKS within a single project. See the
    `ProjectLabel` model docstring.
    """

    def get(self, request):
        team_id = request.GET.get("team_id")
        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if res := require_team_member_or_response(request.user, team_id):
            return res

        labels = ProjectLabel.objects.filter(team=team_id).order_by("name")
        # Assigned-project counts so the manage UI can warn about the
        # blast radius before a delete ("used by 4 projects"). One
        # grouped query — not a per-label count().
        counts = defaultdict(int)
        for label_id in ProjectLabelAssignment.objects.filter(label__team=team_id).values_list(
            "label_id", flat=True
        ):
            counts[label_id] += 1

        return Response(
            [{**_label_payload(label), "projectCount": counts[label.label_id]} for label in labels],
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        """Create a catalog label. Owner-gated via the acting project."""
        project, err = _require_project_manager(request, request.data.get("project_id"))
        if err:
            return err

        try:
            label = create_label(
                team_id=project.team_id,
                user=request.user,
                raw_name=request.data.get("name"),
                color=request.data.get("color"),
                text_color=request.data.get("text_color"),
            )
        except CatalogRefused as refused:
            return Response({"error": refused.message}, status=refused.status)
        return Response(
            {**_label_payload(label), "projectCount": 0},
            status=status.HTTP_201_CREATED,
        )

    def put(self, request):
        """Rename / recolor a catalog label.

        Applies team-wide: every project carrying this label re-renders
        with the new value. That's the point of the normalized model —
        no per-referrer rewrite like `ProjectTagsView.put` needs.
        """
        project, err = _require_project_manager(request, request.data.get("project_id"))
        if err:
            return err

        label_id = request.data.get("label_id")
        try:
            label = ProjectLabel.objects.get(label_id=label_id, team=project.team_id)
        except (ProjectLabel.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Label not found."}, status=status.HTTP_404_NOT_FOUND)

        update_fields = []
        if "name" in request.data:
            name = (request.data.get("name") or "").strip()
            if not name:
                return Response(
                    {"error": "name cannot be empty."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if len(name) > 30:
                return Response(
                    {"error": "name must be 30 characters or fewer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            collision = (
                ProjectLabel.objects.filter(team=project.team_id, name__iexact=name)
                .exclude(label_id=label.label_id)
                .exists()
            )
            if collision:
                return Response(
                    {"error": "A label with that name already exists in this team."},
                    status=status.HTTP_409_CONFLICT,
                )
            label.name = name
            update_fields.append("name")
        # Checked before anything is applied, so a bad colour changes nothing, not even the name.
        try:
            if "color" in request.data:
                label.color = (
                    clean_label_color(request.data.get("color"), field="color", current=label.color)
                    or label.color
                )
                update_fields.append("color")
            if "text_color" in request.data:
                label.text_color = (
                    clean_label_color(
                        request.data.get("text_color"),
                        field="text_color",
                        current=label.text_color,
                    )
                    or label.text_color
                )
                update_fields.append("text_color")
        except CatalogRefused as refused:
            return Response({"error": refused.message}, status=refused.status)

        if update_fields:
            update_fields.append("ts_updated_at")
            with transaction.atomic():
                label.save(update_fields=update_fields)
                record_workspace_change(
                    team_id=project.team_id,
                    entity_kind="label",
                    entity_id=label.label_id,
                    action="update",
                    fields=[f for f in update_fields if f != "ts_updated_at"],
                )
            _invalidate_label_project_list(project.team_id)

        return Response(_label_payload(label), status=status.HTTP_200_OK)

    def delete(self, request):
        """Remove a label from the catalog.

        Assignments cascade away, so every project simply stops showing
        the chip. Nothing else is rewritten — projects reference the
        label by FK, so there is no denormalized copy to clean up.
        """
        project, err = _require_project_manager(
            request, request.data.get("project_id") or request.GET.get("project_id")
        )
        if err:
            return err

        label_id = request.data.get("label_id") or request.GET.get("label_id")
        try:
            label = ProjectLabel.objects.get(label_id=label_id, team=project.team_id)
        except (ProjectLabel.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Label not found."}, status=status.HTTP_404_NOT_FOUND)

        label_pk = label.label_id  # Django clears the pk on delete()
        with transaction.atomic():
            label.delete()
            record_workspace_change(
                team_id=project.team_id,
                entity_kind="label",
                entity_id=label_pk,
                action="delete",
            )
        _invalidate_label_project_list(project.team_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ProjectLabelAssignmentView(AuthenticatedAPIView):
    """Which catalog labels apply to ONE project. Owner-gated."""

    def put(self, request):
        """Replace this project's label set with `label_ids` (full set).

        A full-set PUT rather than add/remove deltas: the picker UI is a
        multi-select whose state IS the desired set, and replacing
        idempotently avoids the double-click / stale-checkbox races an
        incremental API invites.
        """
        project, err = _require_project_manager(request, request.data.get("project_id"))
        if err:
            return err

        raw_ids = request.data.get("label_ids")
        if not isinstance(raw_ids, list):
            return Response(
                {"error": "label_ids must be a list."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Scoped to the project's OWN team in the service, so a caller can't attach
        # another team's label by guessing an id.
        labels = replace_project_labels(project, raw_ids)
        return Response(
            [_label_payload(label) for label in labels],
            status=status.HTTP_200_OK,
        )


class RemoveProjectMemberView(AuthenticatedAPIView):
    """POST /api/v2/project/member/remove/ — an owner or editor removes ANOTHER member
    (MIP-1371). Body: `project_id`, `user_id`, optional `unassign_open_tasks` (bool).
    `GET` with `project_id` and `user_id` answers what the confirm dialog names: how many
    open tasks and milestones the person holds in this project. The rules and the cleanup
    are `project_manage.remove_member`'s, which the agent tool shares."""

    @staticmethod
    def _project(project_id):
        try:
            return ProjectMaster.objects.get(project_id=project_id, is_deleted=False)
        except (ProjectMaster.DoesNotExist, ValueError, TypeError):
            return None

    def get(self, request):
        project = self._project(request.query_params.get("project_id"))
        user_id = request.query_params.get("user_id")
        if project is None or not user_id:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_manage(resolve_project_role(project, request.user.id)):
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        if not ProjectMembers.objects.filter(
            project_id=project.project_id, attendee_id=user_id
        ).exists():
            return Response(
                {"error": "That user is not a member of this project."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            {
                "userId": str(user_id),
                "openWork": count_open_work(
                    project.team_id, user_id, project_id=project.project_id
                ),
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        project = self._project(request.data.get("project_id"))
        user_id = request.data.get("user_id")
        if project is None or not user_id:
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        # Only someone on the project hears "View only"; anyone else gets the usual answer.
        if is_project_member(project.project_id, request.user.id) and (
            res := view_only_project_response(project.project_id, request.user.id)
        ):
            return res
        try:
            unassigned = remove_member(
                project,
                user_id,
                actor_id=request.user.id,
                unassign=request.data.get("unassign_open_tasks") is True,
                request=request,
            )
        except ProjectRefused as refused:
            return Response({"error": refused.message}, status=refused.status)
        return Response(
            {"projectId": project.project_id, "userId": str(user_id), "unassigned": unassigned},
            status=status.HTTP_200_OK,
        )


class ProjectMemberRoleView(AuthenticatedAPIView):
    """Set another member's permission role within a project.

    Mirrors `TeamMemberRoleView` — owner or editor may call it, the
    target must not be the owner (that's a transfer), and the new role
    must be assignable (editor/viewer, never owner).

    No cache invalidation needed: `/project/profile/` — the only payload
    carrying `memberRole` — is uncached, and `/project/projects/` (which
    is cached) carries no member rows.
    """

    def put(self, request):
        project_id = request.data.get("project_id")
        user_id = request.data.get("user_id")
        member_role = request.data.get("member_role")

        if not project_id or not user_id or not member_role:
            return Response(
                {"error": "project_id, user_id and member_role are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            project = ProjectMaster.objects.get(project_id=project_id)
        except (ProjectMaster.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)

        if not can_manage(resolve_project_role(project, request.user.id)):
            return Response(
                {"error": "Only the project owner or an editor can change member roles."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if res := view_only_project_response(project.project_id, request.user.id):
            return res

        try:
            change_member_role(project, user_id, member_role, request=request)
        except ProjectRefused as refused:
            return Response({"error": refused.message}, status=refused.status)

        return Response(
            {"userId": str(user_id), "memberRole": member_role},
            status=status.HTTP_200_OK,
        )
