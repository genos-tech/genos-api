import base64
import binascii
import hashlib
import json
import logging
import secrets
import time
import uuid
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apis.request_id import describe_exception
from origin.models.common.invite_models import TeamInvite
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.serializers.common.team_serializers import TeamMasterSerializer, TeamMembersSerializer
from origin.services import blind_index, huddles, stored_files, webhook_reach
from origin.services.email import send_templated_email
from origin.services.external_grants import host_team_ids_for_user
from origin.services.first_workspace import Refused, start_first_workspace
from origin.services.hidden_scope import project_hidden_from
from origin.services.member_removal import (
    clean_up_after_removal,
    count_open_work,
    memberships_ended,
    memberships_in_team,
)
from origin.services.member_roles import (
    ASSIGNABLE_ROLES,
    GUEST,
    OWNER,
    VIEWER,
    can_manage,
    can_remove_member,
    is_assignable,
    resolve_project_role,
    resolve_team_role,
)
from origin.services.realtime_push import announced_by_sockets, push_membership_removed
from origin.services.request_notices import tell_approved
from origin.services.security_events import record_security_event, user_label
from origin.services.starter_language import starter_language
from origin.services.team_join_request import ask_to_join, my_requests
from origin.services.team_membership import (
    InviteAcceptError,
    TeamBillingCancelFailed,
    TeamMembershipInvalid,
    accept_invite,
    join_team,
    keep_outgoing_owner,
    remove_team_member,
)
from origin.services.team_setup import DepartmentsRefused, finish_new_team, parse_departments
from origin.services.throttles import (
    InviteThrottle,
    RecordedThrottleMixin,
    address_key,
    with_defaults,
)
from origin.views.common.base_auth_api_view import AuthenticatedAPIView
from origin.views.utils.batch_limits import MAX_INVITE_EMAILS, check_batch_size
from origin.views.utils.inbox_approval import (
    JOIN_TEAM_REQUEST,
    already_answered,
    is_still_open,
    load_request_item,
    locked,
    mark_approved,
    mark_approved_if_open,
    not_found,
    refuse_or_repeat,
)
from origin.views.utils.incremental import (
    build_delta_response,
    capture_server_time,
    check_since,
)
from origin.views.utils.request_validators import as_uuid, body_object, is_own_user_id
from origin.views.utils.roster_fields import shown_location
from origin.views.utils.scope_guards import (
    external_people_for_member,
    external_visible_user_ids,
    guest_visible_user_ids,
    is_project_member,
    is_team_member,
    participates_in_team,
    require_team_member_or_response,
    shell_visible_user_ids,
    team_standing,
)
from origin.views.utils.upload_validation import check_image_upload

logger = logging.getLogger(__name__)


#############################
# Team Master views
#############################
def _field_errors(serializer) -> dict:
    """The 400 body for a refused team (MIP-1847).

    The field messages stay as the serializer words them (the app that matches on text keeps
    working), and each one now comes with a stable `code`: DRF's own (`unique`, `blank`,
    `required`, `invalid`, ...) or the one the view gives (`unique` for an address already in
    use). `codes` has one per refused field. `field` and `code` name the first refused field in
    the form's order, which is the one the app shows first. `hint` is only for a name error; it
    used to be sent with every one.
    """
    errors = dict(serializer.errors)
    # Each message is a DRF ErrorDetail, which carries the code it was raised with.
    codes = {name: messages[0].code for name, messages in errors.items()}
    first = next(iter(codes))
    body = {**errors, "codes": codes, "field": first, "code": codes[first]}
    if "team_name" in errors:
        body["hint"] = "Try with different team_name"
    return body


