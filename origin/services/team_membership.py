"""Team-membership helpers shared across the join / invite flows.

`join_team` is the one place a person becomes a team member (MIP-1732): it reactivates a
soft-deleted `TeamMembers` row or creates one, then puts the person into the team's default
chats, in the caller's transaction. The direct join, the approved join request and the accepted
invite all go through it, so everything attached to "a person joined" is written once.
`accept_invite` validates and consumes a `TeamInvite` and is the single source of truth for both
the accept endpoint and the invite-signup path.
"""

import logging
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.services import chat_drafts
from origin.services.member_roles import VIEWER
from origin.services.team_default_chats import join_default_chats

logger = logging.getLogger(__name__)


class InviteAcceptError(Exception):
    """Raised when a TeamInvite cannot be consumed.

    `code` is a stable string the API surfaces to the client:
    `invalid` | `expired` | `email_mismatch` | `team_unavailable`.
    """

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class TeamMembershipInvalid(Exception):
    """`join_team` was asked to create a row for a team or a person that does not exist.

    `errors` is the serializer's error body, which the join views answer with as a 400."""

    def __init__(self, errors):
        self.errors = errors
        super().__init__(errors)


@dataclass(frozen=True)
class JoinResult:
    """What `join_team` did. `member` is the live row. `joined`: the person JOINED (a new row,
    or a soft-deleted one brought back) rather than already being a member. `created`: the row
    is a new one (implies `joined`)."""

    member: TeamMembers
    joined: bool
    created: bool


def join_team(team_id, attendee_id, *, announce: bool = True) -> JoinResult:
    """Make `attendee_id` a live member of `team_id`: reactivate their soft-deleted row in place,
    or create one. A person who is already a member is left untouched (nothing is saved).

    A previously soft-deleted membership is reactivated rather than re-inserted so the
    (team, attendee) unique constraint isn't violated. Its join times are kept; its role is not:
    whoever returns starts as a Viewer, like a new member, and is made an Editor on purpose.
    A new row is validated by `TeamMembersSerializer` first and
    `TeamMembershipInvalid` is raised for a team or a person that does not exist, writing
    nothing. Validation is for new rows only: an existing row has already been through it.

    A real join also puts the person into the team's default chat and their department chats
    (MIP-1708, `join_default_chats`), best-effort and never failing the join. Row and chats are
    written in one transaction (a savepoint when the caller already holds one), so call this
    inside the transaction that must roll back with them. `announce=False` when the caller's own
    relay has already told the person's apps.

    What stays with the caller: who may join (each caller authorizes first), the security event
    (its `via` differs: `direct`, `self`, `join_request`, none for an invite), the guide notes
    and the response body.
    """
    with transaction.atomic():
        existing = TeamMembers.objects.filter(team_id=team_id, attendee_id=attendee_id).first()
        if existing is not None:
            if not existing.is_deleted:
                return JoinResult(existing, joined=False, created=False)
            existing.is_deleted = False
            existing.member_role = VIEWER
            existing.save(update_fields=["is_deleted", "member_role", "ts_updated_at"])
            member, created = existing, False
        else:
            from origin.serializers.common.team_serializers import TeamMembersSerializer

            serializer = TeamMembersSerializer(data={"team": team_id, "attendee": attendee_id})
            if not serializer.is_valid():
                raise TeamMembershipInvalid(serializer.errors)
            member, created = serializer.save(), True
        join_default_chats(team_id, attendee_id, announce=announce)
        from origin.services.direct_chat_membership import mark_chats_with_team_notes

        mark_chats_with_team_notes(team_id, attendee_id)
    return JoinResult(member, joined=True, created=created)


def add_team_member(team_id, attendee_id, *, announce: bool = True) -> bool:
    """`join_team`, answering only whether the person JOINED (a new row, or a soft-deleted one
    brought back): False when they were already a member."""
    return join_team(team_id, attendee_id, announce=announce).joined


