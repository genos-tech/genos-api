"""Break-glass team-ownership recovery.

Four endpoints under `/api/v2/team/ownership-claim/`: file, approve,
reject, finalize. The policy — who may claim, how long the owner has, the
rejection cooldown — lives in `origin/services/ownership_claim.py`; read
its module docstring first, especially the note on why this is a request
with a deadline rather than an inactivity check.
"""

import logging

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from origin.models.common.inbox_models import InboxItems
from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.serializers.common.inbox_serializers import sender_keys
from origin.services import change_feed, notice_titles
from origin.services.member_roles import EDITOR, resolve_team_role
from origin.services.ownership_claim import (
    CLAIM_RESPONSE_DAYS,
    ITEM_TYPE_OWNERSHIP_CLAIM,
    claim_body,
    claim_deadline,
    claim_deadline_of,
    claim_optionals,
    cooldown_until,
    is_eligible_claimant,
    pending_claim_for_team,
)
from origin.services.security_events import record_security_event, user_label
from origin.services.team_membership import keep_outgoing_owner
from origin.views.common.base_auth_api_view import AuthenticatedAPIView

logger = logging.getLogger(__name__)


def _team_or_none(team_id):
    return TeamMaster.objects.filter(team_id=team_id).first()


def _notify(recipient_id, title, team_id, item) -> None:
    """The push and the email about an Inbox item of this flow. `team_id` is the team whose
    ownership it is about, which the icon badge is counted for."""
    from origin.services.webpush_dispatch import inbox_item_path, schedule_push_to_user

    schedule_push_to_user(
        recipient_id=recipient_id,
        category="inbox",
        title=title,
        url=inbox_item_path(item),
        team_id=team_id,
        tag=f"inbox:{item.item_id}",
    )


def _tell(recipient_id, title, team, event) -> None:
    """File what became of the ownership in the person's Inbox, and push it. Without the item an
    open Genos shows nothing: a window in use gets no push (MIP-4158). From Genos, not from a
    person, so the card says these words. `event` is what happened, in `item_optionals`."""
    if not recipient_id:
        return
    item = InboxItems.objects.create(
        team=team,
        sender=None,
        receiver_id=recipient_id,
        item_type=0,
        item_body={"title": str(title), "text": ""},
        item_optionals={"kind": "ownership", "event": event},
        request_status="",
    )
    _notify(recipient_id, title, team.team_id, item)