class TeamMasterView(AuthenticatedAPIView):
    def post(self, request):
        """Create a team owned by the CALLER.

        The owner used to be whatever `owner_id` the body named, checked
        against nothing, so a signed-in user could create a team owned by
        someone else: it appeared in that person's team list and billing,
        and once the creator was in it (the starter workspace makes them a
        member), it blocked the victim's account deletion. The owner is now
        always `request.user`. `owner_id` is still accepted, because the
        app sends the caller's own id, but one naming anybody else is
        refused rather than ignored, so a confused or hostile client hears
        about it.

        A refused request is a 400 that writes nothing. Its body names the field it is about in
        `field`, with a stable `code` for it (also in `codes`, one per refused field): `unique`
        (the name, or the address, is already in use), `blank`, `required`, `invalid` (not an
        email address) and `max_length` for the team fields. A bad `departments` list is a 400
        with `error` (its text), `code` and `field: "departments"`; `code` is one of
        `departments_not_a_list`, `department_name_too_long`, `department_name_invalid`,
        `too_many_departments`. A refused `owner_id` is a 400 with `error` only.
        """
        body = body_object(request)

        claimed_owner = body.get("owner_id")
        if claimed_owner is not None and not is_own_user_id(claimed_owner, request.user):
            return Response(
                {"error": "owner_id must be your own user id."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The departments the owner named (MIP-1691). Checked BEFORE anything is made: a bad list
        # is a 400 and no team exists afterwards.
        try:
            departments = parse_departments(body.get("departments"))
        except DepartmentsRefused as refused:
            # `code` says which rule refused the list (MIP-1847); `error` keeps its text.
            return Response(
                {"error": str(refused), "code": refused.code, "field": "departments"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Only the fields the body carries: a missing one then gets the
        # serializer's "This field is required." 400 instead of a KeyError.
        data = {key: body[key] for key in ("team_name", "team_email") if key in body}
        data["owner"] = request.user.pk

        serializer = TeamMasterSerializer(data=data)
        if serializer.is_valid():
            team = serializer.save()

            # The opt-in starter workspace (readiness plan §3.3: the box must be the literal
            # `true`, read here and never by the serializer, which is fields="__all__" over a model
            # that carries is_demo), the owner's membership, the default chat and the departments
            # the owner named (MIP-1691). Best-effort: it must not lose the team.
            summary = finish_new_team(
                team,
                request.user,
                with_starter=body.get("with_starter") is True,
                departments=departments,
                language=starter_language(request.user, request, body.get("language")),
            )

            data = {
                "teamDetails": {
                    "teamId": serializer.data["team_id"],
                    "teamName": serializer.data["team_name"],
                    "teamEmail": serializer.data["team_email"],
                    "teamOwnerId": serializer.data["owner"],
                    "teamImgPath": serializer.data.get("profile_image_file_name"),
                }
            }
            if departments:
                data["departments"] = summary
            return Response(data, status=status.HTTP_201_CREATED)

        return Response(_field_errors(serializer), status=status.HTTP_400_BAD_REQUEST)

    def put(self, request):
        """Update editable team-master fields: `team_name` and `owner_id`.

        Only the current owner is allowed (lets the existing owner
        transfer the team to another member before leaving). The new
        owner must already be an active member of the team — otherwise
        the team could be handed off to outsiders. `team_name` is unique
        team-wide; collisions return 409 with a clear error.

        The per-user `team:my_teams:<user_id>` cache has a 60s TTL and
        will refresh on its own; we don't fan out invalidation here.
        """
        team_id = request.data.get("team_id")
        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            team = TeamMaster.objects.get(team_id=team_id)
        except TeamMaster.DoesNotExist:
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        # Split gate. Renaming is ordinary management, so editors may do
        # it; handing the team to someone else is ownership itself and
        # stays with the owner. Previously both were owner-only.
        actor_role = resolve_team_role(team, request.user.id)
        if not can_manage(actor_role):
            return Response(
                {"error": "Only the team owner or an editor can edit the team."},
                status=status.HTTP_403_FORBIDDEN,
            )

        new_name = request.data.get("team_name")
        new_owner_id = request.data.get("owner_id")
        if new_owner_id is not None and actor_role != OWNER:
            return Response(
                {"error": "Only the team owner can transfer ownership."},
                status=status.HTTP_403_FORBIDDEN,
            )
        update_fields = []

        if new_name is not None:
            new_name = (new_name or "").strip()
            if not new_name:
                return Response(
                    {"error": "team_name cannot be empty."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            collision = (
                TeamMaster.objects.filter(team_name=new_name).exclude(team_id=team.team_id).exists()
            )
            if collision:
                return Response(
                    {"error": "Another team already uses that name."},
                    status=status.HTTP_409_CONFLICT,
                )
            team.team_name = new_name
            update_fields.append("team_name")

        previous_owner_id = team.owner_id
        if new_owner_id is not None and str(new_owner_id) != str(team.owner.id):
            is_active_member = TeamMembers.objects.filter(
                team_id=team_id, attendee_id=new_owner_id, is_deleted=False
            ).exists()
            if not is_active_member:
                return Response(
                    {"error": "The new owner must already be a member of the team."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            team.owner_id = new_owner_id
            update_fields.append("owner")

        if not update_fields:
            return Response(
                {"error": "No editable fields supplied."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        update_fields.append("ts_updated_at")
        with transaction.atomic():
            team.save(update_fields=update_fields)
            if "owner" in update_fields:
                keep_outgoing_owner(team.team_id, previous_owner_id)
                webhook_reach.pause_if_not_managing(team.team_id, previous_owner_id)
        if "owner" in update_fields:
            record_security_event(
                SecurityAction.OWNER_TRANSFERRED,
                request=request,
                team_id=team.team_id,
                target_type="team",
                target_id=team.team_id,
                target_label=team.team_name,
                metadata={
                    "from_user_id": str(previous_owner_id),
                    "to_user_id": str(team.owner_id),
                    "to_user": user_label(team.owner_id),
                },
            )
        return Response(
            {
                "teamId": str(team.team_id),
                "teamName": team.team_name,
                "teamOwnerId": str(team.owner.id) if team.owner else None,
            },
            status=status.HTTP_200_OK,
        )


class TeamStartView(AuthenticatedAPIView):
    """`POST /team/start/`: the caller's first workspace, made for them (MIP-3427).

    A new person with no invite used to meet a form that asked for a team name. The app now asks
    this instead, once the team list has loaded empty. The server decides whether the person may
    have one (see `services/first_workspace`): never a demo account, never someone who has or had a
    team, was invited, asked to join a team or is a guest. The owner is always the caller; the body
    takes `team_name` (the app words it in the person's language, tidied here, a taken name
    gets a short suffix), `with_starter` (the sample data; only the literal `true` turns it on)
    and `language` (what the app shows, for the sample data; the browser's when not sent).

    201 `{created: true, teamDetails}` in the shape of `team/create/`. 409 `{created: false,
    reason}` when the person must not get one, `reason` being `demo`, `had_team`, `guest`, `invite`
    or `join_request`; nothing is written. Two calls for one person make one team: the second is
    a 409 `had_team`.
    """

    def post(self, request):
        body = body_object(request)
        try:
            outcome = start_first_workspace(
                request.user,
                name=body.get("team_name"),
                with_starter=body.get("with_starter") is True,
                language=starter_language(request.user, request, body.get("language")),
            )
        except RuntimeError:
            logger.exception("first workspace: no free name for user=%s", request.user.pk)
            return Response(
                {"error": "Could not create the workspace."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        if isinstance(outcome, Refused):
            return Response(
                {"created": False, "reason": outcome.reason}, status=status.HTTP_409_CONFLICT
            )
        team, serializer = outcome
        return Response(
            {
                "created": True,
                "teamDetails": {
                    "teamId": serializer.data["team_id"],
                    "teamName": serializer.data["team_name"],
                    "teamEmail": serializer.data["team_email"],
                    "teamOwnerId": serializer.data["owner"],
                    "teamImgPath": serializer.data.get("profile_image_file_name"),
                },
            },
            status=status.HTTP_201_CREATED,
        )


class TeamProfileImageView(AuthenticatedAPIView):
    parser_classes = [MultiPartParser]

    def put(self, request):
        team_id = request.POST.get("team_id")
        team_profile_image = request.FILES.get("team_profile_image")

        if team_profile_image is None:
            return Response(
                {"error": "team_profile_image is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Tier size limit, then a raster sniff; stored under a generated
        # name. See `upload_validation`.
        upload, res = check_image_upload(request.user, team_profile_image)
        if res:
            return res

        try:
            team_data = TeamMaster.objects.get(team_id=team_id)
        except TeamMaster.DoesNotExist:
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        # This endpoint previously had NO authorization check at all —
        # any authenticated user could replace any team's avatar. The FE
        # only ever showed the button to the owner, so the hole was
        # invisible. Gated to owner/editor now, matching rename.
        if not can_manage(resolve_team_role(team_data, request.user.id)):
            return Response(
                {"error": "Only the team owner or an editor can change the team image."},
                status=status.HTTP_403_FORBIDDEN,
            )

        previous = team_data.profile_image_file.name if team_data.profile_image_file else ""

        # Only update the FileField
        new_profile_image_data = {
            "profile_image_file": upload.file,
        }

        serializer = TeamMasterSerializer(team_data, data=new_profile_image_data, partial=True)
        if serializer.is_valid():
            saved_team = serializer.save(profile_image_size_bytes=upload.size_bytes)

            # At this point, Django has stored the file, possibly renamed
            # Now get the actual stored filename
            stored_file_name = saved_team.profile_image_file.name.split("/")[-1]
            # Append `?v=<ms-timestamp>` so the served URL is unique per
            # upload — mirrors UserProfileImageView / ProjectProfileImageView.
            # The generated filename already changes per upload; the suffix
            # predates it, from when the FE's fixed `profile.jpg` name reused
            # one path on an overwriting storage and the browser served the
            # stale cached team avatar. The query string is ignored by media
            # path-matching.
            cache_buster = int(time.time() * 1000)
            saved_team.profile_image_file_name = (
                f"team_profiles/{team_id}/{stored_file_name}?v={cache_buster}"
            )
            saved_team.save(update_fields=["profile_image_file_name"])
            stored_files.remove_replaced(previous)

            return Response(TeamMasterSerializer(saved_team).data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class CheckTeamExistsView(AuthenticatedAPIView):
    def get(self, request):
        team_id = request.GET.get("team_id", None)

        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Deliberately answerable for a team you are NOT in: this backs
        # the join-by-id flow (`joinTeamFrom.tsx`), where the whole point
        # is looking up a team before you belong to it. Requiring
        # membership here would break joining a team entirely.
        #
        # So the fix is narrowing the payload, not refusing it. A
        # non-member gets what the join card renders and nothing else;
        # `teamOwnerId` names a specific person and is read by no caller
        # in that state, so it is withheld. Members — the boot-time
        # `initCurrentTeam` path, which feeds `setCurrentTeam` — still
        # get the full object, unchanged.
        team_info = TeamMaster.objects.filter(Q(team_id=team_id)).values()
        if len(team_info) == 1:
            row = team_info[0]
            details = {
                "teamId": row["team_id"],
                "teamName": row["team_name"],
                # Shown on the join card so someone can confirm they have
                # the right team before asking to join. A product
                # decision, made explicitly: it is the team's contact
                # address, not a member's.
                "teamEmail": row["team_email"],
                "teamImgPath": row["profile_image_file_name"],
            }
            if is_team_member(team_id, request.user.id):
                details["teamOwnerId"] = row["owner_id"]
            res = {"exist": True, "teamDetails": details}
        else:
            res = {"exist": False, "teamDetails": {}}

        return Response(res, status=status.HTTP_200_OK)


def _record_member_added(request, team_id, attendee_id, *, via: str) -> None:
    # A project's system user joins the team as part of creating the
    # project; that is plumbing, not somebody gaining access.
    if CustomUser.objects.filter(id=attendee_id, is_system_user=True).exists():
        return
    record_security_event(
        SecurityAction.MEMBER_ADDED,
        request=request,
        team_id=team_id,
        target_type="user",
        target_id=attendee_id,
        target_label=user_label(attendee_id),
        metadata={"via": via},
    )


class TeamMembersView(AuthenticatedAPIView):
    @staticmethod
    def _seed_guide_notes_best_effort(request, team_id) -> None:
        """Give the joining user their Genos Guide notes (per user, per
        team — see services/guide_notes.py for why my-notes and why this
        hook). Runs on BOTH the new-membership and already-a-member
        paths: the client calls /team/join/ on every team switch, which
        is exactly how existing users pick the guide up. The folder
        check inside makes repeats a cheap no-op. Best-effort — a guide
        problem must never fail a join."""
        try:
            # Only self-joins: this endpoint can be called with an
            # attendee that isn't the caller, and notes are personal.
            if str(request.data.get("attendee_id")) != str(request.user.id):
                return
            if getattr(request.user, "is_demo", False):
                return  # the demo has its own richer seed
            from origin.models.common.team_models import TeamMaster
            from origin.services.demo_seeder import kick_off_demo_reindex
            from origin.services.guide_notes import seed_guide_notes

            team = TeamMaster.objects.filter(team_id=team_id).first()
            if team is None:
                return
            language = starter_language(request.user, request, body_object(request).get("language"))
            if seed_guide_notes(request.user, team, language=language):
                # Fresh notes are only useful once searchable.
                # Guide seeding only writes notes and a folder: do not walk the busy
                # channels of a team that already exists.
                kick_off_demo_reindex(team.team_id, entity_types=("note", "note_folder"))
        except Exception:  # noqa: BLE001 — joining matters more than the guide
            logger.exception("guide-note seeding failed for team=%s", team_id)

    @staticmethod
    def _authorize(request, team_id, attendee_id):
        """Return an error `Response`, or `None` when the join is allowed.

        This endpoint used to perform NO authorization at all: it read
        `team_id` and `attendee_id` straight from the body and wrote the
        membership row, so any authenticated user could add anyone —
        including themselves — to any team whose id they knew. Team ids
        are UUIDs, but ids leak through invites, inbox payloads and
        shared links, and adding *yourself* only needs an id you already
        hold.

        Closing it is delicate because four legitimate callers share this
        one route, and one of them is not a self-join:

        1. **Fresh team creation.** `TeamMasterView.post` does NOT write
           a membership row, so the creator has none — the client calls
           here immediately afterwards. Allowed via the owner FK.
        2. **Team switch.** The client calls this on every team switch
           (that is also the Genos Guide seeding hook below). Allowed for
           a LIVE row only, and `post` writes no membership for it. A
           soft-deleted row is refused (MIP-2820): removal and leaving
           write the same row, so honouring it let a removed person add
           themselves back.
        3. **The project system user.** Project creation signs up an
           `is_system_user` account and joins it to the team. That is a
           join of somebody *else*, performed by whoever created the
           project — who need not be an owner or editor.
        4. **Deliberately adding a person.** Owner/editor only, matching
           the gate on `InviteTeamMembersView`.

        Anything else — a stranger, or someone who left or was removed —
        is refused. Joining and coming back have their own vetted routes:
        `/team/invite/accept/` (token) and `/team/join/fromInbox/`
        (approved request). A refused self-join says in `has_access` whether
        the caller can still read something in the team (a project guest or a
        cross-team participant), so the app does not take them for departed
        (MIP-2832). Read from the rows, not from the cached team list.
        """
        actor_id = str(request.user.id)
        is_self = str(attendee_id) == actor_id

        live, on_team = team_standing(team_id, request.user.id)
        # Nobody is added to a deleted team, by themselves or by anyone on it.
        if on_team and not live:
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        if is_self:
            # (1) the owner FK covers a team whose creator has no row
            # yet; (2) a live row covers the team switch.
            if on_team:
                return None
            return Response(
                {
                    "error": "Join this team through an invitation.",
                    "has_access": participates_in_team(team_id, request.user.id),
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # Adding someone else always requires the actor to be in the team.
        if not on_team:
            return Response(
                {"error": "Team not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # (3) System users aren't people: they are created by the project
        # flow and never sign in, so any team member may attach one.
        if CustomUser.objects.filter(id=attendee_id, is_system_user=True).exists():
            return None

        # (4) Everyone else is a person, so this is member management.
        team = TeamMaster.objects.filter(team_id=team_id).first()
        if not can_manage(resolve_team_role(team, request.user.id)):
            return Response(
                {"error": "Only the team owner or an editor can add members."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return None

    @staticmethod
    def _via(request) -> str:
        return "self" if str(request.data.get("attendee_id")) == str(request.user.id) else "direct"

    def post(self, request):
        team_id = request.data.get("team_id")
        attendee_id = request.data.get("attendee_id")
        if not team_id or not attendee_id:
            return Response(
                {"error": "team_id and attendee_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if res := self._authorize(request, team_id, attendee_id):
            return res

        data = {"team": team_id, "attendee": attendee_id}

        # A non-owner's self-join is a team switch and writes no membership. Not calling
        # `join_team` also means a removal that lands after `_authorize` is not undone (MIP-2820).
        if (
            self._via(request) == "self"
            and not TeamMaster.objects.filter(team_id=team_id, owner=request.user).exists()
        ):
            self._seed_guide_notes_best_effort(request, team_id)
            return Response(data, status=status.HTTP_201_CREATED)

        # A previously soft-deleted membership is brought back in place, a new one is created
        # and the default chats are joined, in one transaction (`join_team`).
        try:
            result = join_team(team_id, attendee_id, announce=not announced_by_sockets(request))
        except TeamMembershipInvalid as exc:
            return Response(exc.errors, status=status.HTTP_400_BAD_REQUEST)
        if result.joined:
            _record_member_added(request, team_id, attendee_id, via=self._via(request))
        self._seed_guide_notes_best_effort(request, data["team"])
        # A new row answers with the row; a rejoin or a team switch echoes the request.
        body = TeamMembersSerializer(result.member).data if result.created else data
        return Response(body, status=status.HTTP_201_CREATED)


def _billing_cancel_refused() -> Response:
    """The team would close with this departure and its subscription could not be cancelled: nothing
    changed (MIP-2285). Retryable."""
    return Response(
        {
            "error": "We could not cancel the team's subscription, so nothing was changed. "
            "Please try again in a minute."
        },
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


class LeaveTeamView(AuthenticatedAPIView):
    """Soft-delete the requester's membership in a team.

    Owners cannot leave (would orphan the team); the frontend hides the
    Leave button when ownerId matches the user, but we re-check here so
    a hand-crafted request can't bypass that. Soft-delete keeps the row
    for a later invite or approved request, which `join_team` brings back
    in place. The person cannot bring it back alone (MIP-2820).
    """

    def post(self, request):
        team_id = request.data.get("team_id")
        attendee_id = request.data.get("attendee_id")
        if not team_id or not attendee_id:
            return Response(
                {"error": "team_id and attendee_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Only the requester can leave themselves. Comparing strings
        # because attendee_id arrives as a JSON string but request.user.id
        # is an int on the auth model.
        if str(request.user.id) != str(attendee_id):
            return Response(
                {"error": "You can only leave a team on your own behalf."},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            team = TeamMaster.objects.get(team_id=team_id)
        except TeamMaster.DoesNotExist:
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        if team.owner and str(team.owner.id) == str(attendee_id):
            return Response(
                {"error": "The team owner cannot leave the team."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        member = TeamMembers.objects.filter(
            team_id=team_id, attendee_id=attendee_id, is_deleted=False
        ).first()
        if member is None:
            return Response(
                {"error": "You are not a member of this team."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Read BEFORE the rows go, for the live socket cut-off.
        lost_projects, lost_channels = memberships_in_team(team.team_id, attendee_id)

        # Not a bare `is_deleted = True`: leaving also has to give up
        # whatever this team's cross-team shares granted this person in
        # OTHER teams. See `remove_team_member` for why that cascade
        # cannot be skipped.
        try:
            with transaction.atomic():
                remove_team_member(team_id, attendee_id)
                # As after a removal: search access and connected apps follow at once
                # (MIP-2847). Open work stays in their name; leaving asks nothing about it.
                clean_up_after_removal(team.team_id, attendee_id, unassign=False)
        except TeamBillingCancelFailed:
            return _billing_cancel_refused()
        # Their open sockets leave the team's rooms now (MIP-2706). Never scope "team": the app
        # answers that with a hard load of /workspace, which would override the Leave button's own
        # way out. The push helper asks sockets to leave the team's room too (`leaveTeamRoom`).
        push_membership_removed(
            user_id=attendee_id,
            team_id=team.team_id,
            scope="channel",
            project_ids=lost_projects,
            channels=memberships_ended(lost_channels, attendee_id),
        )
        huddles.after_access_lost([attendee_id])
        record_security_event(
            SecurityAction.MEMBER_REMOVED,
            request=request,
            team_id=team.team_id,
            target_type="user",
            target_id=attendee_id,
            target_label=user_label(attendee_id),
            metadata={"via": "left"},
        )
        return Response(
            {"team_id": team_id, "attendee_id": attendee_id},
            status=status.HTTP_200_OK,
        )


class TeamJoinRequestsView(AuthenticatedAPIView):
    """Ask a team to be let in, and see what the caller asked for (MIP-3995).

    `POST /team/join/requests/` `{team_id}` files the request with the team's owner, who answers
    it in their Inbox (`JoinTeamFromInboxView`). The caller names the team and nothing else: the
    words and the receiver are the server's. 201 `{created: true, teamId, teamName}`, and
    `created: false` when a request of theirs waits already. 409 `{code: "member"}` for a team
    they are in, 404 for an id that names no team, a deleted one or one without an owner. Like
    `CheckTeamExistsView` it answers for a team the caller is not in: that is what it is for.

    `GET` lists the caller's own: `{requests: [{teamId, teamName, status, askedAt}]}`, `status`
    being `waiting` or `declined` (of the last 30 days). A person with no team has no Inbox to
    read it in.
    """

    def get(self, request):
        return Response({"requests": my_requests(request.user)}, status=status.HTTP_200_OK)

    def post(self, request):
        team_id = as_uuid(body_object(request).get("team_id"))
        team = (
            TeamMaster.objects.filter(team_id=team_id, is_deleted=False, owner__isnull=False)
            .only("team_id", "team_name", "owner")
            .first()
            if team_id
            else None
        )
        if team is None:
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
        if is_team_member(team.team_id, request.user.id):
            return Response(
                {"error": "You are in this team already.", "code": "member"},
                status=status.HTTP_409_CONFLICT,
            )
        created = ask_to_join(team, request.user)
        return Response(
            {"created": created, "teamId": str(team.team_id), "teamName": team.team_name},
            status=status.HTTP_201_CREATED,
        )


class JoinTeamFromInboxView(AuthenticatedAPIView):
    """Approve a join-team request from the inbox.

    The item is the authorization, so it has to be a real request (MIP-940, see
    `inbox_approval`): addressed to the caller, sent by someone else, of the
    join-team type, and still pending. The team is the ITEM's, never the one in
    the request body, and the caller must be allowed to add people to it.
    Before, a request addressed to yourself added you to any team whose id you
    knew.
    """

    def post(self, request):
        item, error = load_request_item(request, item_type=JOIN_TEAM_REQUEST)
        if error is not None:
            return error

        team = TeamMaster.objects.filter(team_id=item.team_id, is_deleted=False).first()
        if team is None or not can_manage(resolve_team_role(team, request.user.id)):
            return not_found()
        team_id = str(team.team_id)
        attendee_id = str(item.sender_id)

        data = {"team": team_id, "attendee": attendee_id}
        membership = TeamMembers.objects.filter(
            team_id=team_id, attendee_id=attendee_id, is_deleted=False
        )
        # Already a member: answered before the request's own state is asked about.
        if membership.exists():
            data["teamName"] = team.team_name
            with transaction.atomic():
                if mark_approved_if_open(item):
                    tell_approved(item, request.user, team.team_name, {"team_name": team.team_name})
                else:
                    data["answeredNow"] = False  # answered before this call
            if "answeredNow" not in data or item.request_status == "approved":
                data["noticeSent"] = True
            return Response(data, status=status.HTTP_201_CREATED)

        if not is_still_open(item):
            return already_answered()

        # A previously soft-deleted membership is brought back in place (otherwise the unique
        # constraint on (team, attendee) would refuse the insert and the person would stay out
        # after the approve click), a new one is created; the default chats are joined, in one
        # transaction (`join_team`).
        try:
            with transaction.atomic():
                row = locked(item)
                if not is_still_open(row):
                    # Approved by another call since the check above.
                    return refuse_or_repeat(
                        row,
                        request.user,
                        {**data, "teamName": team.team_name},
                        still_granted=membership.exists,
                    )
                result = join_team(team_id, attendee_id, announce=not announced_by_sockets(request))
                mark_approved(item)
                tell_approved(item, request.user, team.team_name, {"team_name": team.team_name})
        except TeamMembershipInvalid as exc:
            return Response(exc.errors, status=status.HTTP_400_BAD_REQUEST)
        if result.joined:
            _record_member_added(request, team_id, attendee_id, via="join_request")
        # A new row answers with the row; a returning member with the request's echo.
        res = TeamMembersSerializer(result.member).data if result.created else data
        res["teamName"] = team.team_name
        res["noticeSent"] = True
        return Response(res, status=status.HTTP_201_CREATED)


#############################
# Team invite views
#############################
class InviteTeamMembersView(AuthenticatedAPIView):
    """Email-invite one or more people to a team, or to one project as a
    guest.

    Returns a per-email result so the modal can show what happened to
    each address. A send failure for one address doesn't abort the batch.

    Pass `project_id` to invite GUESTS instead of members: acceptance
    then writes a `ProjectMembers` row scoped to that project and no
    team membership at all. External collaborators have no inbox and no
    workspace to browse, so an emailed token is the only entry point
    that works for them — which is why this reuses the existing invite
    machinery rather than adding a request/approve flow.
    """

    throttle_classes = with_defaults(InviteThrottle)

    def post(self, request):
        team_id = request.data.get("team_id")
        emails = request.data.get("emails") or []
        project_id = request.data.get("project_id")
        as_guest = project_id is not None
        if not team_id or not isinstance(emails, list):
            return Response(
                {"error": "team_id and a list of emails are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if res := check_batch_size(emails, MAX_INVITE_EMAILS, "emails"):
            return res

        try:
            team = TeamMaster.objects.get(team_id=team_id, is_deleted=False)
        except TeamMaster.DoesNotExist:
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        project = None
        if as_guest:
            project = ProjectMaster.objects.filter(
                project_id=project_id, team=team, is_deleted=False
            ).first()
            # 404 for "not yours" as well as "not there" — the project id
            # is a sequential integer.
            if project is None or not is_project_member(project_id, request.user.id):
                return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
            # Bringing an outsider in is management, so it needs a
            # manager — of the project, or of the team above it. A guest
            # can never satisfy either (GUEST is not in MANAGER_ROLES),
            # so guests cannot invite further guests.
            may_invite = can_manage(resolve_project_role(project, request.user.id)) or can_manage(
                resolve_team_role(team, request.user.id)
            )
            if not may_invite:
                return Response(
                    {"error": "Only a project owner or editor can invite guests."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            # And only a member of the team brings a guest into its projects (MIP-2829). A project
            # role alone is not enough: it was written while the person was on the team, and a
            # removed project owner kept theirs (`ProjectMaster.owner`), so they could invite
            # themselves back. Same 404 as a project that is not theirs; a guest
            # is refused above with the 403 it always had.
            if not is_team_member(team.team_id, request.user.id):
                return Response({"error": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
        # Owner OR editor — mirrors TeamMasterView.put. This gate used to
        # be owner-only, which made a single person the bottleneck for
        # every new hire; the editor role exists precisely to lift it.
        elif not can_manage(resolve_team_role(team, request.user.id)):
            return Response(
                {"error": "Only the team owner or an editor can invite members."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Captured once so a later-nulled invited_by FK can't break the
        # email body, and to avoid re-reading per address.
        inviter_name = request.user.username
        expiry_days = max(1, settings.TEAM_INVITE_TOKEN_EXPIRY_MINUTES // 1440)

        results = []
        seen = set()
        for raw in emails:
            email = (raw or "").strip().lower()
            if not email or email in seen:
                continue
            seen.add(email)

            try:
                validate_email(email)
            except DjangoValidationError:
                results.append({"email": email, "status": "invalid_email"})
                continue

            # Already there? Skip, send nothing. "There" means the
            # project for a guest invite and the team for a member one —
            # a full team member is deliberately NOT reported as
            # already_member for a guest invite, because adding them to
            # the project is a legitimate thing to want.
            member_user = CustomUser.objects.with_email(email).filter(is_deleted=False).first()
            if member_user and as_guest:
                already = ProjectMembers.objects.filter(
                    project=project, attendee_id=member_user.id
                ).exists()
            elif member_user:
                already = TeamMembers.objects.filter(
                    team_id=team_id, attendee_id=member_user.id, is_deleted=False
                ).exists()
            else:
                already = False
            if already:
                results.append({"email": email, "status": "already_member"})
                continue

            # Re-invite: refresh token + expiry on an existing pending
            # invite rather than inserting a duplicate row. Scoped by
            # project too, so a pending team invite and a pending guest
            # invite to the same address are separate rows rather than
            # one silently overwriting the other's role.
            invite = TeamInvite.objects.filter(
                blind_index.INVITE_EMAIL.matches(email),
                team=team,
                status="pending",
                project=project,
            ).first()
            resent = invite is not None
            raw_token = secrets.token_urlsafe(32)
            if invite is None:
                invite = TeamInvite(team=team, invited_email=email)
            invite.member_role = GUEST if as_guest else VIEWER
            invite.project = project
            invite.invited_by = request.user
            invite.token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
            invite.expires_at = timezone.now() + timedelta(
                minutes=settings.TEAM_INVITE_TOKEN_EXPIRY_MINUTES
            )
            invite.status = "pending"
            invite.save()

            invite_url = f"{settings.FRONTEND_BASE_URL}/accept-invite?token={raw_token}"
            # A guest is being invited to a PROJECT, so name the project.
            # Saying "join <team>" to an external contractor would both
            # misdescribe what they get and disclose more about the
            # workspace than they are being given access to.
            scope_name = project.project_name if as_guest else team.team_name
            try:
                send_templated_email(
                    to=email,
                    subject=f"You're invited to join {scope_name} on Genos",
                    template_base="team_invitation",
                    context={
                        "inviter_name": inviter_name,
                        "team_name": scope_name,
                        "invite_url": invite_url,
                        "expiry_days": expiry_days,
                    },
                )
            except Exception as exc:
                # The type only: a mail error's text quotes the address (MIP-622).
                logger.error(
                    "Invite email send failed for invite=%s: %s", invite.pk, describe_exception(exc)
                )
                results.append({"email": email, "status": "failed"})
                continue

            record_security_event(
                SecurityAction.INVITE_SENT,
                request=request,
                team_id=team.team_id,
                target_type="invite",
                target_id=invite.pk,
                target_label=email,
                metadata={
                    "role": invite.member_role,
                    "project_id": project.project_id if project else None,
                    "resent": resent,
                },
            )
            results.append(
                {"email": email, "status": "already_invited_resent" if resent else "sent"}
            )

        return Response({"results": results}, status=status.HTTP_200_OK)


class InvitePreviewThrottle(RecordedThrottleMixin, AnonRateThrottle):
    """The token is 32 random bytes, so this isn't about guessing one —
    it caps what an anonymous caller can make the endpoint do (a hash
    and up to three queries per request). A visitor opening their invite
    link calls it once or twice."""

    rate = "30/min"
    scope = "invite_preview"

    def get_cache_key(self, request, view):
        return address_key(self, request)


class InvitePreviewView(APIView):
    """Public: describe an invite token so the frontend can route the
    visitor (sign up vs sign in vs accept). Reveals nothing about
    invalid/expired tokens beyond the status."""

    permission_classes = [permissions.AllowAny]
    throttle_classes = [InvitePreviewThrottle]

    def get(self, request):
        token = request.query_params.get("token") or ""
        invalid = {"valid": False, "status": "invalid"}
        if not token:
            return Response(invalid, status=status.HTTP_200_OK)

        token_hash = hashlib.sha256(token.encode()).hexdigest()
        invite = TeamInvite.objects.filter(token_hash=token_hash).first()
        if invite is None or invite.status != "pending":
            return Response(invalid, status=status.HTTP_200_OK)
        if invite.expires_at <= timezone.now():
            return Response({"valid": False, "status": "expired"}, status=status.HTTP_200_OK)
        if invite.team is None or invite.team.is_deleted:
            return Response(invalid, status=status.HTTP_200_OK)

        is_guest_invite = invite.member_role == GUEST
        # A guest invite whose project has since been deleted grants
        # nothing (`accept_invite` refuses it), so don't offer it.
        if is_guest_invite and (invite.project is None or invite.project.is_deleted):
            return Response(invalid, status=status.HTTP_200_OK)

        account_exists = (
            CustomUser.objects.with_email(invite.invited_email).filter(is_deleted=False).exists()
        )
        # `team_name` is what the visitor is told they're joining, so for
        # a guest it names the PROJECT. This endpoint is unauthenticated
        # — anyone holding the token reads it — and a guest's token must
        # not disclose the name of the wider workspace they are being
        # kept out of.
        return Response(
            {
                "valid": True,
                "status": "account_exists" if account_exists else "no_account",
                "team_name": (
                    invite.project.project_name if is_guest_invite else invite.team.team_name
                ),
                "invited_email": invite.invited_email,
                "is_guest": is_guest_invite,
            },
            status=status.HTTP_200_OK,
        )


class InviteAcceptView(AuthenticatedAPIView):
    """Authenticated: consume an invite for the current user. The user's
    email must match the invited address — enforced in accept_invite, so
    a forwarded link can't pull a different account into the team."""

    def post(self, request):
        token = request.data.get("token") or ""
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        invite = TeamInvite.objects.filter(token_hash=token_hash).first()
        if invite is None:
            return Response({"detail": "invalid"}, status=status.HTTP_400_BAD_REQUEST)
        # Read before consuming: `accept_invite` flips the row, and the
        # guest branch needs the project to tell the client where to land
        # (a guest has no team surface to land on).
        was_guest = invite.member_role == GUEST
        project_id = invite.project_id
        try:
            team = accept_invite(invite, request.user, announce=not announced_by_sockets(request))
        except InviteAcceptError as exc:
            return Response({"detail": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        record_security_event(
            SecurityAction.INVITE_ACCEPTED,
            request=request,
            team_id=team.team_id,
            target_type="invite",
            target_id=invite.pk,
            target_label=invite.invited_email,
            metadata={
                "role": invite.member_role,
                "project_id": project_id if was_guest else None,
                "invited_by": str(invite.invited_by_id) if invite.invited_by_id else None,
            },
        )
        return Response(
            {
                "team_id": str(team.team_id),
                "team_name": team.team_name,
                "is_guest": was_guest,
                "project_id": project_id if was_guest else None,
            },
            status=status.HTTP_200_OK,
        )


class GetMyTeamsView(AuthenticatedAPIView):
    """Every team the CALLER belongs to, each with its full member roster.

    `user_id` used to be read from the query string and used verbatim, so
    any authenticated user could pass someone else's id and receive that
    person's teams — plus the username, email, avatar and status of every
    member of each. The parameter is still accepted (the client and the
    sockets heartbeat both send it) but it is now only checked for
    agreement with the token; the query itself keys on `request.user`.
    """

    def get(self, request):
        user_id = str(request.user.id)

        # A client that names a different user is either confused or
        # probing; say so rather than silently serving the right data.
        claimed = request.GET.get("user_id")
        if claimed and str(claimed) != user_id:
            return Response(
                {"error": "Only the data owner can request."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Heartbeat hot path — cache for 60s. Invalidated by
        # cache_invalidation.py signals on TeamMembers / CustomUser writes.
        # Keyed on the AUTHENTICATED id: keying on the parameter would let
        # one user's roster payload be served to another from cache even
        # after the query below was fixed.
        cache_key = f"team:my_teams:{user_id}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached, status=status.HTTP_200_OK)

        # Single round trip: fetch the user's teams in one query, then fetch
        # all members for those teams in a second query, then group by team
        # in Python. Replaces a 1+N pattern (1 query for teams, N queries for
        # members) — called on every Flask heartbeat per user, so the savings
        # compound across the running fleet.
        raw_my_teams = list(
            TeamMembers.objects.filter(
                attendee=user_id, is_deleted=False, team__is_deleted=False
            ).values_list(
                "team__team_id",
                "team__team_name",
                "team__team_email",
                "team__owner",
                "team__profile_image_file_name",
                "team__ts_created_at",
            )
        )

        # A team you OWN, even without a membership row. `TeamMaster.owner`
        # is the source of truth for ownership and the row is optional (see
        # `services/member_roles`), so an owner who has none was reaching
        # the loops below and being classified as a GUEST in their own
        # team: narrowed roster, member-only controls hidden, and an
        # "Owner" chip on the team profile that belonged to the other side
        # of a share. Whatever else follows, a team you own is yours.
        owned_team_ids = set()
        member_team_ids = {row[0] for row in raw_my_teams}
        for row in TeamMaster.objects.filter(owner=user_id, is_deleted=False).values_list(
            "team_id",
            "team_name",
            "team_email",
            "owner",
            "profile_image_file_name",
            "ts_created_at",
        ):
            owned_team_ids.add(row[0])
            if row[0] not in member_team_ids:
                raw_my_teams.append(row)

        # A guest has no TeamMembers row anywhere — that absence is the
        # model — so the query above returns nothing and the client has
        # no team to boot into. Add the SHELL of each team they hold a
        # project in. They get the team's id and name because the UI
        # needs somewhere to render the project; they do not get its
        # roster (see the member filter below).
        guest_team_ids = set()
        for row in (
            ProjectMembers.objects.filter(attendee=user_id, team__is_deleted=False)
            .exclude(team_id__in=member_team_ids | owned_team_ids)
            .values_list(
                "team__team_id",
                "team__team_name",
                "team__team_email",
                "team__owner",
                "team__profile_image_file_name",
                "team__ts_created_at",
            )
            .distinct()
        ):
            if row[0] not in guest_team_ids:
                guest_team_ids.add(row[0])
                raw_my_teams.append(row)

        # Same problem one step further out: cross-team sharing can admit
        # someone to a host team's CHANNEL or NOTE FOLDER, neither of
        # which leaves a `ProjectMembers` row, so the loop above misses
        # them entirely and the object sits in a team the client cannot
        # name or switch into. These shells are as narrow as the guest
        # ones — the roster filter below covers them too.
        external_only = host_team_ids_for_user(user_id) - {
            str(t) for t in guest_team_ids | member_team_ids | owned_team_ids
        }
        if external_only:
            for row in (
                TeamMaster.objects.filter(team_id__in=external_only, is_deleted=False)
                .exclude(team_id__in=member_team_ids | owned_team_ids)
                .values_list(
                    "team_id",
                    "team_name",
                    "team_email",
                    "owner",
                    "profile_image_file_name",
                    "ts_created_at",
                )
            ):
                guest_team_ids.add(row[0])
                raw_my_teams.append(row)

        team_ids = [row[0] for row in raw_my_teams]
        # The team list holds current members: removing a member or leaving is a soft delete.
        member_rows = (
            TeamMembers.objects.filter(
                team_id__in=team_ids, is_deleted=False, attendee__is_system_user=False
            )
            .select_related("attendee")
            .order_by("attendee__username", "attendee__id")
            .annotate(
                teamId=F("team"),
                teamName=F("team__team_name"),
                userId=F("attendee__id"),
                userName=F("attendee__username"),
                userEmail=F("attendee__email"),
                avatarImgPath=F("attendee__profile_image_file_name"),
                tsLastSeen=F("attendee__last_seen"),
                tsJoined=F("attendee__ts_created_at"),
                customStatus=F("attendee__custom_status"),
                # Absolute instant the custom status auto-clears (or null).
                # Visible to everyone so teammates read "back Tue 9am"; the
                # client masks the status once this passes. Serializes as an
                # ISO string the same way `tsLastSeen` does.
                customStatusExpiry=F("attendee__custom_status_expiry"),
                isOfflineForced=F("attendee__is_offline_forced"),
                role=F("attendee__role"),
                # Permission role (editor/viewer) — NOT `role` above,
                # which is the user's job title. The owner's row still
                # reads "viewer" here by design; the client overlays
                # "owner" using `teamOwnerId`. See services/member_roles.
                memberRole=F("member_role"),
                # Both zones travel: `currentLocation` is what the user
                # picked, `timezone` is what their browser reported. The
                # client shows the first and falls back to the second, so
                # it needs both to make that choice.
                currentLocation=F("attendee__current_location"),
                timezone=F("attendee__timezone"),
                # Drives the location opt-out below — not shipped to the
                # client, only read to decide whether the two zones above are.
                locationShared=F("attendee__location_shared"),
                aboutMe=F("attendee__about_me"),
                isSystemUser=F("attendee__is_system_user"),
            )
            .values(
                "teamId",
                "teamName",
                "userId",
                "userName",
                "userEmail",
                "avatarImgPath",
                "tsLastSeen",
                "tsJoined",
                "customStatus",
                "customStatusExpiry",
                "isOfflineForced",
                "role",
                "memberRole",
                "currentLocation",
                "timezone",
                "locationShared",
                "aboutMe",
                "isSystemUser",
            )
        )

        members_by_team = defaultdict(list)
        for member in member_rows:
            # Honour the owner's location opt-out, then drop the flag itself —
            # it's a server-side gate, not a field the client consumes.
            is_self = str(member["userId"]) == user_id
            location_shared = member.pop("locationShared")
            member["currentLocation"] = shown_location(
                member["currentLocation"], location_shared, is_self
            )
            member["timezone"] = shown_location(member["timezone"], location_shared, is_self)
            members_by_team[member["teamId"]].append(member)

        # In a team where the caller is a GUEST, the roster shrinks to
        # the people they actually share a project with. Applied after
        # grouping so a user who is a full member of team A and a guest
        # in team B gets the whole roster for A and the narrow one for B.
        # Union, not either/or: the same person can be a guest on a project AND
        # an external participant in a chat in the same host team, and each
        # source discloses a different slice. Read for all those teams at once.
        shell_visible = shell_visible_user_ids(guest_team_ids, user_id)
        for gid in guest_team_ids:
            visible = shell_visible[str(gid)]
            members_by_team[gid] = [
                m for m in members_by_team.get(gid, []) if str(m["userId"]) in visible
            ]

        my_teams = [
            {
                "teamId": team[0],
                "teamName": team[1],
                "teamEmail": team[2],
                "teamOwnerId": team[3],
                "teamImgPath": team[4],
                "teamMembers": members_by_team.get(team[0], []),
                "tsCreatedAt": team[5],
                # A shell, not a membership: the caller reaches this team
                # from outside, through a project or a cross-team share.
                # The client needs to know because the narrowed roster is
                # otherwise indistinguishable from a small team, and every
                # member-only affordance rendered here would offer an
                # action the server refuses.
                "isGuest": team[0] in guest_team_ids,
            }
            for team in raw_my_teams
        ]

        cache.set(cache_key, my_teams, timeout=60)
        return Response(my_teams, status=status.HTTP_200_OK)


def _external_people_rows(team_id, team_name, user_id) -> list:
    """Roster rows for the other teams' people this member works with.

    Shaped exactly like a member row, plus `isExternal` and the `home*`
    fields, so every client surface that renders a person keeps working
    without knowing this kind exists. `teamId` stays the team being asked
    about — it is the roster the row belongs to, which is how the client
    caches and reads it — and the person's real team travels beside it as
    `homeTeamId` / `homeTeamName` / `homeTeamImgPath`. Conflating the two
    is what a team badge on the avatar exists to prevent.

    `memberRole` is `guest`: there is no team membership row to read a
    role from, and `guest` is the value every role chip already renders as
    an external collaborator.
    """
    people = external_people_for_member(team_id, user_id)
    if not people:
        return []
    # Keyed by `str`, because `team_id` is a UUID column and the ids
    # beside it here are strings: a UUID and its own text form are not
    # equal keys, so the straight `dict(values_list(...))` looked up
    # nothing and every external avatar fell back to a letter while the
    # team NAME (looked up through a queryset filter, which does coerce)
    # rendered fine.
    icons = {
        str(tid): path
        for tid, path in TeamMaster.objects.filter(
            team_id__in={p["teamId"] for p in people.values()}
        ).values_list("team_id", "profile_image_file_name")
    }
    rows = []
    # These rows describe people from ANOTHER team, surfaced here only
    # because a cross-team share put them on an object with you: select only
    # the context that share needs.
    users = CustomUser.objects.filter(id__in=people.keys(), is_deleted=False).values(
        "id",
        "username",
        "email",
        "profile_image_file_name",
        "is_offline_forced",
        "role",
        "current_location",
        "timezone",
        "location_shared",
        "about_me",
        "custom_status",
        "custom_status_expiry",
        "ts_created_at",
    )
    for user in users:
        home = people[str(user["id"])]
        # These rows are always someone from ANOTHER team, so the reader is
        # never the owner — the opt-out simply blanks the zones when set.
        location_shared = user["location_shared"]
        rows.append(
            {
                "teamId": team_id,
                "teamName": team_name,
                "userId": user["id"],
                "userName": user["username"],
                "userEmail": user["email"],
                "avatarImgPath": user["profile_image_file_name"],
                "isOfflineForced": user["is_offline_forced"] or "",
                "role": user["role"] or "",
                "memberRole": GUEST,
                "currentLocation": shown_location(
                    user["current_location"], location_shared, is_self=False
                ),
                "timezone": shown_location(user["timezone"], location_shared, is_self=False),
                "aboutMe": user["about_me"] or "",
                "customStatus": user["custom_status"] or "",
                # Pass the instant through as-is (null when unset) — unlike the
                # string fields above it must stay a datetime/None so the client
                # can parse it; "" is not a valid instant.
                "customStatusExpiry": user["custom_status_expiry"],
                "tsLastSeen": "",
                "tsJoined": user["ts_created_at"],
                "isDeleted": False,
                "isExternal": True,
                "homeTeamId": home["teamId"],
                "homeTeamName": home["teamName"],
                "homeTeamImgPath": icons.get(home["teamId"]) or "",
            }
        )
    return rows


# A roster page. Opt-in: a request with no `cursor` and no `limit` returns the
# whole roster, exactly as before (MIP-805).
_ROSTER_PAGE_DEFAULT = 200
_ROSTER_PAGE_MAX = 500


def _encode_roster_cursor(username, user_id) -> str:
    """The last row returned, as an opaque position in the roster's order.

    The order is `(username, id)`. A username is not unique, so the id breaks
    the tie, as the query's own ORDER BY already does. Opaque so a client does
    not depend on its shape."""
    raw = json.dumps({"u": username, "i": str(user_id)})
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_roster_cursor(raw):
    """`(username, uuid string)`, or `None` for absent OR unreadable input: an
    unreadable cursor is the first page, never a 500 and never a page that
    silently starts somewhere else."""
    if not raw:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(str(raw).encode()))
        return str(data["u"]), str(uuid.UUID(str(data["i"])))
    except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError):
        return None


def _roster_page_size(request) -> int:
    try:
        wanted = int(request.GET.get("limit", _ROSTER_PAGE_DEFAULT))
    except (TypeError, ValueError):
        return _ROSTER_PAGE_DEFAULT
    return max(1, min(wanted, _ROSTER_PAGE_MAX))


def _deleted_account_ids(team_id) -> list[str]:
    """Ids of the ANONYMISED accounts that were members of this team (MIP-1820), sorted.

    Distinct from the membership tombstone `isDeleted` on a roster row (`membership.is_deleted OR
    attendee.is_deleted`): someone who merely LEFT the team has a live account and is never here.
    One that left and deleted the account afterwards still is: it is this team's history.

    What it reveals: only ids the caller can already read in this team's own messages (a sender,
    a mention's `userId`), and only that the account behind them is gone, which every one of those
    messages already shows ("Deleted user"). Never a global list (the query is keyed on the
    team), never a name or an e-mail (those are erased), never a left member. The membership row
    is the scope on purpose: deletion ends every membership (`delete_account`), it does not
    remove the row.

    A separate small query, not part of the roster's paged queryset: a full load hides deleted
    rows, and on a page they would take slots and break the cursor.
    """
    return sorted(
        str(pk)
        for pk in TeamMembers.objects.filter(
            team_id=team_id, attendee__is_deleted=True, attendee__is_system_user=False
        ).values_list("attendee_id", flat=True)
    )


class GetTeamMembersView(AuthenticatedAPIView):
    """The roster of one team: every member's name, EMAIL, avatar, job
    title, permission role, country and status.

    `request.user` was never consulted. The `user_id` parameter was
    required but only checked for presence, so naming any team id
    returned its entire roster to any authenticated user. It is still
    accepted for client compatibility and still unused — the gate is
    membership of `team_id`, which is the question that was missing.

    Members also get the other teams' people they share work with, marked
    `isExternal` and carrying their OWN team's id, name and icon. This is
    the client's only people directory: everything that renders a person
    — an avatar, an assignee cell, a member row, the profile modal —
    resolves through the roster it caches from here, so anyone missing
    renders as a blank circle with no name. Cross-team collaborators were
    missing, which is why they appeared as empty rows on both sides.

    They are people to RECOGNIZE, not people to hand things to. Every
    "add someone to this team/project/chat" picker filters `isExternal`
    out, because access across teams comes from a share and its
    participant roster, never from an internal add.
    """

    def get(self, request):
        team_id = request.GET.get("team_id")

        if not team_id:
            return Response(
                {"error": "team_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # The name every row carries. The browser sends it, but a session restored from the
        # refresh cookie has none to send: the roster went out with "" (or "undefined") and
        # the profile card showed no team. Only then is it read from the team (a query the
        # endpoint's pinned query budget does not pay for in the usual case).
        team_name = request.GET.get("team_name")
        if not team_name or team_name in ("undefined", "null"):
            team_name = (
                TeamMaster.objects.filter(team_id=team_id)
                .values_list("team_name", flat=True)
                .first()
            )
        # A guest is not a team member and never will be, so the plain
        # guard would 404 them out of their own project's people picker.
        # They get the roster narrowed to the projects they're in — or,
        # for a cross-team participant, to the shared objects they are in.
        guest_visible = None
        if not is_team_member(team_id, request.user.id):
            guest_visible = guest_visible_user_ids(
                team_id, request.user.id
            ) | external_visible_user_ids(team_id, request.user.id)
            if not guest_visible:
                return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        # Snapshot server time BEFORE the query. See utils/incremental.py.
        server_time = capture_server_time()
        since, force_full = check_since(request)

        qs = TeamMembers.objects.filter(Q(team_id=team_id, attendee__is_system_user=False))
        if guest_visible is not None:
            qs = qs.filter(attendee_id__in=guest_visible)
        if since is None:
            # Full load: hide soft-deleted memberships and users.
            qs = qs.filter(is_deleted=False, attendee__is_deleted=False)
        else:
            # Incremental: catch both membership-level changes (user
            # joined/left a team) and user-level changes (profile edits,
            # account soft-delete) since the last checkpoint.
            qs = qs.filter(Q(ts_updated_at__gt=since) | Q(attendee__ts_updated_at__gt=since))

        # Paging is opt-in: with neither `cursor` nor `limit` this is the whole
        # roster, as it has always been (MIP-805). The order is the one the
        # query always had, and the cursor filters in SQL on the same pair, so
        # it follows the database's own collation and not Python's.
        paged = "cursor" in request.GET or "limit" in request.GET
        position = _decode_roster_cursor(request.GET.get("cursor"))
        page_size = _roster_page_size(request)
        ordered = qs.select_related("attendee").order_by("attendee__username", "attendee__id")
        if position is not None:
            name, row_id = position
            ordered = ordered.filter(
                Q(attendee__username__gt=name) | Q(attendee__username=name, attendee__id__gt=row_id)
            )
        if paged:
            # One past the page, to know whether another follows without a COUNT.
            ordered = ordered[: page_size + 1]
        attendees = ordered.values(
            "is_deleted",
            "member_role",
            "attendee__id",
            "attendee__username",
            "attendee__email",
            "attendee__profile_image_file_name",
            "attendee__is_offline_forced",
            "attendee__role",
            "attendee__current_location",
            "attendee__timezone",
            "attendee__location_shared",
            "attendee__about_me",
            "attendee__custom_status",
            "attendee__custom_status_expiry",
            "attendee__ts_created_at",
            "attendee__is_system_user",
            "attendee__is_deleted",
        )

        attendees = list(attendees)
        has_more = paged and len(attendees) > page_size
        if has_more:
            attendees = attendees[:page_size]
        next_cursor = (
            _encode_roster_cursor(
                attendees[-1]["attendee__username"], attendees[-1]["attendee__id"]
            )
            if has_more
            else None
        )

        caller_id = request.user.id
        response_data = []
        for attendee in attendees:
            is_self = str(attendee["attendee__id"]) == str(caller_id)
            location_shared = attendee["attendee__location_shared"]
            response_data.append(
                {
                    "teamId": team_id,
                    "teamName": team_name,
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
                    # Permission role. Distinct from "role" above (job
                    # title). Owner's row reads "viewer"; the client
                    # overlays "owner" via teamOwnerId.
                    "memberRole": attendee["member_role"],
                    # Location rides to everyone unless the owner opted out;
                    # then it shows only on their own card. See shown_location.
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
                    # Instant the status auto-clears (or null). Kept a
                    # datetime/None, not "" — the client parses it.
                    "customStatusExpiry": attendee["attendee__custom_status_expiry"],
                    "tsLastSeen": "",
                    "tsJoined": attendee["attendee__ts_created_at"],
                    # Tombstone flag: client evicts when either the
                    # membership row OR the user account itself is
                    # soft-deleted. Only set on incremental responses.
                    "isDeleted": bool(attendee["is_deleted"] or attendee["attendee__is_deleted"]),
                }
            )

        # Same rule as the external people: on the LAST page only (an unpaged request is one
        # page). `None` = leave the key out of this page.
        deleted_user_ids = None
        if guest_visible is None:
            # The cross-team people are not part of the paged queryset, so they
            # ride on the LAST page only: on every page they would repeat, and
            # on none they would be lost. An unpaged request is one page, and it
            # is the last, so it gets them as it always did.
            if not has_more:
                response_data.extend(_external_people_rows(team_id, team_name, request.user.id))
                deleted_user_ids = _deleted_account_ids(team_id)
        else:
            # `guest_visible` is only set when the caller failed
            # `is_team_member`, so this branch IS the outside-caller case.
            # An outside caller is told nothing about the team's history of people.
            if not has_more:
                deleted_user_ids = []

        payload = {"members": response_data}
        if deleted_user_ids is not None:
            payload["deletedUserIds"] = deleted_user_ids
        body = build_delta_response(payload, server_time, force_full_reload=force_full)
        if paged:
            # Additive keys; absent on an unpaged request, which is unchanged.
            body["has_more"] = has_more
            body["next_cursor"] = next_cursor
        return Response(body, status=status.HTTP_200_OK)


class GetTeamMemberInfoView(AuthenticatedAPIView):
    """One member's profile within a team.

    Unlike `GetMyTeamsView`, `user_id` here is the member being looked
    UP, not the caller — a teammate asking about a teammate is the
    intended use. What was missing is any check that the caller belongs
    to the team at all, so this returned a named member's email to
    anyone who knew the two ids.
    """

    def get(self, request):
        team_id = request.GET.get("team_id")
        user_id = request.GET.get("user_id")

        if not user_id or not team_id:
            return Response(
                {"error": "team_id and user_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if res := require_team_member_or_response(request.user, team_id):
            return res

        # Per-message hot path — cache for 60s. Invalidated by signals when
        # CustomUser or TeamMembers rows change. The owner sees their own
        # location even with sharing off, so the cached body differs for a
        # self-view — key on it, or a self-view would populate the cache and
        # leak the location to every other caller for the next 60s.
        is_self = str(user_id) == str(request.user.id)
        cache_key = f"team:member_info:{team_id}:{user_id}:{int(is_self)}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached, status=status.HTTP_200_OK)

        member_info = (
            TeamMembers.objects.filter(Q(team=team_id, attendee=user_id))
            .select_related("attendee")
            .values(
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
                "attendee__custom_status_expiry",
                "attendee__is_system_user",
            )
        )

        if len(member_info) == 0:
            return Response(
                {"error": f"Not found the user (id={user_id})."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        elif len(member_info) > 1:
            return Response(
                {"error": f"Found duplicated users (id={user_id})."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        else:
            member_info = member_info[0]

        response_data = {
            "teamId": team_id,
            "teamName": member_info.get("team__team_name", None),
            "userId": member_info.get("attendee__id", None),
            "userName": member_info.get("attendee__username", None),
            "userEmail": member_info.get("attendee__email", None),
            "avatarImgPath": member_info.get("attendee__profile_image_file_name", None),
            "tsLastSeen": "",
            "tsJoined": "",
            "isOfflineForced": member_info.get("attendee__is_offline_forced", ""),
            "role": member_info.get("attendee__role", ""),
            "memberRole": member_info.get("member_role", "viewer"),
            "currentLocation": shown_location(
                member_info.get("attendee__current_location"),
                member_info.get("attendee__location_shared"),
                is_self,
            ),
            "timezone": shown_location(
                member_info.get("attendee__timezone"),
                member_info.get("attendee__location_shared"),
                is_self,
            ),
            "aboutMe": member_info.get("attendee__about_me") or "",
            "customStatus": member_info.get("attendee__custom_status", ""),
            # Instant the status auto-clears (or null); the client masks the
            # status once it passes. Cached with the rest of the row for 60s —
            # acceptable staleness, same as customStatus itself.
            "customStatusExpiry": member_info.get("attendee__custom_status_expiry", None),
            "isSystemUser": member_info.get("attendee__is_system_user", None),
        }

        cache.set(cache_key, response_data, timeout=60)
        return Response(response_data, status=status.HTTP_200_OK)


class TeamInviteListView(AuthenticatedAPIView):
    """GET /api/v2/team/invites/?team_id= — the invitations still waiting (MIP-1371).

    Owner or editor. Pending and not yet expired, newest first: an accepted, revoked or
    expired invite opens nothing, so listing it would bury the ones that do. The address is
    decrypted for the manager only, the one place an invite's email is shown after sending.
    """

    def get(self, request):
        try:
            team = TeamMaster.objects.get(
                team_id=request.query_params.get("team_id"), is_deleted=False
            )
        except (TeamMaster.DoesNotExist, DjangoValidationError, ValueError):
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
        if not can_manage(resolve_team_role(team, request.user.id)):
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
        rows = (
            TeamInvite.objects.filter(team=team, status="pending", expires_at__gt=timezone.now())
            .select_related("project", "invited_by")
            .order_by("-ts_created_at")
        )
        return Response(
            {
                "invites": [
                    {
                        "id": str(i.id),
                        "email": i.invited_email,
                        "memberRole": i.member_role,
                        "projectId": i.project_id,
                        "projectName": _invite_project_name(i, request.user.id),
                        "projectHidden": _invite_project_hidden(i, request.user.id),
                        "invitedBy": i.invited_by.username if i.invited_by_id else None,
                        "expiresAt": i.expires_at,
                        "createdAt": i.ts_created_at,
                    }
                    for i in rows
                ]
            },
            status=status.HTTP_200_OK,
        )


def _invite_project_name(invite, viewer_id):
    """The project's name for the invite list; a hidden one the viewer is not in is masked (MIP-1699).

    The mask is null, not a word: the client shows its own translated label (MIP-1949), keyed on
    `projectHidden`.
    """
    if not invite.project_id or project_hidden_from(invite.project, viewer_id):
        return None
    return invite.project.project_name


def _invite_project_hidden(invite, viewer_id):
    return bool(invite.project_id) and project_hidden_from(invite.project, viewer_id)


class TeamInviteRevokeView(AuthenticatedAPIView):
    """POST /api/v2/team/invite/revoke/ {team_id, invite_id} — cancel a pending invitation.

    The link in the email stops working at once (`accept_invite` refuses anything that is not
    `pending`). Owner or editor, or the person who sent that invite while still on the team. Revoking one that is not
    pending changes nothing and says so (409), and an unknown invite is the same 404 as a team
    the caller does not manage.
    """

    def post(self, request):
        team_id = request.data.get("team_id")
        invite_id = request.data.get("invite_id")
        not_found = Response({"error": "Invite not found."}, status=status.HTTP_404_NOT_FOUND)
        if not team_id or not invite_id:
            return Response(
                {"error": "team_id and invite_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            team = TeamMaster.objects.get(team_id=team_id, is_deleted=False)
            invite = TeamInvite.objects.filter(id=invite_id, team=team).first()
        except (TeamMaster.DoesNotExist, DjangoValidationError, ValueError):
            return not_found
        if invite is None:
            return not_found
        manager = can_manage(resolve_team_role(team, request.user.id))
        # The sender's say lasts as long as their membership (MIP-2845).
        sender = str(invite.invited_by_id) == str(request.user.id) and is_team_member(
            team.team_id, request.user.id
        )
        if not (manager or sender):
            return not_found
        if invite.status != "pending":
            return Response(
                {"error": f"This invite is already {invite.status}."},
                status=status.HTTP_409_CONFLICT,
            )
        invite.status = "revoked"
        invite.save(update_fields=["status", "ts_updated_at"])
        record_security_event(
            SecurityAction.INVITE_REVOKED,
            request=request,
            team_id=team.team_id,
            target_type="invite",
            target_id=str(invite.id),
            target_label=invite.invited_email,
            metadata={"role": invite.member_role},
        )
        return Response({"id": str(invite.id), "status": "revoked"}, status=status.HTTP_200_OK)


class RemoveTeamMemberView(AuthenticatedAPIView):
    """POST /api/v2/team/member/remove/ — an owner or editor removes ANOTHER member (MIP-1371).

    Body: `team_id`, `user_id`, and optionally `unassign_open_tasks` (bool, default false).
    `GET` with the same `team_id` / `user_id` returns what the confirm dialog names:
    how many open tasks and milestones the person holds.

    Who may remove whom is `can_remove_member`: the owner anyone but themselves; an editor
    viewers only (a guest has no team row, so a guest is removed from their project). Nobody
    removes themselves here, since leaving is its own action and the owner cannot leave.
    The cascade is the one Leave runs (`remove_team_member`: projects, chats, folder
    permissions, cross-team shares, team API keys, seat count), plus `member_removal`
    (open work, pending requests, search ACL). One error for "no such team", "not a member"
    and "not a manager", so a member learns nothing about people they may not remove.
    """

    @staticmethod
    def _resolve(request, team_id, user_id):
        """(team, target row, error response). The error is None when removal is allowed."""
        not_found = Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
        if not team_id or not user_id:
            return (
                None,
                None,
                Response(
                    {"error": "team_id and user_id are required."},
                    status=status.HTTP_400_BAD_REQUEST,
                ),
            )
        try:
            team = TeamMaster.objects.get(team_id=team_id, is_deleted=False)
        except (TeamMaster.DoesNotExist, DjangoValidationError, ValueError):
            return None, None, not_found
        # `resolve_team_role` reads only live rows, so a non-member (or a removed one) is a
        # viewer here and gets the same answer as a team that does not exist.
        actor_role = resolve_team_role(team, request.user.id)
        if not can_manage(actor_role):
            return None, None, not_found
        if str(user_id) == str(request.user.id):
            return (
                None,
                None,
                Response(
                    {"error": "Use Leave to remove yourself."},
                    status=status.HTTP_400_BAD_REQUEST,
                ),
            )
        row = TeamMembers.objects.filter(
            team_id=team.team_id, attendee_id=user_id, is_deleted=False
        ).first()
        if row is None:
            return (
                None,
                None,
                Response(
                    {"error": "That user is not a member of this team."},
                    status=status.HTTP_404_NOT_FOUND,
                ),
            )
        target_role = resolve_team_role(team, user_id, row.member_role)
        if target_role == OWNER:
            return (
                None,
                None,
                Response(
                    {"error": "The team owner cannot be removed. Transfer ownership first."},
                    status=status.HTTP_400_BAD_REQUEST,
                ),
            )
        if not can_remove_member(actor_role, target_role):
            return (
                None,
                None,
                Response(
                    {"error": "Only the team owner can remove an editor."},
                    status=status.HTTP_403_FORBIDDEN,
                ),
            )
        return team, row, None

    def get(self, request):
        team, row, error = self._resolve(
            request, request.query_params.get("team_id"), request.query_params.get("user_id")
        )
        if error is not None:
            return error
        return Response(
            {
                "userId": str(row.attendee_id),
                "openWork": count_open_work(team.team_id, row.attendee_id),
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        team_id = request.data.get("team_id")
        user_id = request.data.get("user_id")
        team, row, error = self._resolve(request, team_id, user_id)
        if error is not None:
            return error
        unassign = request.data.get("unassign_open_tasks") is True
        removed_role = row.member_role
        lost_projects, lost_channels = memberships_in_team(team.team_id, user_id)
        try:
            with transaction.atomic():
                remove_team_member(team.team_id, user_id)
                unassigned = clean_up_after_removal(team.team_id, user_id, unassign=unassign)
                # After commit, and in the transaction so a rollback never pushes: their open
                # browser leaves the team's rooms now, not when it reconnects.
                push_membership_removed(
                    user_id=user_id,
                    team_id=team.team_id,
                    scope="team",
                    project_ids=lost_projects,
                    channels=memberships_ended(lost_channels, user_id),
                )
                huddles.after_access_lost([user_id])
                record_security_event(
                    SecurityAction.MEMBER_REMOVED,
                    request=request,
                    team_id=team.team_id,
                    target_type="user",
                    target_id=user_id,
                    target_label=user_label(user_id),
                    metadata={
                        "via": "removed",
                        "scope": "team",
                        "role": removed_role,
                        "unassigned": unassigned,
                    },
                )
        except TeamBillingCancelFailed:
            return _billing_cancel_refused()
        return Response(
            {"teamId": str(team.team_id), "userId": str(user_id), "unassigned": unassigned},
            status=status.HTTP_200_OK,
        )


class TeamMemberRoleView(AuthenticatedAPIView):
    """Set another member's permission role within a team.

    Owner or editor may call it (an editor can promote a viewer, which is
    the whole point — role management must not funnel back through one
    person). Two invariants make it impossible to corrupt ownership:

      * the target must not be the owner. Ownership lives in
        `TeamMaster.owner`, not in this column, so "changing the owner's
        role" is meaningless here — demoting an owner is a transfer.
      * the new role must be assignable (editor/viewer). Minting an
        owner is a transfer too, and goes through `TeamMasterView.put`.

    The `TeamMembers` post_save receiver in `signals/cache_invalidation`
    clears `team:my_teams:{attendee}` and `team:member_info:{team}:{attendee}`,
    so the write self-invalidates both cached payloads that carry
    `memberRole`.
    """

    def put(self, request):
        team_id = request.data.get("team_id")
        user_id = request.data.get("user_id")
        member_role = request.data.get("member_role")

        if not team_id or not user_id or not member_role:
            return Response(
                {"error": "team_id, user_id and member_role are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            team = TeamMaster.objects.get(team_id=team_id)
        except (TeamMaster.DoesNotExist, DjangoValidationError, ValueError):
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

        if not can_manage(resolve_team_role(team, request.user.id)):
            return Response(
                {"error": "Only the team owner or an editor can change member roles."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not is_assignable(member_role):
            return Response(
                {"error": f"member_role must be one of {list(ASSIGNABLE_ROLES)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if team.owner_id is not None and str(team.owner_id) == str(user_id):
            return Response(
                {"error": "The team owner's role cannot be changed. Transfer ownership instead."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        row = TeamMembers.objects.filter(
            team_id=team_id, attendee_id=user_id, is_deleted=False
        ).first()
        if row is None:
            return Response(
                {"error": "That user is not a member of this team."},
                status=status.HTTP_404_NOT_FOUND,
            )

        previous_role = row.member_role
        row.member_role = member_role
        row.save(update_fields=["member_role", "ts_updated_at"])
        if previous_role != member_role:
            from origin.services import group_links

            group_links.creator_rights_changed(team.team_id, user_id)
            webhook_reach.pause_if_not_managing(team.team_id, user_id)
            record_security_event(
                SecurityAction.ROLE_CHANGED,
                request=request,
                team_id=team.team_id,
                target_type="user",
                target_id=user_id,
                target_label=user_label(user_id),
                metadata={"scope": "team", "from": previous_role, "to": member_role},
            )

        return Response(
            {"userId": str(user_id), "memberRole": member_role},
            status=status.HTTP_200_OK,
        )