def keep_outgoing_owner(team_id, user_id) -> None:
    """Keep the person ownership is moving away from as a member of the team (MIP-3479).

    An owner needs no `TeamMembers` row while the team's `owner` column names them, so one
    without a row gets it here (a soft-deleted one is brought back). A live row is left as it
    is. A deleted, deactivated or system account gets nothing. It is a join like any other
    (`join_team`): the default chats and the seat count follow. The `owner.transferred` event
    is its record. Call it inside the transaction that moves ownership.
    """
    from origin.models.common.user_models import CustomUser

    if CustomUser.objects.filter(
        pk=user_id, is_deleted=False, is_active=True, is_system_user=False
    ).exists():
        join_team(team_id, user_id)


def drop_in_team_access(team_id, attendee_id) -> None:
    """Give up the access the departing membership underwrote INSIDE the team.

    `TeamMembers` is not what most reads check. A project asks
    `ProjectMembers`, a channel asks `ChannelMember`, a team folder asks
    `NoteFolderPermission` — each keyed on the user and the object, none
    of them on the membership row. So a departure that stopped at the
    membership row left every one of those rows granting exactly what it
    granted before, and the project rows did worse than keep access:
    `GetMyTeamsView` synthesizes a GUEST SHELL for any team the caller
    holds a `ProjectMembers` row in, so the team someone just left
    reappeared in their switcher with its projects still open. Same rule
    as `drop_team_member_participation`, applied to the near side.

    Rows a cross-team grant wrote are left alone where the table records
    that provenance (`NoteFolderPermission.via_group_type`): those are
    underwritten by ANOTHER team's roster and are that grant's business,
    not this departure's. Channel and project rows carry no provenance
    column — one row serves native and granted access alike — so they
    go, and the guest team's managers can re-admit through
    `add_external_participants`, which is the path that wrote them.
    Erring toward revoking is deliberate: a row wrongly kept is silent
    access after leaving, a row wrongly dropped is a re-invite.
    """
    from origin.models.chat.unified_models import ChannelMember
    from origin.models.note.common_note_models import NoteFolderPermission
    from origin.models.project.prj_models import ProjectMembers

    # Scoped by the PROJECT's team rather than the row's denormalized
    # `team_id`, which is nullable. A hard delete because the table has no
    # `is_deleted` column, and the `post_delete` receiver on it soft-deletes
    # the matching PM `ChannelMember` row (`signals/pm_channel_signals.py`).
    ProjectMembers.objects.filter(project__team_id=team_id, attendee_id=attendee_id).delete()

    # Every channel of the team at once — GM, PM, DM, note chats. Soft,
    # because that is this table's convention, and the re-entry paths all
    # un-delete in place (`ChannelMembersView.post`, the DM reopen in
    # `channel_views`, the PM backfill receiver). A queryset update fires
    # no receiver, so the search ACL refresh is queued here by hand (the
    # project rows above queue theirs through `post_delete`).
    from origin.search_engine.acl_dirty import mark_channels_dirty
    from origin.services import direct_chat_membership

    # Except a direct chat with somebody they still share a live team with (MIP-3736).
    kept = direct_chat_membership.kept_on_leaving(team_id, attendee_id)
    left = ChannelMember.objects.filter(
        channel__team_id=team_id, user_id=attendee_id, is_deleted=False
    )
    mark_channels_dirty(left.values_list("channel_id", flat=True))
    left.exclude(channel_id__in=kept).update(is_deleted=True)
    # A direct chat of another team can hold notes of this one.
    direct_chat_membership.mark_chats_with_team_notes(team_id, attendee_id)
    # The roles written on the team's chat notes go too: the person is no longer on the team, so
    # not even a share the owner made to them is theirs to keep (MIP-1482).
    from origin.services.chat_note_access import revoke_team_roles

    revoke_team_roles(user_id=attendee_id, team_id=team_id)
    # And the drafts waiting in the team's chats (MIP-3525).
    chat_drafts.erase_for_team_member(attendee_id, team_id, keep=kept)
    # Likewise the roles on its task notes and on the notes of its Team Notes folders (MIP-1493).
    from origin.services.note_role_revoke import revoke_team_roles as revoke_team_note_roles

    revoke_team_note_roles(user_id=attendee_id, team_id=team_id)
    # No receiver sees that queryset update (MIP-970), and the departure
    # changes what the person sees in every collection of the team.
    from origin.services import change_feed

    change_feed.bump_team(team_id)

    # Keyed on the `team` column rather than the folder's, because that is
    # the column the read path resolves through (`load_my_folder_grants`
    # filters `team=`), so it is exactly the set of rows that can grant
    # anything in this team.
    NoteFolderPermission.objects.filter(team_id=team_id, user_id=attendee_id).exclude(
        via_group_type="external_grant"
    ).delete()

    # A Genos Skill's co-editor role is an Editor row on the skill's hidden note, which the two
    # revokes above do not reach (MIP-2043).
    from origin.services.skills import service as skills_service

    skills_service.drop_editor_rows(attendee_id, team_id)
    skills_service.end_sharing_for_leaver(attendee_id, team_id)

    # Group links (MIP-2939, decision E): their holds go, and so do their mention-group memberships
    # in this team, so being re-invited does not quietly give back private places. A no-op while
    # the links switch is off.
    from origin.services import group_links

    group_links.user_left_team(team_id, attendee_id)

    revoke_team_api_keys(team_id, attendee_id)

    from origin.services import webhook_reach

    webhook_reach.pause_if_not_managing(team_id, attendee_id)