class TeamOwnershipClaimRequestView(AuthenticatedAPIView):
    """POST — an active team editor asks the current owner for ownership.

    Creates the inbox item the owner can approve or reject. Nothing moves
    yet; see `TeamOwnershipClaimFinalizeView` for what happens if they do
    neither.
    """

    def post(self, request):
        team_id = request.data.get("team_id")
        if not team_id:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        team = _team_or_none(team_id)
        if team is None:
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
        if team.owner_id is None:
            return Response(
                {"error": "This team has no owner to claim from."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if str(team.owner_id) == str(request.user.id):
            return Response(
                {"error": "You already own this team."}, status=status.HTTP_400_BAD_REQUEST
            )

        # MUST go through the resolver: `member_role` reads `viewer` for the
        # actual owner, so a direct column check is wrong in both directions.
        role = resolve_team_role(team, request.user.id)
        if not is_eligible_claimant(role):
            return Response(
                {
                    "error": (
                        "Only a team editor can claim ownership. Ask the owner, or an "
                        "editor, to make you an editor first."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        if pending_claim_for_team(team_id) is not None:
            return Response(
                {"error": "A claim on this team is already open."},
                status=status.HTTP_409_CONFLICT,
            )
        blocked_until = cooldown_until(team_id, request.user.id)
        if blocked_until is not None:
            return Response(
                {
                    "error": "A previous claim of yours was declined.",
                    "retryAfter": blocked_until.isoformat(),
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        deadline = claim_deadline()
        claimant_name = request.user.username or request.user.email or "A team editor"
        item = InboxItems.objects.create(
            team=team,
            sender=request.user,
            receiver_id=team.owner_id,
            item_type=ITEM_TYPE_OWNERSHIP_CLAIM,
            # Prose in `item_body`, machine-readable fields in
            # `item_optionals` — the split every other request type uses.
            # The owner's inbox renders the body; anything else is a blank
            # card, and a blank card here means being timed out by a
            # notice you were never shown.
            item_body=claim_body(
                claimant_name=claimant_name, team_name=team.team_name, deadline=deadline
            ),
            item_optionals=claim_optionals(
                team_name=team.team_name, owner_id=team.owner_id, deadline=deadline
            ),
            request_status="pending",
        )
        logger.info(
            "[ownership-claim] filed team=%s claimant=%s owner=%s deadline=%s",
            team_id,
            request.user.id,
            team.owner_id,
            deadline.isoformat(),
        )
        _notify(
            team.owner_id,
            notice_titles.say(
                "ownership_asked",
                actor=request.user.username or notice_titles.say("team_editor"),
                team=team.team_name,
            ),
            team.team_id,
            item,
        )
        return Response(
            {
                "itemId": item.item_id,
                "deadline": deadline.isoformat(),
                "responseDays": CLAIM_RESPONSE_DAYS,
            },
            status=status.HTTP_201_CREATED,
        )


class TeamOwnershipClaimStatusView(AuthenticatedAPIView):
    """GET ?team_id= — the open claim on this team, from the caller's side.

    WHY THIS EXISTS. The claim rides on `InboxItems`, and the inbox GET is
    filtered to `receiver` — which is the OWNER. The claimant is the
    `sender`, so their own claim never appears in their inbox and they
    would have nothing to finalize from. This is the claimant's only view
    of it.

    Visible to any member: an ownership claim is not a private matter, and
    the team is told about it on finalize anyway.
    """

    def get(self, request):
        team_id = request.GET.get("team_id")
        if not team_id:
            return Response({"error": "team_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        team = _team_or_none(team_id)
        if team is None:
            return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
        # Membership must be checked EXPLICITLY. `resolve_team_role`
        # returns `viewer` for someone with no member row at all, so a
        # `role is not None` test would hand this team's claim state to
        # any authenticated stranger who guessed the id. The other three
        # endpoints only escape that by being editor-only.
        is_member = (
            str(team.owner_id) == str(request.user.id)
            or TeamMembers.objects.filter(
                team_id=team_id, attendee_id=request.user.id, is_deleted=False
            ).exists()
        )
        if not is_member:
            return Response(
                {"error": "You are not a member of this team."}, status=status.HTTP_403_FORBIDDEN
            )
        role = resolve_team_role(team, request.user.id)

        item = pending_claim_for_team(team_id)
        if item is None:
            blocked_until = cooldown_until(team_id, request.user.id)
            return Response(
                {
                    "claim": None,
                    # What the caller may do next, so the client doesn't
                    # re-derive eligibility rules that live here.
                    "canRequest": is_eligible_claimant(role) and blocked_until is None,
                    "retryAfter": blocked_until.isoformat() if blocked_until else None,
                    "responseDays": CLAIM_RESPONSE_DAYS,
                },
                status=status.HTTP_200_OK,
            )

        deadline = claim_deadline_of(item)
        is_mine = str(item.sender_id) == str(request.user.id)
        claim = {
            "itemId": item.item_id,
            "deadline": deadline.isoformat() if deadline else None,
            "status": item.request_status,
            "isMine": is_mine,
            "claimantId": str(item.sender_id) if item.sender_id else None,
            # Advisory only — `finalize` re-checks all of it under a
            # row lock. Never treat this as the authorisation.
            "canFinalize": bool(is_mine and deadline is not None and timezone.now() >= deadline),
        }
        if is_mine:
            # The card, for the sockets service to relay live to the
            # owner. Returned ONLY to the claimant, and built here rather
            # than accepted from the client: the relay must not become a
            # way to push arbitrary inbox content at another user.
            #
            # Needed because this flow files over HTTP while request
            # types 1-4 file through the sockets service, which pushes
            # the new row as it creates it. Without this the owner sees
            # nothing until a full page reload — and their silence is
            # what authorises the takeover.
            claim["notice"] = {
                "receiver": str(item.receiver_id) if item.receiver_id else None,
                "data": {
                    "itemId": item.item_id,
                    "itemBody": item.item_body,
                    "itemType": item.item_type,
                    "isRead": item.is_read,
                    "requestStatus": item.request_status,
                    "tsSent": item.ts_created_at.isoformat(),
                    **sender_keys(item),
                    "itemOptionals": item.item_optionals,
                },
            }
        return Response(
            {
                "claim": claim,
                "canRequest": False,
                "retryAfter": None,
                "responseDays": CLAIM_RESPONSE_DAYS,
            },
            status=status.HTTP_200_OK,
        )


class TeamOwnershipClaimRespondView(AuthenticatedAPIView):
    """POST — the CURRENT OWNER approves or rejects an open claim.

    Approving is just an owner-initiated transfer with extra steps, so it
    takes effect immediately. Rejecting closes the claim and starts the
    claimant's cooldown.
    """

    def post(self, request):
        item_id = request.data.get("item_id")
        decision = (request.data.get("decision") or "").strip().lower()
        if not item_id or decision not in ("approve", "reject"):
            return Response(
                {"error": "item_id and decision ('approve' | 'reject') are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            item = (
                InboxItems.objects.select_for_update()
                .filter(
                    item_id=item_id,
                    item_type=ITEM_TYPE_OWNERSHIP_CLAIM,
                    request_status="pending",
                    is_deleted=False,
                )
                .first()
            )
            if item is None:
                return Response(
                    {"error": "No open claim with that id."}, status=status.HTTP_404_NOT_FOUND
                )
            team = TeamMaster.objects.select_for_update().filter(team_id=item.team_id).first()
            if team is None:
                return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)
            # Only the person the claim is against may answer it, and only
            # while they are still the owner.
            if str(team.owner_id) != str(request.user.id):
                return Response(
                    {"error": "Only the current team owner can respond to a claim."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            if decision == "reject":
                item.request_status = "rejected"
                item.is_read = True  # answered: nothing left to see (MIP-3439)
                item.save(update_fields=["request_status", "is_read", "ts_updated_at"])
                logger.info(
                    "[ownership-claim] rejected team=%s claimant=%s by owner=%s",
                    team.team_id,
                    item.sender_id,
                    request.user.id,
                )
                told, event = (
                    notice_titles.say("ownership_declined", team=team.team_name),
                    "declined",
                )
            else:
                claimant_id = item.sender_id
                told, event = notice_titles.say("ownership_given", team=team.team_name), "granted"
                _transfer(
                    team, claimant_id, previous_owner_id=request.user.id, via="claim_approved"
                )
                item.request_status = "approved"
                item.is_read = True  # answered: nothing left to see (MIP-3439)
                item.save(update_fields=["request_status", "is_read", "ts_updated_at"])
                logger.info(
                    "[ownership-claim] approved team=%s new_owner=%s by owner=%s",
                    team.team_id,
                    claimant_id,
                    request.user.id,
                )
            _tell(item.sender_id, told, team, event)

        return Response({"status": item.request_status}, status=status.HTTP_200_OK)


class TeamOwnershipClaimFinalizeView(AuthenticatedAPIView):
    """POST — the claimant takes ownership after the owner's silence.

    The only step that moves ownership without the owner's consent, so
    every guard is re-evaluated here under a row lock rather than trusted
    from when the claim was filed.
    """

    def post(self, request):
        item_id = request.data.get("item_id")
        if not item_id:
            return Response({"error": "item_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            item = (
                InboxItems.objects.select_for_update()
                .filter(
                    item_id=item_id,
                    item_type=ITEM_TYPE_OWNERSHIP_CLAIM,
                    request_status="pending",
                    is_deleted=False,
                )
                .first()
            )
            if item is None:
                return Response(
                    {"error": "No open claim with that id."}, status=status.HTTP_404_NOT_FOUND
                )
            if str(item.sender_id) != str(request.user.id):
                return Response(
                    {"error": "Only the claimant can finalize their own claim."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            deadline = claim_deadline_of(item)
            if deadline is None or timezone.now() < deadline:
                return Response(
                    {
                        "error": "The owner still has time to respond.",
                        "deadline": deadline.isoformat() if deadline else None,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            team = TeamMaster.objects.select_for_update().filter(team_id=item.team_id).first()
            if team is None:
                return Response({"error": "Team not found."}, status=status.HTTP_404_NOT_FOUND)

            # THE RACE THIS CLOSES: the owner transfers to someone else
            # normally while this claim sits pending. Finalizing on the
            # recorded owner would then take the team from the new owner,
            # who never had a claim filed against them.
            # Who it was filed against is the row's RECEIVER, which the server sets when a
            # claim is filed. `owner_id_at_request` in `item_optionals` only mirrors it, and
            # is whatever a planted row says (MIP-1029): a claim addressed to anyone but the
            # current owner is not a claim on this owner.
            if item.receiver_id is None or str(team.owner_id) != str(item.receiver_id):
                item.request_status = "rejected"
                item.is_read = True  # answered: nothing left to see (MIP-3439)
                item.save(update_fields=["request_status", "is_read", "ts_updated_at"])
                return Response(
                    {
                        "error": (
                            "Ownership changed since this claim was filed. File a new one "
                            "if it is still needed."
                        )
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            # Re-checked, not trusted from filing time: the claimant may have
            # been demoted or removed in the meantime.
            if not is_eligible_claimant(resolve_team_role(team, request.user.id)):
                return Response(
                    {"error": "Only a team editor can take ownership."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            previous_owner_id = team.owner_id
            _transfer(
                team, request.user.id, previous_owner_id=previous_owner_id, via="claim_unanswered"
            )
            item.request_status = "approved"
            item.is_read = True  # answered: nothing left to see (MIP-3439)
            item.save(update_fields=["request_status", "is_read", "ts_updated_at"])
            member_ids = list(
                TeamMembers.objects.filter(team_id=team.team_id, is_deleted=False)
                .exclude(attendee_id=request.user.id)
                .values_list("attendee_id", flat=True)
            )
            # Everyone hears about it. A silent ownership change is what would
            # make this feature a liability rather than a safety net.
            for member_id in member_ids:
                _tell(
                    member_id,
                    notice_titles.say("ownership_taken", team=team.team_name),
                    team,
                    "transferred",
                )

        logger.warning(
            "[ownership-claim] FINALIZED without owner response team=%s new_owner=%s "
            "previous_owner=%s",
            item.team_id,
            request.user.id,
            previous_owner_id,
        )
        return Response({"status": "approved"}, status=status.HTTP_200_OK)


def _transfer(team, new_owner_id, *, previous_owner_id, via):
    """Move ownership, and leave the displaced owner able to act.

    The displaced owner stays a member (`keep_outgoing_owner`), written first so the promotion
    below reaches a row that was only just written.

    A plain transfer would leave them on whatever `member_role` their row
    holds — usually `viewer`, since the owner's role lives in the FK and
    the column keeps its default. That is tolerable when they chose to
    transfer, but for a claim they did not answer it would strip them of
    any way to respond, including filing a claim of their own to undo
    this. Promoting them to editor keeps the recovery path symmetric.
    """
    team.owner_id = new_owner_id
    team.save(update_fields=["owner", "ts_updated_at"])
    if previous_owner_id is not None:
        keep_outgoing_owner(team.team_id, previous_owner_id)
        TeamMembers.objects.filter(
            team_id=team.team_id, attendee_id=previous_owner_id, is_deleted=False
        ).update(member_role=EDITOR)
        # A queryset update fires no receiver (MIP-970); a role can change what
        # the person may see in team folders.
        change_feed.bump_team(team.team_id)
    record_security_event(
        SecurityAction.OWNER_TRANSFERRED,
        team_id=team.team_id,
        target_type="team",
        target_id=team.team_id,
        target_label=team.team_name,
        metadata={
            "from_user_id": str(previous_owner_id),
            "to_user_id": str(new_owner_id),
            "to_user": user_label(new_owner_id),
            "via": via,
        },
    )