def revoke_team_api_keys(team_id, user_id, *, by: str = "left_team") -> int:
    """Revoke every live key `user_id` holds that is bound to `team_id`.

    A team key acts on the team's behalf, so it was justified by the
    membership, and it should end with it. The public API re-checks
    membership per request too (`PublicApiView.resolve_team`), so a
    lapsed key is refused either way — this is what makes the departure
    show in the key list, as revoked, rather than leaving a live-looking
    key that would quietly start working again on a re-invite. Personal
    tokens are left alone: they span every team the person is in, and
    leaving one team is no reason to break their scripts for the rest.
    Each key writes its own security event, `by` saying who ended it. Returns how many were
    revoked.
    """
    from origin.models.common.api_key_models import ApiKey
    from origin.services.api_keys import revoke_api_key

    with transaction.atomic():
        keys = ApiKey.objects.filter(team_id=team_id, user_id=user_id, revoked_at__isnull=True)
        return sum(revoke_api_key(key, by=by) for key in keys)


class TeamBillingCancelFailed(Exception):
    """The team closed with its last member, but its Stripe subscription could not be cancelled.

    Raised inside `remove_team_member`'s transaction, so the departure is rolled back: closing the
    team and leaving it billing is the bug (MIP-2285); the retry is cheap and the person is at the
    screen. Callers answer 503 and the leave can be repeated."""


def _stop_billing_of_closed_team(team_id) -> None:
    """Cancel, at once, the subscriptions of a team that just closed; drop its plan to free.

    Same helpers and same fail-closed rule as account deletion (MIP-2254). No Stripe call for a
    team that never paid (no customer id) or when billing is off (a dev stack). Idempotent."""
    from origin.services import stripe_billing

    team = TeamMaster.objects.filter(team_id=team_id).first()
    if team is None or not team.stripe_customer_id or not stripe_billing.billing_enabled():
        return
    try:
        count = stripe_billing.cancel_subscriptions_now(team.stripe_customer_id)
    except stripe_billing.BillingError as exc:
        logger.warning(
            "team %s closed but its subscription was not cancelled", team_id, exc_info=True
        )
        raise TeamBillingCancelFailed from exc
    if count:
        logger.warning("cancelled %d subscription(s) of closed team %s", count, team_id)
    stripe_billing.end_team_plan_after_cancel(team)


def _hand_over_owned_groups(team_id, attendee_id) -> int:
    """Give each group chat of the team that `attendee_id` owns to its longest-standing remaining
    member on the team, or leave it ownerless (any host-side member then acts as owner): the rule
    account deletion applies (`deleted_account_channel_owners`). Returns how many were looked at."""
    from origin.models.chat.unified_models import Channel, ChannelKind
    from origin.services.deleted_account_channel_owners import reassign_owner_after_leave

    groups = list(
        Channel.objects.filter(
            team_id=team_id, owner_id=attendee_id, kind=ChannelKind.GM, is_deleted=False
        )
    )
    for channel in groups:
        reassign_owner_after_leave(channel, attendee_id)
    return len(groups)


def remove_team_member(team_id, attendee_id) -> int:
    """Soft-delete a membership row and strip the access it underwrote.

    Soft-delete keeps the row: an invite or an approved join request
    brings it back in place (`join_team`), rather than inserting a
    duplicate the unique constraint would refuse. The departed person
    cannot do that alone through `/team/join/` (MIP-2820).

    The cascade is the part that is easy to miss, and it runs in two
    directions. Outward, under cross-team sharing a team's roster is the
    authority on who may reach ANOTHER team's shared objects — the guest
    team's managers admit their own people, and nothing re-checks that at
    read time — so stopping at this row would leave someone who quit team
    B holding access to team A's project indefinitely. Inward, the team's
    own projects, channels and note folders each keep their own
    membership row, and those outlive the departure too; see
    `drop_in_team_access`. Returns the number of cross-team participation
    rows withdrawn.

    Deliberately a function call rather than a `post_save` signal on
    `TeamMembers`: a security cascade should be readable at the point the
    departure is written, not discovered later by grepping for receivers.
    """
    from origin.services.external_grants import (
        drop_team_member_participation,
        lock_team_shares,
        withdraw_requests_of_leaver,
    )

    with transaction.atomic():
        # Before any row is touched: the lock order in `services/external_grants`.
        lock_team_shares([team_id])
        # Their pending requests close too, for a leave as for a removal (MIP-2831): approving one
        # later would put them back into a group chat or give them a note grant. FIRST: an approval
        # holds its request's lock while it grants, so this waits for one in flight, and the rows
        # it wrote are dropped below.
        from origin.services.member_removal import withdraw_join_requests

        withdraw_join_requests(team_id, attendee_id)
        # And those in host teams, for what this team's shares are about to take back.
        withdraw_requests_of_leaver(team_id, attendee_id)
        member = TeamMembers.objects.filter(
            team_id=team_id, attendee_id=attendee_id, is_deleted=False
        ).first()
        if member is not None:
            member.is_deleted = True
            member.save(update_fields=["is_deleted", "ts_updated_at"])
        # An invite still pending from before must not bring them back (MIP-2830).
        revoke_pending_invites_to(team_id, attendee_id)
        # Nor does one they sent stay open once they are gone (MIP-2845).
        revoke_pending_invites_from(team_id, attendee_id)
        # What the person shared with the team stays with the team (Genos Skills, MIP-2043): their
        # team skills move to the team owner. A failure here must not keep the person on the team.
        try:
            from origin.services.skills import service as skills_service

            with transaction.atomic():
                skills_service.hand_over_team_skills(team_id, attendee_id)
        except Exception:  # noqa: BLE001
            logger.exception("skills: hand-over failed for user=%s team=%s", attendee_id, team_id)
        # Their projects pass to the team owner (MIP-2829): a kept owner FK let a removed owner
        # back into the project (and invite themselves in as its guest). Before
        # `drop_in_team_access`, so nothing is left without an owner who can act on it.
        # The same for what else they own in the team: their Team Notes folders (the creator
        # fallback no longer answers for a non-member) and their group chats (a kept
        # `Channel.owner` still received and approved the group's join requests). Each is
        # best-effort, like the skills above: the owner checks refuse a departed holder on their
        # own (`member_roles`, `scope_guards`, `acts_as_owner`), so a failed hand-over leaves an
        # owner FK nobody can use, never the person on the team.
        from origin.services.departed_owners import hand_over_owned_projects
        from origin.services.note_spaces import hand_over_team_folders_of_leaver

        for hand_over in (
            hand_over_owned_projects,
            hand_over_team_folders_of_leaver,
            _hand_over_owned_groups,
        ):
            try:
                with transaction.atomic():
                    hand_over(team_id, attendee_id)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "hand-over %s failed for user=%s team=%s",
                    hand_over.__name__,
                    attendee_id,
                    team_id,
                )
        drop_in_team_access(team_id, attendee_id)
        # The direct chats this leaves without a shared team, on either side (MIP-3736).
        from origin.services.direct_chat_membership import end_unshared

        end_unshared(attendee_id)
        withdrawn = drop_team_member_participation(team_id, attendee_id)
        # The last live member going closes the team; its data is purged by the cron (MIP-1958).
        from origin.services.team_purge import close_team_if_empty

        if close_team_if_empty(team_id):
            _stop_billing_of_closed_team(team_id)
        return withdrawn


def add_project_guest(team_id, project_id, attendee_id) -> None:
    """Un-delete-or-create the `ProjectMembers` row for a guest.

    Deliberately does NOT touch `TeamMembers`. That absence is the guest
    model — see `services/member_roles` — and writing a team row here
    would silently hand the guest the whole workspace.

    `ProjectMembers` has no `is_deleted` column (removal is a hard
    delete), so `update_or_create` is enough; the role is refreshed on a
    re-invite in case someone was previously a full member of the
    project and is being re-scoped down to a guest.
    """
    from origin.models.project.prj_models import ProjectMembers
    from origin.services.member_roles import GUEST

    ProjectMembers.objects.update_or_create(
        project_id=project_id,
        attendee_id=attendee_id,
        defaults={"team_id": team_id, "member_role": GUEST},
    )


def accept_invite(invite, user, *, announce: bool = True):
    """Validate and consume `invite` on behalf of `user`.

    Raises `InviteAcceptError(code)` on any failure; returns the joined
    team on success. Membership add + invite status flip happen in one
    transaction so a crash can't leave a half-consumed invite.

    A GUEST invite takes the same validation path and writes a different
    row: `ProjectMembers` only, no `TeamMembers`. Everything before the
    branch — single-use, expiry, email lock — is shared on purpose, so a
    guest link is exactly as hard to forward or replay as a team link.

    A team join also puts the person into the team's default chat (MIP-1708); `announce=False`
    when the caller's own relay already tells their open apps.
    """
    from origin.services.member_roles import GUEST

    if invite.status != "pending":
        # Already accepted or revoked — don't leak which.
        raise InviteAcceptError("invalid")
    if invite.expires_at <= timezone.now():
        raise InviteAcceptError("expired")
    if user.email.lower() != invite.invited_email.lower():
        raise InviteAcceptError("email_mismatch")

    team = invite.team
    if team is None or team.is_deleted:
        raise InviteAcceptError("team_unavailable")

    is_guest_invite = invite.member_role == GUEST
    if is_guest_invite:
        # The project FK is SET_NULL, so a deleted project leaves the
        # invite pointing at nothing. Refuse rather than fall through to
        # the team-join branch, which would grant far more than intended.
        project = invite.project
        if project is None or project.is_deleted:
            raise InviteAcceptError("project_unavailable")

    with transaction.atomic():
        if is_guest_invite:
            add_project_guest(team.team_id, invite.project_id, user.id)
        else:
            join_team(team.team_id, user.id, announce=announce)
        invite.status = "accepted"
        invite.accepted_by = user
        invite.ts_accepted_at = timezone.now()
        invite.save(update_fields=["status", "accepted_by", "ts_accepted_at", "ts_updated_at"])
    return team


def revoke_pending_invites_to(team_id, user_id) -> int:
    """Revoke every invite of `team_id` still pending for `user_id`'s address: team and guest
    invites alike (MIP-2830). Returns how many.

    `accept_invite` checks the invite (status, expiry, address, live team and project), not who the
    person has become since it was sent, so an invite left pending when they joined another way
    (an approved request, a manager adding them) let them back in after a removal or a leave, for
    as long as it had left to run (7 days by default). Revoked, the link answers `invalid`, as
    when a manager revokes it. An invite sent AFTER the departure is a new decision and works.
    Matched by the address's blind index: an invite is locked to the address it was sent to, and
    only the person's current address can accept one.
    """
    from origin.models.common.invite_models import TeamInvite
    from origin.models.common.user_models import CustomUser
    from origin.services import blind_index

    user = CustomUser.objects.filter(pk=user_id).only("email").first()
    if user is None or not user.email:
        return 0
    return TeamInvite.objects.filter(
        blind_index.INVITE_EMAIL.matches(user.email), team_id=team_id, status="pending"
    ).update(status="revoked", ts_updated_at=timezone.now())


def revoke_pending_invites_from(team_id, user_id) -> int:
    """Revoke every invite of `team_id` still pending that `user_id` sent (MIP-2845). Returns how
    many. Called when they leave the team: an invite is a member's act on the team's behalf, so it
    does not outlast the membership. A manager sends again the ones still wanted."""
    from origin.models.common.invite_models import TeamInvite

    return TeamInvite.objects.filter(
        team_id=team_id, invited_by_id=user_id, status="pending"
    ).update(status="revoked", ts_updated_at=timezone.now())
