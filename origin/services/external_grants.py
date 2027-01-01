"""Cross-team object grants, and the delegated roster they authorize.

An `ExternalGrant` says "team B may participate in object X, owned by
team A". This module owns its lifecycle and — more importantly — owns the
single path by which a grant turns into actual access.

## Approve the relationship and the object, never the person

There are exactly two approvals in the life of a share, and both happen
once: the teams connect (`services/team_connection`), then the host
grants an object and the guest team accepts it. After that the guest
team's own owner/editors add and remove THEIR OWN people on that object
whenever they like, with no request back to the host. A share between two
organizations that needed a signature per head would be unusable, and
the host has already consented to the thing that matters — which team,
which object, up to which role.

Four bounds are what make that one-time consent sound:

1. **Only members of the guest team may be admitted.** Checked on every
   add against live membership, so the guest team cannot use its grant to
   walk a third party in. Without this, one grant would be transitively
   re-sharable to the whole world.
2. **`role_ceiling` clamps.** The guest team chooses within what the host
   allowed and cannot exceed it. A viewer ceiling also stops their writes
   (`services/share_roles`).
3. **Either side can revoke, and revoking deletes rows** (see below). Whoever loses a place this
   way also has their matching pending join requests closed (`_withdraw_requests_for`).
4. **A share gives and takes nothing from the host's own people** (MIP-2707). A person may be in
   both teams. The rows do not record who wrote them, so a share never writes one for a member of
   the host team, and never deletes one such a person holds from their own team
   (`_is_hosts_own_row`).

## The grant is not the access

Access is carried entirely by row types that predate this feature:
`ChannelMember`, `ProjectMembers`, `NoteFolderPermission`. Every existing
check therefore keeps working untouched — `can_access_task`,
`get_effective_role`, `serve_media`, the OpenSearch `acl_user_ids`
filter, the collab access check — and none of them has to learn that
cross-team sharing exists. That is the whole reason this design is small.

It has one sharp consequence, and it is the thing most likely to become a
security bug if someone forgets it: **nothing re-checks a grant at read
time.** Flipping `status` to `revoked` while the derived rows survive
revokes nothing whatsoever. Every path that ends consent must delete
rows, which is why `revoke_grant` exists and why the two cascades below
are not optional.

Deleting the rows ends REST access only: an open socket stays in the rooms
it joined and keeps receiving. So every public function here that removes
participants also calls `cut_off_sockets` (MIP-2684).

## Lock order

Every writer of a share, a connection or a guest's participation row takes its row locks in this
order, inside one transaction, and may skip a step:

1. `TeamConnection` (`team_connection.lock_connection_status`);
2. `ExternalGrant` (`lock_shares` / `_lock_share`), several of them in primary key order, all
   before the first participation row;
3. the guest team's `TeamMembers` rows (`_lock_memberships`), in primary key order;
4. the participation rows. An add for several guest teams repeats 3 and 4 team by team, in team
   id order.

A writer that also closes pending join requests locks those request rows after step 2 and before
step 3, so that an approval in flight (it holds its request's lock) finishes first. One that ends
several shares closes the requests for all of them before it removes the first row.

A departure (`team_membership.remove_team_member`, account deletion) starts at step 2 with every
share its teams give or hold (`lock_team_shares`), closes the person's requests, then updates the
membership row and removes participation rows. So it either runs first and a writer sees the person
gone, or waits for the writer and removes what it wrote.

`TeamMaster` is not a step: closing a team locks it `FOR NO KEY UPDATE`
(`team_purge.close_team_if_empty`) and then its shares, which is safe because no writer above
takes more than the key share a foreign key needs.

A share's status, ceiling and connection are decided on as read under these locks. A team owner
with no membership row is checked without a lock: an owner cannot be removed.

## Two cascades

- **Consent withdrawn** — `revoke_grant`, and `revoke_connection` above
  it, drop every participation row they authorized.
- **The roster changed** — `drop_team_member_participation` runs when
  someone leaves the guest team. Delegation makes the guest team's roster
  the source of truth for who reaches the host's data, so a departure
  that did not propagate would leave an ex-employee of team B holding
  access to team A's project. This hole does not exist under per-person
  approval; it is the price of delegation, and this is where it is paid.
"""

from __future__ import annotations

import uuid

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q

from origin.models.common.team_models import ExternalGrant, ShareStatus, TeamMaster, TeamMembers
from origin.services import change_feed, read_scope
from origin.services.member_roles import (
    EDITOR,
    GUEST,
    VIEWER,
    can_manage,
    member_role_to_channel_role,
    resolve_team_role,
)
from origin.services.realtime_push import push_memberships_removed
from origin.views.utils.request_validators import as_uuid
from origin.views.utils.scope_guards import is_guest, is_team_member, participates_in_team

# Note-permission role ids (`views/utils/note_role.py`): 1 owner,
# 2 editor, 3 viewer. Externals are never owners of a host's folder.
_NOTE_ROLE_IDS = {EDITOR: 2, VIEWER: 3}


class ExternalGrantError(Exception):
    """Raised when a grant operation is refused.

    `code` is a stable string the API surfaces to the client:
    `not_connected` | `not_found` | `not_a_manager` | `not_pending` |
    `not_active` | `not_owned` | `bad_object` | `bad_role` |
    `not_guest_member`.
    """

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


# ── object resolution ──────────────────────────────────────────────────
#
# A host may only lend out something it actually owns. Taking
# `owner_team` from the request and trusting it would let any manager
# grant another tenant's project to their own team — the request-supplied
# `team_id` problem the ACL audit was about, in a new place. So the
# object is resolved to its real owning team and the claim is checked
# against it.


def _resolve_object_team(object_type, object_id):
    """The team that owns this object, or None if it does not exist."""
    try:
        if object_type == ExternalGrant.ObjectType.CHANNEL:
            from origin.models.chat.unified_models import Channel

            row = Channel.objects.filter(id=object_id, is_deleted=False).values("team_id").first()
        elif object_type == ExternalGrant.ObjectType.PROJECT:
            from origin.models.project.prj_models import ProjectMaster

            row = (
                ProjectMaster.objects.filter(project_id=object_id, is_deleted=False)
                .values("team_id")
                .first()
            )
        elif object_type == ExternalGrant.ObjectType.NOTE_FOLDER:
            from origin.models.note.personal_note_models import PersonalNoteFolder

            # Team folders only. A personal folder has no ACL carrier and
            # is owner-only by construction; sharing one externally would
            # mean inventing folder permissions for a space that has
            # deliberately never had them.
            row = (
                PersonalNoteFolder.objects.filter(
                    folder_id=object_id, scope=PersonalNoteFolder.SCOPE_TEAM
                )
                .values("team_id")
                .first()
            )
        else:
            return None
    except (DjangoValidationError, ValueError, TypeError):
        # Malformed id — ordinary request input, names nothing.
        return None
    return str(row["team_id"]) if row and row["team_id"] else None


def canonical_object_id(object_type, object_id) -> str:
    """The one spelling a share's `object_id` is stored and compared in (MIP-3475).

    Text that is no id of this type stays as it is.
    """
    try:
        return str(_object_key(object_type, object_id))
    except (TypeError, ValueError):
        return str(object_id)


def object_display_name(object_type, object_id) -> str:
    """What to call this object in a notice. Empty when it has no name.

    A chat's title is genuinely optional (`Channel.title` defaults to ""),
    so callers must treat the empty string as "say it without a name"
    rather than printing a blank where a name should be.
    """
    try:
        if object_type == ExternalGrant.ObjectType.CHANNEL:
            from origin.models.chat.unified_models import Channel

            row = Channel.objects.filter(id=object_id).values("title").first()
            return (row or {}).get("title") or ""
        if object_type == ExternalGrant.ObjectType.PROJECT:
            from origin.models.project.prj_models import ProjectMaster

            row = ProjectMaster.objects.filter(project_id=object_id).values("project_name").first()
            return (row or {}).get("project_name") or ""
        if object_type == ExternalGrant.ObjectType.NOTE_FOLDER:
            from origin.models.note.personal_note_models import PersonalNoteFolder

            row = PersonalNoteFolder.objects.filter(folder_id=object_id).values("name").first()
            return (row or {}).get("name") or ""
    except (DjangoValidationError, ValueError, TypeError):
        return ""
    return ""


def _channel_shareable_or_raise(channel_id) -> None:
    """Only a group chat (GM) can be lent out by a channel grant.

    A channel grant admits people by writing a `ChannelMember` row, which is the membership of
    a group chat and of nothing else (MIP-1496):

      * a project chat is the PROJECT's people (`channel_scope.chat_member_q`); its channel row
        only mirrors that, so the guest got a share that opens nothing and a stray row. A
        project is shared by a PROJECT grant, which writes the real `ProjectMembers` row.
      * a direct message is fixed to its pair; a guest row put a third person (an outside
        team's) into a two-person private conversation and let them read all of it;
      * a multi-person DM is a small private chat, and stays inside one team (MIP-2566). The app
        has no way to share one: only a group chat can be created as external.

    Answers `bad_object`, like an object that does not exist.
    """
    from origin.models.chat.unified_models import Channel, ChannelKind

    kind = Channel.objects.filter(id=channel_id).values_list("kind", flat=True).first()
    if kind != ChannelKind.GM:
        raise ExternalGrantError("bad_object")


def _offerer_in_channel_or_raise(channel_id, actor) -> None:
    """A manager may lend out only a group chat they are a MEMBER of (MIP-1522).

    `offer_grant` checks that the offerer manages the host team, which says nothing about the
    chat: a private group chat is private to its members, and a manager who was never invited
    to it could still hand it, with its whole history, to an outside team. A manager who is not
    in the chat gets `bad_object`, the answer for a chat that does not exist, so the refusal does
    not tell them the chat is there. Membership is the live `ChannelMember` row, which is what
    a group chat's membership is (`channel_scope.chat_member_q`).
    """
    from origin.models.chat.unified_models import ChannelMember

    actor_id = getattr(actor, "id", None)
    if (
        not actor_id
        or not ChannelMember.objects.filter(
            channel_id=channel_id, user_id=actor_id, is_deleted=False
        ).exists()
    ):
        raise ExternalGrantError("bad_object")


def _note_folder_shareable_or_raise(folder_id) -> None:
    """A folder may only be lent out if it is explicitly PRIVATE.

    A public team folder resolves to "every member of the host team gets
    editor" and emits a `team:<id>` sentinel into the search index
    (`views/utils/note_folder_role.py`). Neither ever covers outsiders, so
    a public folder is not a leak — but it makes the folder's ACL mean two
    different things at once, and the host would be sharing a space whose
    membership it cannot see the boundary of.

    Inherited visibility (`NULL`) is refused for a sharper reason: it can
    be flipped from an ancestor the host was not looking at, silently
    changing what the share means after the fact. An externally shared
    folder must say what it is, in its own row.
    """
    from origin.models.note.personal_note_models import PersonalNoteFolder

    visibility = (
        PersonalNoteFolder.objects.filter(folder_id=folder_id)
        .values_list("visibility", flat=True)
        .first()
    )
    if visibility != PersonalNoteFolder.VISIBILITY_PRIVATE:
        raise ExternalGrantError("folder_not_private")


def externally_shared(object_type, object_id) -> bool:
    """Is any team currently holding, or being offered, this object?

    Pending counts. A share the other team has not answered yet is still
    a commitment the host has made, so settings that would change what
    was offered must be refused while it is outstanding.
    """
    if object_id is None:
        return False
    return (
        ExternalGrant.objects.filter(
            object_type=object_type,
            object_id=canonical_object_id(object_type, object_id),
        )
        .filter(status__in=(ShareStatus.PENDING, ShareStatus.ACTIVE))
        .exists()
    )


def _manager_or_raise(team_id, actor) -> None:
    team = TeamMaster.objects.filter(team_id=team_id, is_deleted=False).first()
    if team is None:
        raise ExternalGrantError("not_found")
    if not can_manage(resolve_team_role(team, getattr(actor, "id", None))):
        raise ExternalGrantError("not_a_manager")


def _is_manager(team_id, actor) -> bool:
    team = TeamMaster.objects.filter(team_id=team_id, is_deleted=False).first()
    if team is None:
        return False
    return can_manage(resolve_team_role(team, getattr(actor, "id", None)))


# ── locks (order: see the module docstring) ────────────────────────────


def lock_shares(grants) -> list[ExternalGrant]:
    """Lock every share in this queryset, in primary key order, until the transaction ends."""
    return list(grants.order_by("pk").select_for_update())


def lock_team_shares(team_ids) -> list[ExternalGrant]:
    """Lock every share these teams give or hold."""
    ids = list(team_ids)
    return lock_shares(
        ExternalGrant.objects.filter(Q(owner_team_id__in=ids) | Q(guest_team_id__in=ids))
    )


def _owner_team_live_or_raise(grant: ExternalGrant) -> None:
    """A closed team lends nothing: its shares are ended, or about to be."""
    if not TeamMaster.objects.filter(team_id=grant.owner_team_id, is_deleted=False).exists():
        raise ExternalGrantError("not_found")


def _object_live_or_raise(grant: ExternalGrant) -> None:
    """A deleted chat or project is not taken on. The offer stays, for when a chat is restored."""
    if _resolve_object_team(grant.object_type, grant.object_id) != str(grant.owner_team_id):
        raise ExternalGrantError("not_found")


def _lock_share(grant: ExternalGrant) -> bool:
    """Lock this share and reload what can change under a writer. False when it is gone."""
    row = (
        ExternalGrant.objects.select_for_update()
        .filter(pk=grant.pk)
        .values_list("status", "role_ceiling")
        .first()
    )
    if row is None:
        grant.status = None
        return False
    grant.status, grant.role_ceiling = row
    return True


def _lock_memberships(team_id, user_ids) -> None:
    """Keep these people's live membership of `team_id` as it is until the transaction ends.

    Ask `is_team_member` AFTER this: a removal that was in flight has committed by then."""
    ids = []
    for user_id in user_ids:
        try:
            ids.append(uuid.UUID(str(user_id)))
        except ValueError:
            continue  # names nobody: `is_team_member` answers False for it
    list(
        TeamMembers.objects.select_for_update(no_key=True)
        .filter(team_id=team_id, attendee_id__in=ids, is_deleted=False)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


# ── grant lifecycle ────────────────────────────────────────────────────


def offer_grant(
    *, owner_team_id, guest_team_id, object_type, object_id, role_ceiling, actor
) -> ExternalGrant:
    """Offer `object_id` to `guest_team`. Pending until they accept.

    Re-offering after a decline or revoke reuses the row — the unique
    constraint is on (guest team, object), so the grant is a standing
    fact about that pair rather than a log of attempts.
    """
    from origin.services.team_connection import (
        are_connected,
        get_connection,
        lock_connection_status,
    )

    if role_ceiling not in (VIEWER, EDITOR):
        raise ExternalGrantError("bad_role")
    if object_type not in ExternalGrant.ObjectType.values:
        raise ExternalGrantError("bad_object")
    owner_team_id = as_uuid(owner_team_id) or owner_team_id

    _manager_or_raise(owner_team_id, actor)

    if not are_connected(owner_team_id, guest_team_id):
        raise ExternalGrantError("not_connected")

    actual_owner = _resolve_object_team(object_type, object_id)
    if actual_owner is None:
        raise ExternalGrantError("bad_object")
    if actual_owner != str(owner_team_id):
        raise ExternalGrantError("not_owned")

    if object_type == ExternalGrant.ObjectType.CHANNEL:
        _channel_shareable_or_raise(object_id)
        _offerer_in_channel_or_raise(object_id, actor)
    if object_type == ExternalGrant.ObjectType.NOTE_FOLDER:
        _note_folder_shareable_or_raise(object_id)

    connection = get_connection(owner_team_id, guest_team_id)
    object_id = canonical_object_id(object_type, object_id)

    from origin.services.cross_team_notices import notify_share_offer

    with transaction.atomic():
        # Offers of one pair of teams take turns, and none can slip past a revoke.
        if lock_connection_status(connection.pk) != ShareStatus.ACTIVE:
            raise ExternalGrantError("not_connected")
        _manager_or_raise(owner_team_id, actor)
        # Asked again under the lock: a permanent delete of a chat takes the same one.
        if _resolve_object_team(object_type, object_id) != str(owner_team_id):
            raise ExternalGrantError("bad_object")
        grant = _lock_offered_share(guest_team_id, object_type, object_id)
        if grant is None:
            grant = ExternalGrant.objects.create(
                connection=connection,
                owner_team_id=owner_team_id,
                guest_team_id=guest_team_id,
                object_type=object_type,
                object_id=object_id,
                role_ceiling=role_ceiling,
                status=ShareStatus.PENDING,
                invited_by=actor,
            )
        elif grant.status == ShareStatus.ACTIVE:
            if grant.object_id != object_id:
                grant.object_id = object_id
                grant.save(update_fields=["object_id", "ts_updated_at"])
            return grant
        else:
            grant.connection = connection
            grant.owner_team_id = owner_team_id
            grant.object_id = object_id
            grant.role_ceiling = role_ceiling
            grant.status = ShareStatus.PENDING
            grant.invited_by = actor
            grant.approved_by = None
            grant.save(
                update_fields=[
                    "connection",
                    "owner_team",
                    "object_id",
                    "role_ceiling",
                    "status",
                    "invited_by",
                    "approved_by",
                    "ts_updated_at",
                ]
            )
    # Notified HERE, not by the caller. There are two callers — the share
    # endpoint and external-chat creation — and the second one shipped
    # without a notice, so the guest team was named in a chat nobody had
    # told them about and could neither find nor staff it. Doing it at the
    # only place a grant is created makes that impossible to repeat.
    notify_share_offer(grant, actor)
    return grant


def _lock_offered_share(guest_team_id, object_type, object_id) -> ExternalGrant | None:
    """Lock the guest team's share of this object, if it has one.

    A row stored in another spelling of the id counts: the offer reuses it and rewrites it.
    """
    theirs = ExternalGrant.objects.filter(guest_team_id=guest_team_id, object_type=object_type)
    pk = theirs.filter(object_id=object_id).values_list("pk", flat=True).first()
    if pk is None:
        pk = next(
            (
                key
                for key, spelled in theirs.order_by("pk").values_list("pk", "object_id")
                if canonical_object_id(object_type, spelled) == object_id
            ),
            None,
        )
    if pk is None:
        return None
    return ExternalGrant.objects.select_for_update().filter(pk=pk).first()


def respond_to_grant(grant: ExternalGrant, actor, accept: bool) -> ExternalGrant:
    """Accept or decline an offered grant, as a manager of the GUEST team.

    The guest side answers because it is the side taking on the access.

    Accepting admits the APPROVER, and only them. It used to admit nobody
    at all, on the reasoning that the roster is a separate repeatable act
    (`add_external_participants`) — but that left no way to perform it:
    the roster UI lives inside the shared object's own profile, which
    needs access to open, and accepting granted none. Approve appeared to
    do nothing, and the share was unreachable by any route.

    One person, not the whole team, because the guest team's roster is its
    own business and a fifty-person team should not silently land in
    another company's project. The approver is the one person we know
    wants in: they just said so.
    """
    if grant is None:
        raise ExternalGrantError("not_found")
    if grant.status != ShareStatus.PENDING:
        raise ExternalGrantError("not_pending")

    _manager_or_raise(grant.guest_team_id, actor)

    from origin.services.team_connection import lock_connection_status

    # One transaction: a participant row that is refused (a legacy grant on a chat that can no
    # longer be shared) leaves the offer pending, not accepted with nobody in it.
    with transaction.atomic():
        connection_status = lock_connection_status(grant.connection_id)
        _lock_share(grant)
        if grant.status != ShareStatus.PENDING:
            raise ExternalGrantError("not_pending")
        if accept and connection_status != ShareStatus.ACTIVE:
            raise ExternalGrantError("not_connected")
        if accept:
            _owner_team_live_or_raise(grant)
            _object_live_or_raise(grant)
        _lock_memberships(grant.guest_team_id, [getattr(actor, "id", None)])
        _manager_or_raise(grant.guest_team_id, actor)
        grant.status = ShareStatus.ACTIVE if accept else ShareStatus.DECLINED
        grant.approved_by = actor
        grant.save(update_fields=["status", "approved_by", "ts_updated_at"])
        if accept:
            # Straight to the writer: `add_external_participants` would take the same locks and
            # ask the questions answered just above.
            _write_participant(grant, actor.id, grant.role_ceiling)
    # The host asked; tell them the answer. A decline is otherwise silent,
    # because declined grants are withheld from the lists on purpose.
    from origin.services.cross_team_notices import notify_share_answer

    notify_share_answer(grant, actor, accept)
    return grant


def set_role_ceiling(grant: ExternalGrant, role_ceiling: str, actor) -> ExternalGrant:
    """Change what the guest team may hand out. Host managers only.

    Raising it DOES promote the people already admitted. The host raising
    a ceiling is saying "these people may edit"; leaving the existing
    roster read-only would mean the control appeared to do nothing, and
    the guest team's only route to the new role would be for their
    manager to eject each colleague and re-add them.

    Lowering takes write access away at once (MIP-2571): every write asks
    the grant's CURRENT ceiling (`services/share_roles`), so a host who
    picks View only is believed. The participation rows are left as they are.
    """
    if grant is None:
        raise ExternalGrantError("not_found")
    if role_ceiling not in (VIEWER, EDITOR):
        raise ExternalGrantError("bad_role")
    _manager_or_raise(grant.owner_team_id, actor)
    with transaction.atomic():
        if not _lock_share(grant):
            raise ExternalGrantError("not_found")
        raising = grant.role_ceiling == VIEWER and role_ceiling == EDITOR
        grant.role_ceiling = role_ceiling
        grant.save(update_fields=["role_ceiling", "ts_updated_at"])
        if raising and grant.status == ShareStatus.ACTIVE:
            _lock_memberships(grant.guest_team_id, rows_for_grant(grant))
            # `participant_ids`, not every row on the object: the host's own
            # people hold rows there too, and rewriting one of those through
            # `_write_participant` would restamp a colleague as an external
            # guest of their own project.
            for user_id in participant_ids(grant):
                _raise_participant(grant, user_id, role_ceiling)
    return grant


def revoke_grant(grant: ExternalGrant, actor=None, *, removed: list | None = None) -> int:
    """Withdraw a grant and delete every participation row it authorized.

    Returns the number of rows withdrawn.

    `actor=None` skips the permission check and is for internal callers
    that have already established authority — `revoke_connection`
    cascading, principally. An external caller must always pass one.

    Either team's managers may revoke: the host is withdrawing what it
    lent, and the guest is declining to keep holding it. Neither needs
    the other's agreement to stop.

    `removed` is for a caller revoking several grants: the `(grant, user id)`
    pairs are added to it instead of being cut off here, and the caller
    passes them all to `cut_off_sockets` at once.
    """
    if grant is None:
        raise ExternalGrantError("not_found")
    if actor is not None and not (
        _is_manager(grant.owner_team_id, actor) or _is_manager(grant.guest_team_id, actor)
    ):
        raise ExternalGrantError("not_a_manager")

    from origin.services.cross_team_notices import (
        ITEM_TYPE_EXTERNAL_SHARE,
        close_pending_notices,
    )

    with transaction.atomic():
        # Lock first, so an acceptance in flight has written its participant before they are read.
        if not _lock_share(grant):
            return 0
        withdraw_requests_for_shares([grant])
        gone = [uid for uid in participant_ids(grant) if _remove_participant(grant, uid)]
        unanswered = grant.status == ShareStatus.PENDING
        grant.status = ShareStatus.REVOKED
        grant.save(update_fields=["status", "ts_updated_at"])
        if unanswered:
            close_pending_notices(
                item_type=ITEM_TYPE_EXTERNAL_SHARE, key="grant_id", value=grant.id
            )
        pairs = [(grant, uid) for uid in gone]
        if removed is None:
            cut_off_sockets(pairs)
        else:
            removed.extend(pairs)
    return len(gone)


# ── lookups used by the surfaces ───────────────────────────────────────


def active_grant(object_type, object_id, guest_team_id) -> ExternalGrant | None:
    """The active grant letting `guest_team` into this object, if any."""
    if guest_team_id is None or object_id is None:
        return None
    return ExternalGrant.objects.filter(
        object_type=object_type,
        object_id=canonical_object_id(object_type, object_id),
        guest_team_id=guest_team_id,
        status=ShareStatus.ACTIVE,
    ).first()


def active_grants_for_object(object_type, object_id):
    """Every active grant on this object, one per guest team.

    A single object can be shared with several teams at once — that is
    how a chat spans more than two organizations — and each guest team
    administers only its own side.
    """
    if object_id is None:
        return ExternalGrant.objects.none()
    return ExternalGrant.objects.filter(
        object_type=object_type,
        object_id=canonical_object_id(object_type, object_id),
        status=ShareStatus.ACTIVE,
    )


def grant_admitting(object_type, object_id, user_id) -> ExternalGrant | None:
    """The active grant under which `user_id` may reach this object.

    Answers "is this person admissible from outside", which is the
    question the surfaces' membership gates need to widen by. Returns
    None for a host-team member: they reach the object by their own
    membership, and conflating the two would hide a missing internal
    check behind an external one.
    """
    if user_id is None or object_id is None:
        return None
    for grant in active_grants_for_object(object_type, object_id):
        if is_team_member(grant.owner_team_id, user_id):
            return None
        if is_team_member(grant.guest_team_id, user_id):
            return grant
    return None


def belongs_without_a_share(team_id, user_id) -> bool:
    """A member or the owner of `team_id`, or a guest the team let in itself.

    `is_guest` is also true of a person a cross-team PROJECT share admitted, and one share is not
    access to the team's group chats: those ask this, and then `grant_admitting` for that chat.

    A `ProjectMembers` row does not record who wrote it. A guest was let in by the team when they
    hold a row on a project no share of which names a team they are in, or accepted a guest
    invitation to a project they are still on (which covers a project that is also shared with
    their team). Where neither is on record, the share is what admitted them. An accepted
    invitation is on record only until `housekeeping_prune.team_invites` removes it.
    """
    if is_team_member(team_id, user_id):
        return True
    if not is_guest(team_id, user_id):
        return False
    from origin.models.common.invite_models import TeamInvite
    from origin.models.project.prj_models import ProjectMembers

    rows = ProjectMembers.objects.filter(team=team_id, attendee=user_id).values_list(
        "project_id", flat=True
    )
    before = set(rows)
    kind = ExternalGrant.ObjectType.PROJECT
    shares = [
        (_object_key(kind, object_id), guest_team_id)
        for object_id, guest_team_id in ExternalGrant.objects.filter(
            owner_team_id=team_id, object_type=kind, status=ShareStatus.ACTIVE
        ).values_list("object_id", "guest_team_id")
        if _well_formed_id(kind, object_id)
    ]
    # Rows read on both sides of the shares: a share that starts or ends between two reads
    # writes or removes its row with it, so such a row is in only one of them.
    held = before & set(rows.all())
    theirs = {
        guest_team_id
        for guest_team_id in {guest_team_id for _, guest_team_id in shares}
        if is_team_member(guest_team_id, user_id)
    }
    if held - {project_id for project_id, guest_team_id in shares if guest_team_id in theirs}:
        return True
    return TeamInvite.objects.filter(
        team_id=team_id,
        accepted_by_id=user_id,
        status="accepted",
        member_role=GUEST,
        project_id__in=held,
    ).exists()


def visible_shares_for_object(object_type, object_id, user) -> list[dict]:
    """The shares on one object, as the caller is allowed to see them.

    Shared by every surface's "who else is in this" panel. Written once
    because the visibility rule is subtle in the same way for all of them:

    * A **host-team member** sees every guest team. The host consented to
      each share, so a share it could not inspect would be unauditable.
    * A **guest-team member** sees only their OWN team's row. In a chat or
      project shared with three organizations, the participants are all
      visible in the member list anyway — but which organization each
      belongs to is the host's business and each guest's, not the other
      guests'.
    * Anyone else gets nothing, and callers are expected to turn that into
      a 404 rather than an empty list where the object itself is secret.

    `canAdmit` is computed here rather than by the client so that the
    "only that guest team's managers may add people" rule has exactly one
    definition. It is never true for the host: the host may veto an
    individual, never staff the other side. `canSetCeiling` is its mirror
    — the host decides how much the other team may do, and only the host.
    """
    rows = []
    user_id = getattr(user, "id", None)
    owner_team_id = _resolve_object_team(object_type, object_id)
    owner_team_name = _team_name(owner_team_id)
    host_side = is_team_member(owner_team_id, user_id)
    owner_team = TeamMaster.objects.filter(team_id=owner_team_id).first() if host_side else None
    host_manager = owner_team is not None and can_manage(resolve_team_role(owner_team, user_id))
    for grant in ExternalGrant.objects.filter(
        object_type=object_type,
        object_id=canonical_object_id(object_type, object_id),
    ).exclude(status=ShareStatus.DECLINED):
        team = TeamMaster.objects.filter(team_id=grant.guest_team_id, is_deleted=False).first()
        if team is None:
            continue
        mine = is_team_member(team.team_id, user_id)
        if not (host_side or mine):
            continue
        can_admit = (
            mine
            and grant.status == ShareStatus.ACTIVE
            and can_manage(resolve_team_role(team, user_id))
        )
        rows.append(
            {
                "grantId": str(grant.id),
                "teamId": str(team.team_id),
                "teamName": team.team_name,
                # Who owns the object, named rather than implied. The row
                # used to say "You shared this" or "Shared with you" off
                # `side` alone, which is a statement about the READER —
                # and it read as a lie to anyone who belongs to both
                # teams, which during a rollout is everybody testing it.
                # Two team names cannot be wrong for any reader.
                "ownerTeamId": str(owner_team_id) if owner_team_id else None,
                "ownerTeamName": owner_team_name,
                "roleCeiling": grant.role_ceiling,
                "status": grant.status,
                "side": "given" if host_side else "received",
                "canAdmit": can_admit,
                # Colleagues an add would skip (their access is the owning team's to give),
                # so the picker can leave them out. Only for whoever may add.
                "ownerTeamMemberIds": (
                    _members_of_both(team.team_id, owner_team_id) if can_admit else []
                ),
                "canSetCeiling": host_manager and grant.status == ShareStatus.ACTIVE,
                "participants": _participant_profiles(grant),
            }
        )
    return rows


def _members_of_both(team_id, other_team_id) -> list[str]:
    """Ids of the people who own or belong to both teams (`is_team_member` for each)."""

    def people(tid) -> set[str]:
        ids = set(
            TeamMembers.objects.filter(team_id=tid, is_deleted=False).values_list(
                "attendee_id", flat=True
            )
        )
        ids |= set(TeamMaster.objects.filter(team_id=tid).values_list("owner_id", flat=True))
        return {str(i) for i in ids if i is not None}

    return sorted(people(team_id) & people(other_team_id))


def _team_name(team_id) -> str:
    if team_id is None:
        return ""
    row = TeamMaster.objects.filter(team_id=team_id).values("team_name").first()
    return row["team_name"] if row else ""


def _participant_profiles(grant: ExternalGrant) -> list[dict]:
    if grant.status != ShareStatus.ACTIVE:
        return []
    from origin.models.common.user_models import CustomUser

    return [
        {
            "userId": str(u["id"]),
            "userName": u["username"],
            "email": u["email"],
            "avatarUrl": u["profile_image_file_name"],
        }
        for u in CustomUser.objects.filter(id__in=participant_ids(grant)).values(
            "id", "username", "email", "profile_image_file_name"
        )
    ]


def may_read_object_shares(object_type, object_id, user) -> bool:
    """Is this person entitled to ask who an object is shared with?

    Host-team members, and members of a guest team that holds a share on
    it. Note this is looser than "participates in the object": a guest
    team's manager has to be able to see a share BEFORE anyone from their
    team is in it, or the roster they are supposed to administer is
    invisible until somebody else populates it.
    """
    owner_team = _resolve_object_team(object_type, object_id)
    if owner_team is None:
        return False
    user_id = getattr(user, "id", None)
    if is_team_member(owner_team, user_id):
        return True
    return any(
        is_team_member(g.guest_team_id, user_id)
        for g in ExternalGrant.objects.filter(
            object_type=object_type, object_id=canonical_object_id(object_type, object_id)
        ).exclude(status=ShareStatus.DECLINED)
    )


def host_team_ids_for_user(user_id) -> set[str]:
    """Host teams this person actually participates in from outside.

    `GetMyTeamsView` needs this to synthesize the team shell an external
    member switches into. It already covers project guests by looking for
    `ProjectMembers` rows; a channel or note-folder participant has no
    such row, so without this they hold access to an object in a team the
    client cannot even name — the chat exists and is unreachable.

    Keyed on participation, not on the grant: being a member of a team
    that HOLDS a grant is not participation, and returning those teams
    would put a team in every member's switcher the moment one colleague
    was admitted somewhere.
    """
    if user_id is None:
        return set()
    # Owned teams count. `TeamMaster.owner` is the source of truth for
    # ownership and the membership row is optional, so an owner without one
    # would hold grants their own team was offered and see none of them.
    my_teams = set(
        TeamMembers.objects.filter(attendee_id=user_id, is_deleted=False).values_list(
            "team_id", flat=True
        )
    ) | set(
        TeamMaster.objects.filter(owner_id=user_id, is_deleted=False).values_list(
            "team_id", flat=True
        )
    )
    teams = set()
    for grant in ExternalGrant.objects.filter(
        status=ShareStatus.ACTIVE, guest_team_id__in=my_teams
    ):
        if str(grant.owner_team_id) in teams:
            continue
        if str(user_id) in {str(uid) for uid in rows_for_grant(grant)}:
            teams.add(str(grant.owner_team_id))
    return teams


def presence_team_ids_for_user(user_id) -> set[str]:
    """Which team rooms this person's online status belongs in.

    Their own teams, the host teams they participate in from outside, and
    the guest teams they share an object with. The last two are the
    additions: the socket layer publishes a heartbeat to team rooms, so
    presence stopped at the team boundary and every cross-team
    collaborator rendered as permanently offline to the other side —
    people who are in the same chat, looking at each other's names greyed
    out.

    Symmetric on purpose. `host_team_ids_for_user` already answers one
    direction (a guest's status reaching the host), and the other is the
    same question asked from the host's side; publishing only one way
    would leave presence working in one team and broken in the other,
    which reads as a bug rather than a boundary.

    Co-participation is the unit, as everywhere else here: holding a grant
    is not enough, and a colleague of an admitted person is not included.
    """
    if user_id is None:
        return set()
    mine = {
        str(tid)
        for tid in TeamMembers.objects.filter(attendee_id=user_id, is_deleted=False).values_list(
            "team_id", flat=True
        )
    } | {
        str(tid)
        for tid in TeamMaster.objects.filter(owner_id=user_id, is_deleted=False).values_list(
            "team_id", flat=True
        )
    }
    teams = set(mine) | host_team_ids_for_user(user_id)
    for grant in ExternalGrant.objects.filter(
        status=ShareStatus.ACTIVE, owner_team_id__in=mine
    ).exclude(guest_team_id__in=mine):
        guest_team_id = str(grant.guest_team_id)
        if guest_team_id in teams:
            continue
        if str(user_id) in {str(uid) for uid in rows_for_grant(grant)}:
            teams.add(guest_team_id)
    return teams


def presence_receivers(user_id, team_ids) -> dict[str, list[str]]:
    """`{team id: user ids}`: who in each of those team rooms may be sent this person's card.

    A team room holds more than the team: guests and other teams' people are in it through the
    team shell, and each of them is shown only part of the team. The rule is the roster's: a
    reader of team T's room gets the card when their roster of T shows this person
    (`GetTeamMembersView`, `external_people_for_member`, `shell_visible_user_ids`).

    * A person of T: the team's own people, and whoever is on one of T's projects, or on a chat or
      folder T shares, with them.
    * Anyone else (a guest in T, or T is a team they share with): only T's own people who are on
      the shared thing with them, by a grant between T and a team of theirs. A reader who is
      outside T is never shown them there, whatever they are both on.
    * Always the person (their other tabs and devices).

    The number of queries does not grow with the number of teams or grants.
    """
    from origin.models.project.prj_models import ProjectMaster, ProjectMembers

    receivers: dict[str, set[str]] = {str(tid): {str(user_id)} for tid in team_ids}
    if not receivers:
        return {}
    ids = list(receivers)

    members: dict[str, set[str]] = {tid: set() for tid in ids}
    for tid, uid in TeamMembers.objects.filter(team_id__in=ids, is_deleted=False).values_list(
        "team_id", "attendee_id"
    ):
        members[str(tid)].add(str(uid))
    for tid, uid in TeamMaster.objects.filter(team_id__in=ids).values_list("team_id", "owner_id"):
        if uid is not None:
            members[str(tid)].add(str(uid))
    mine = [tid for tid in ids if str(user_id) in members[tid]]
    for tid in mine:
        receivers[tid] |= members[tid]

    grants = list(
        ExternalGrant.objects.filter(
            Q(owner_team_id__in=ids) | Q(guest_team_id__in=ids), status=ShareStatus.ACTIVE
        )
    )
    try:
        rosters = rosters_of_held_objects(grants, user_id)
    except ValueError:
        # An unreadable object id: nobody is added through a share, as in the rosters.
        rosters = {}
    # A project's owner need not hold a member row, and is on the project all the same.
    shared_projects = {
        grant.id: int(grant.object_id)
        for grant in grants
        if grant.id in rosters and grant.object_type == ExternalGrant.ObjectType.PROJECT
    }
    owners: dict = {}
    if shared_projects:
        owners = dict(
            ProjectMaster.objects.filter(project_id__in=shared_projects.values()).values_list(
                "project_id", "owner_id"
            )
        )
    for grant in grants:
        people = {str(uid) for uid in rosters.get(grant.id, ())}
        owner = owners.get(shared_projects.get(grant.id))
        if people and owner is not None:
            people.add(str(owner))
        owner_side, guest_side = str(grant.owner_team_id), str(grant.guest_team_id)
        if owner_side in mine:
            # Their own team's share: the outsiders on it are shown them in the team.
            receivers.get(owner_side, set()).update(people)
        for side, other in ((owner_side, guest_side), (guest_side, owner_side)):
            if side in receivers and side not in mine and other in mine:
                receivers[side] |= people & members[side]

    if mine:
        # Guests invited to a project directly hold no grant.
        on_projects = ProjectMaster.objects.filter(
            Q(owner_id=user_id)
            | Q(
                project_id__in=ProjectMembers.objects.filter(attendee_id=user_id).values(
                    "project_id"
                )
            ),
            team_id__in=mine,
        )
        on_rows = ProjectMembers.objects.filter(project__in=on_projects).order_by()
        for tid, uid in on_rows.values_list("project__team_id", "attendee_id").distinct():
            if uid is not None:
                receivers[str(tid)].add(str(uid))
        for tid, uid in on_projects.values_list("team_id", "owner_id"):
            if uid is not None:
                receivers[str(tid)].add(str(uid))

    return {tid: sorted(people) for tid, people in receivers.items()}


def external_objects_for_member(object_type, guest_team_id, user_id) -> dict[str, ExternalGrant]:
    """Objects of one type this person reaches from inside `guest_team_id`.

    Maps `str(object_id)` -> the grant that admits them, and is the
    inverse of `participant_ids`: that answers "who is in this object",
    this answers "which of another team's objects am I in".

    It exists so a shared project, external chat or shared note folder can
    appear in the guest team's OWN list. Before it, every list filtered on
    the owning team's id, so the only way to reach shared work was to
    notice the host team in the team switcher and change teams — which
    nothing told anyone to do, and which put another company's name in
    your workspace switcher as the price of collaborating with them.

    Two conditions and both are required: the guest team holds a LIVE
    grant on the object, and this person holds the participation row that
    grant authorized. A colleague of an admitted person gets nothing. That
    is the whole reason this is keyed on rows rather than on the grant —
    the grant names a team, but reach is always per-person, and a helper
    that returned "everything my team was offered" would hand every list
    a set of objects most of its members may not open.
    """
    return external_objects_by_type([object_type], guest_team_id, user_id)[object_type]


def offered_object_ids(object_types, guest_team_id) -> dict[str, list[str]]:
    """`{object type: ids}` of what other teams share with `guest_team_id` now, in one query. Not
    who may open it: each person needs a participation row of their own, which the caller asks for
    (`external_objects_by_type` does both for one person)."""
    offered: dict[str, list[str]] = {kind: [] for kind in object_types}
    for kind, object_id in ExternalGrant.objects.filter(
        status=ShareStatus.ACTIVE, guest_team_id=guest_team_id, object_type__in=list(offered)
    ).values_list("object_type", "object_id"):
        if _well_formed_id(kind, object_id):
            offered[kind].append(canonical_object_id(kind, object_id))
    return offered


def external_objects_by_type(
    object_types, guest_team_id, user_id
) -> dict[str, dict[str, ExternalGrant]]:
    """`external_objects_for_member` for several object types, in one grants query.

    Returns `{object_type: {str(object_id): grant}}` with every requested type
    present (empty when nothing is shared). The chat list needs two types (shared
    chats and shared projects) on every load, and asking for each separately paid
    for the grants lookup twice. The participation check stays one query per type
    that has any grant, because each type lives in a different table.
    """
    object_types = list(object_types)
    reach: dict[str, dict[str, ExternalGrant]] = {kind: {} for kind in object_types}
    if guest_team_id is None or user_id is None or not object_types:
        return reach
    grants = ExternalGrant.objects.filter(
        status=ShareStatus.ACTIVE,
        guest_team_id=guest_team_id,
        object_type__in=object_types,
    )
    offered: dict[str, dict[str, ExternalGrant]] = {kind: {} for kind in object_types}
    key = ("external_reach", str(guest_team_id), str(user_id), tuple(object_types))
    return read_scope.once(key, lambda: _reach_of(grants, offered, reach, user_id))


def _reach_of(grants, offered, reach, user_id) -> dict[str, dict[str, ExternalGrant]]:
    """The second half of `external_objects_by_type`: of what is offered, what this person holds."""
    for grant in grants:
        key = canonical_object_id(grant.object_type, grant.object_id)
        offered[grant.object_type][key] = grant
    for kind, by_object in offered.items():
        if not by_object:
            continue
        held = _objects_held_by(kind, list(by_object.keys()), user_id)
        reach[kind] = {
            object_id: by_object[object_id] for object_id in held if object_id in by_object
        }
    return reach


def _objects_held_by(object_type, object_ids: list[str], user_id) -> set[str]:
    """Which of `object_ids` this person holds a participation row on.

    One query per call rather than `rows_for_grant` per grant, because
    this runs on every list request — the read path, not the admit path.

    Ids are sifted by shape first. `object_id` is a text column serving
    three tables keyed differently (integer projects, UUID channels and
    folders), so a single malformed row would otherwise raise inside the
    `__in` lookup and take down the whole sidebar rather than one share.
    """
    object_ids = [oid for oid in object_ids if _well_formed_id(object_type, oid)]
    if not object_ids:
        return set()
    if object_type == ExternalGrant.ObjectType.CHANNEL:
        from origin.models.chat.unified_models import ChannelMember

        # Raw on purpose (MIP-1523): a channel grant is on a GM/MDM, whose row IS the
        # membership. A legacy grant on a project chat can only put its channel into the
        # list's `team_scope_q`, which `chat_member_q` narrows again, so a stray row opens
        # nothing here.
        rows = ChannelMember.objects.filter(
            channel_id__in=object_ids, user_id=user_id, is_deleted=False
        ).values_list("channel_id", flat=True)
    elif object_type == ExternalGrant.ObjectType.PROJECT:
        from origin.models.project.prj_models import ProjectMembers

        rows = ProjectMembers.objects.filter(
            project_id__in=object_ids, attendee_id=user_id
        ).values_list("project_id", flat=True)
    elif object_type == ExternalGrant.ObjectType.NOTE_FOLDER:
        from origin.models.note.common_note_models import NoteFolderPermission

        rows = NoteFolderPermission.objects.filter(
            folder_id__in=object_ids, user_id=user_id
        ).values_list("folder_id", flat=True)
    else:
        return set()
    return {str(object_id) for object_id in rows}


def _well_formed_id(object_type, object_id) -> bool:
    """Could this id name a row in the table the object type lives in?

    Projects and note folders are `BigAutoField`; only a channel is a
    UUID. Getting this backwards is silent — the ids are all strings in
    `object_id`, so a wrong guess simply drops every share of that type
    from every list rather than raising anywhere.
    """
    if object_id in (None, ""):
        return False
    if object_type == ExternalGrant.ObjectType.CHANNEL:
        try:
            uuid.UUID(str(object_id))
        except (ValueError, TypeError, AttributeError):
            return False
        return True
    return str(object_id).isdigit()


def participant_ids(grant: ExternalGrant) -> list[str]:
    """The guest-team people currently admitted under this grant.

    Derived from the participation rows rather than stored, so it cannot
    disagree with the access those rows actually confer. Narrowed to
    members of the guest team, and without the host's own people: someone
    in both teams is on the object through their own team (MIP-2707).
    """
    if grant is None:
        return []
    candidates = rows_for_grant(grant)
    return [
        str(uid)
        for uid in candidates
        if is_team_member(grant.guest_team_id, uid) and not _is_hosts_own_row(grant, uid)
    ]


def _is_hosts_own_row(grant: ExternalGrant, user_id) -> bool:
    """Is this row the host team's to keep, whatever happens to the share?

    True for a member of the host team, unless the row is visibly one a share wrote for them
    before they joined it (an admission now writes none for a host-team member):

    * project: the `guest` role, which no team member can be given on a project;
    * note folder: the grant's provenance on the row;
    * chat: no provenance and no outsider role, so the row is older than their membership of the
      host team.
    """
    if not is_team_member(grant.owner_team_id, user_id):
        return False
    if grant.object_type == ExternalGrant.ObjectType.PROJECT:
        from origin.models.project.prj_models import ProjectMembers

        return not ProjectMembers.objects.filter(
            project_id=grant.object_id, attendee_id=user_id, member_role=GUEST
        ).exists()
    if grant.object_type == ExternalGrant.ObjectType.NOTE_FOLDER:
        from origin.models.note.common_note_models import NoteFolderPermission

        return not NoteFolderPermission.objects.filter(
            folder_id=grant.object_id, user_id=user_id, via_group_type="external_grant"
        ).exists()
    if grant.object_type == ExternalGrant.ObjectType.CHANNEL:
        from origin.models.chat.unified_models import ChannelMember

        member_since = (
            TeamMembers.objects.filter(
                team_id=grant.owner_team_id, attendee_id=user_id, is_deleted=False
            )
            .values_list("ts_created_at", flat=True)
            .first()
        )
        # No membership row means the team's owner by `TeamMaster.owner`: theirs.
        return (
            member_since is None
            or not ChannelMember.objects.filter(
                channel_id=grant.object_id, user_id=user_id, ts_joined_at__lt=member_since
            ).exists()
        )
    return True


def rows_for_grant(grant: ExternalGrant) -> list:
    """Every user id holding a participation row on the grant's object.

    Both sides of the share, unnarrowed — `participant_ids` is the guest
    half. Public because "who is in this object" is also the question the
    people directory asks, and it needs the host's people too. The directory
    walks many grants, so it asks `rosters_of_held_objects`, the batched form
    of this, instead of calling this once per grant.
    """
    if grant.object_type == ExternalGrant.ObjectType.CHANNEL:
        from origin.models.chat.unified_models import ChannelMember

        # The rows the grant WROTE, so raw on purpose (MIP-1523): `revoke_grant` and
        # `set_role_ceiling` walk this through `participant_ids` and must see a stray row
        # on a legacy project-chat grant to delete it. Reads of "who is on the object"
        # go through `rosters_of_held_objects`, which does apply the project-chat rule.
        return list(
            ChannelMember.objects.filter(channel_id=grant.object_id, is_deleted=False).values_list(
                "user_id", flat=True
            )
        )
    if grant.object_type == ExternalGrant.ObjectType.PROJECT:
        from origin.models.project.prj_models import ProjectMembers

        return list(
            ProjectMembers.objects.filter(project_id=grant.object_id).values_list(
                "attendee_id", flat=True
            )
        )
    if grant.object_type == ExternalGrant.ObjectType.NOTE_FOLDER:
        from origin.models.note.common_note_models import NoteFolderPermission

        return list(
            NoteFolderPermission.objects.filter(folder_id=grant.object_id).values_list(
                "user_id", flat=True
            )
        )
    return []


def _object_key(object_type, object_id):
    """`object_id` the way the database reads it.

    `object_id` is text, stored as the client sent it, so `"0042"` or an
    upper-case UUID can be on file. A single-object lookup matches those
    through the ORM's own coercion; rows read back for many objects at once
    come back in canonical form, so the grants are keyed the same way or they
    would silently match nothing.

    Raises `ValueError` for an id that is not an id of this type at all (what
    the single-object lookup raises too). An integer too large for the column
    is not an error: it simply matches no row, in a lookup of one id and in an
    `__in` of many.
    """
    if object_type == ExternalGrant.ObjectType.CHANNEL:
        return uuid.UUID(str(object_id))
    return int(object_id)


def rosters_of_held_objects(grants, user_id) -> dict:
    """For each grant whose object `user_id` is on, everyone on that object.

    The batched form of "is this person on the object" followed by
    `rows_for_grant`, for callers that walk many grants: one query per object
    type instead of two or three per grant. Returns `{grant.id: [user id, ...]}`
    with the person's own row included. A grant whose object they are NOT on is
    absent, and its roster is never read.

    "On the object" is the same test the per-object checks use: a live
    `ChannelMember` row, a `NoteFolderPermission` row, and for a project a
    `ProjectMembers` row OR being the project's owner (an owner need not hold a
    member row, which is why `_objects_held_by` cannot stand in for this: it
    skips the owner). The roster of a project is its `ProjectMembers` rows only,
    exactly as `rows_for_grant` reads it.

    Ids that are not ids of their type fail as they always did. A channel or
    folder grant with one raises `ValueError`, which the callers
    (`scope_guards`, behind `_no_such`) turn into "nobody" for the whole call;
    a project grant with one is simply skipped, because `is_project_member`
    has always swallowed that per grant. Grants of a type this does not know
    are ignored.
    """
    from django.db.models import Exists, OuterRef

    from origin.models.chat.unified_models import ChannelKind, ChannelMember
    from origin.models.note.common_note_models import NoteFolderPermission
    from origin.models.project.prj_models import ProjectMaster, ProjectMembers

    by_type: dict[str, list[ExternalGrant]] = {}
    for grant in grants:
        by_type.setdefault(grant.object_type, []).append(grant)

    rosters: dict = {}

    def keyed(kind, lenient=False):
        keys = {}
        for grant in by_type.get(kind, ()):
            try:
                keys[grant.id] = _object_key(kind, grant.object_id)
            except ValueError:
                if not lenient:
                    raise
        return keys

    def collect(kind, keys, rows):
        on_object: dict = {}
        for key, uid in rows:
            on_object.setdefault(key, []).append(uid)
        for grant in by_type.get(kind, ()):
            if grant.id in keys and keys[grant.id] in on_object:
                rosters[grant.id] = on_object[keys[grant.id]]

    keys = keyed(ExternalGrant.ObjectType.CHANNEL)
    if keys:
        # A channel grant is on a group chat (a legacy one may be on a multi-person DM), where
        # the row IS the membership. A legacy one on a PROJECT chat (`_channel_shareable_or_raise` refuses new
        # ones) is read by the project's people, not by its mirror rows (MIP-1523): a stray row
        # there is on nothing, so it neither places its holder on the object nor appears in the
        # roster. `rows_for_grant` / `participant_ids` stay raw: revoking must delete every row
        # the grant wrote.
        def counts(outer_user):
            return ~Q(channel__kind=ChannelKind.PM) | Exists(
                ProjectMembers.objects.filter(
                    project_id=OuterRef("channel__project_id"), attendee_id=outer_user
                )
            )

        mine = ChannelMember.objects.filter(
            channel_id=OuterRef("channel_id"), user_id=user_id, is_deleted=False
        ).filter(counts(user_id))
        rows = (
            ChannelMember.objects.filter(channel_id__in=set(keys.values()), is_deleted=False)
            .filter(counts(OuterRef("user_id")))
            .filter(Exists(mine))
            .values_list("channel_id", "user_id")
        )
        collect(ExternalGrant.ObjectType.CHANNEL, keys, rows)

    keys = keyed(ExternalGrant.ObjectType.PROJECT, lenient=True)
    if keys:
        mine = ProjectMembers.objects.filter(project_id=OuterRef("project_id"), attendee_id=user_id)
        owned = ProjectMaster.objects.filter(project_id=OuterRef("project_id"), owner_id=user_id)
        rows = (
            ProjectMembers.objects.filter(project_id__in=set(keys.values()))
            .filter(Exists(mine) | Exists(owned))
            .values_list("project_id", "attendee_id")
        )
        collect(ExternalGrant.ObjectType.PROJECT, keys, rows)

    keys = keyed(ExternalGrant.ObjectType.NOTE_FOLDER)
    if keys:
        mine = NoteFolderPermission.objects.filter(folder_id=OuterRef("folder_id"), user_id=user_id)
        rows = (
            NoteFolderPermission.objects.filter(folder_id__in=set(keys.values()))
            .filter(Exists(mine))
            .values_list("folder_id", "user_id")
        )
        collect(ExternalGrant.ObjectType.NOTE_FOLDER, keys, rows)

    return rosters


# ── the delegated roster ───────────────────────────────────────────────


def add_external_participants(grant: ExternalGrant, user_ids, actor, role: str | None = None):
    """Admit guest-team people to the granted object.

    The repeatable half of the design: callable any time after the grant
    went active, by the guest team's own managers, with no host
    involvement. Returns the list of user ids actually admitted.

    Refuses, in this order: an inactive grant, an actor who does not
    manage the guest team, a role above the ceiling, and any user who is
    not a live member of the guest team. That last check is what stops a
    grant being re-shared onwards to a third party. A member of the HOST
    team is skipped, not refused: their access is their own team's to give.
    """
    if grant is None:
        raise ExternalGrantError("not_found")
    user_ids = list(user_ids or [])

    admitted = []
    with transaction.atomic():
        _lock_share(grant)
        if grant.status != ShareStatus.ACTIVE:
            raise ExternalGrantError("not_active")
        _owner_team_live_or_raise(grant)

        _lock_memberships(grant.guest_team_id, [getattr(actor, "id", None), *user_ids])
        _manager_or_raise(grant.guest_team_id, actor)

        role = role or grant.role_ceiling
        if role not in (VIEWER, EDITOR):
            raise ExternalGrantError("bad_role")
        # Clamp rather than reject: the ceiling is the host's decision and
        # the guest team asking for more is a mistake, not an attack.
        if grant.role_ceiling == VIEWER:
            role = VIEWER

        for user_id in user_ids:
            if not is_team_member(grant.guest_team_id, user_id):
                raise ExternalGrantError("not_guest_member")
            if _write_participant(grant, user_id, role):
                admitted.append(str(user_id))
    return admitted


def remove_external_participants(grant: ExternalGrant, user_ids, actor) -> int:
    """Withdraw people from the granted object. Returns rows removed.

    Allowed to managers of EITHER team, deliberately asymmetric with
    `add_external_participants`: the guest team administers its roster,
    and the host keeps a veto over an individual so that ejecting one
    person does not mean revoking the whole share.
    """
    if grant is None:
        raise ExternalGrantError("not_found")
    if not (_is_manager(grant.guest_team_id, actor) or _is_manager(grant.owner_team_id, actor)):
        raise ExternalGrantError("not_a_manager")

    with transaction.atomic():
        # So that a ceiling being raised cannot write back a row removed here.
        _lock_share(grant)
        user_ids = list(user_ids or [])
        _withdraw_requests_for([(grant, uid) for uid in user_ids if _holds_shares_row(grant, uid)])
        gone = [uid for uid in user_ids if _remove_participant(grant, uid)]
        cut_off_sockets([(grant, uid) for uid in gone])
    return len(gone)


def drop_team_member_participation(team_id, user_id) -> int:
    """Strip a departing member's access to every host team's objects.

    Called when a `TeamMembers` row is soft-deleted. Delegation makes the
    guest team's roster the authority on who reaches a host's data, so
    without this someone who leaves team B keeps whatever team A shared
    with team B — indefinitely, since no read path re-checks the grant.

    Only participation derived from a grant is touched. Access the person
    holds in their own team, or as an individually invited guest, is not
    this function's business.

    The caller closes the person's pending requests first
    (`withdraw_requests_of_leaver`, or all of them for a deleted account).
    """
    if team_id is None or user_id is None:
        return 0
    grants = ExternalGrant.objects.filter(
        guest_team_id=team_id, status=ShareStatus.ACTIVE
    ).order_by("pk")
    with transaction.atomic():
        lost = [grant for grant in grants if _remove_participant(grant, user_id)]
        cut_off_sockets([(grant, user_id) for grant in lost])
    return len(lost)


# ── pending join requests of the people a share lets go ──────────────────
#
# Call these BEFORE the participation rows are removed (the lock order above).


def withdraw_requests_for_shares(grants) -> None:
    """Close what everyone admitted by these shares, which are all ending, has pending there.

    Only an accepted share has admitted anyone."""
    _withdraw_requests_for(
        [(g, uid) for g in grants if g.status == ShareStatus.ACTIVE for uid in participant_ids(g)]
    )


def withdraw_requests_of_leaver(team_id, user_id) -> None:
    """The same for one person leaving `team_id`, across every share that team holds."""
    from origin.services.member_removal import with_pending_requests

    grants = list(
        ExternalGrant.objects.filter(guest_team_id=team_id, status=ShareStatus.ACTIVE).order_by(
            "pk"
        )
    )
    # Asked before any roster is read: most leavers have nothing pending.
    if not grants or not with_pending_requests({g.owner_team_id for g in grants}, [user_id]):
        return
    _withdraw_requests_for([(g, user_id) for g in grants if _holds_shares_row(g, user_id)])


def _holds_shares_row(grant: ExternalGrant, user_id) -> bool:
    """Does this person, of the guest team, hold a row here that this accepted share gave them
    and `_remove_participant` would take?"""
    uid = as_uuid(user_id)
    return (
        uid is not None
        and grant.status == ShareStatus.ACTIVE
        and is_team_member(grant.guest_team_id, uid)
        and uid in {as_uuid(held) for held in rows_for_grant(grant)}
        and not _is_hosts_own_row(grant, uid)
    )


def _withdraw_requests_for(removals) -> None:
    """Close the pending join requests for what `removals`, `[(grant, user id), ...]`, takes away.

    A project follows the rule for leaving one, and a group chat closes its own request. A note
    folder has none: only the host team's members ask for note access, and a share takes nothing
    from them.
    """
    from origin.services.member_removal import (
        with_pending_requests,
        withdraw_group_join_requests,
        withdraw_requests_on_project_exit,
    )

    if not removals:
        return
    asked = with_pending_requests(
        {g.owner_team_id for g, _ in removals}, {uid for _, uid in removals}
    )
    removals = [(g, uid) for g, uid in removals if str(as_uuid(uid)) in asked]
    projects: dict = {}  # (user id, host team id) -> project ids lost together
    for grant, user_id in removals:
        if grant.object_type == ExternalGrant.ObjectType.PROJECT:
            key = (str(user_id), str(grant.owner_team_id))
            projects.setdefault(key, set()).add(int(grant.object_id))
        elif grant.object_type == ExternalGrant.ObjectType.CHANNEL:
            withdraw_group_join_requests(grant.owner_team_id, user_id, grant.object_id)
    for (user_id, team_id), project_ids in projects.items():
        withdraw_requests_on_project_exit(team_id, user_id, *sorted(project_ids))


def cut_off_sockets(removed) -> None:
    """Take removed guests' open sockets out of the rooms of what they lost (MIP-2684).

    `removed` is `[(grant, user id), ...]`, one per row actually deleted. One push per person
    and host team, sent after commit. The scope is never "team", which would make their app
    treat it as leaving a workspace; the push itself asks for the host team's room to be left
    once they have nothing there. A folder share has no sockets room of its own (collab
    re-checks access), so it is only named when it was the last thing they had in that team.
    """
    from origin.models.chat.unified_models import Channel, ChannelKind
    from origin.services import huddles

    rooms: dict = {}  # grant id -> (project ids, channels), read once per grant
    lost: dict = {}  # (user id, host team id) -> (project ids, channels)
    for grant, user_id in removed:
        if grant.id not in rooms:
            projects, chats = [], Channel.objects.none()
            if grant.object_type == ExternalGrant.ObjectType.CHANNEL:
                chats = Channel.objects.filter(id=grant.object_id)
            elif grant.object_type == ExternalGrant.ObjectType.PROJECT:
                # The project and its chat: losing the membership ends both.
                projects = [int(grant.object_id)]
                chats = Channel.objects.filter(kind=ChannelKind.PM, project_id=grant.object_id)
            # Ids as stored, not as `object_id` spells them: room names are case sensitive.
            channels = [(int(kind), str(cid)) for kind, cid in chats.values_list("kind", "id")]
            rooms[grant.id] = (projects, channels)
        projects, channels = rooms[grant.id]
        if projects or channels or not participates_in_team(grant.owner_team_id, user_id):
            held = lost.setdefault((str(user_id), str(grant.owner_team_id)), (set(), set()))
            held[0].update(projects)
            held[1].update(channels)

    push_memberships_removed(
        [
            {
                "user_id": user_id,
                "team_id": team_id,
                "scope": "project" if projects else "channel",
                "project_ids": sorted(projects),
                "channels": sorted(channels),
            }
            for (user_id, team_id), (projects, channels) in lost.items()
        ]
    )
    huddles.after_access_lost({user_id for _grant, user_id in removed})


# ── participation-row writers ──────────────────────────────────────────
#
# One per object type, and the only place cross-team access is written.
# Each writes the row type the surface's own permission code already
# reads, which is why none of that code needed to change.


def _write_participant(grant: ExternalGrant, user_id, role: str) -> bool:
    """Write the row that lets a guest in. False when nothing was written."""
    if grant.object_type == ExternalGrant.ObjectType.CHANNEL:
        from origin.models.chat.unified_models import ChannelMember

        # The choke point every way in goes through (accepting, adding a person), so a grant made before `offer_grant` refused a DM or a project chat
        # (MIP-1496), or a multi-person DM (MIP-2566), cannot admit anyone either.
        _channel_shareable_or_raise(grant.object_id)

    # The one place every admission goes through (MIP-2707). Writing here would hand a host-team
    # member something their team did not, or restamp the row it gave them.
    if is_team_member(grant.owner_team_id, user_id):
        return False

    if grant.object_type == ExternalGrant.ObjectType.CHANNEL:
        from origin.models.chat.unified_models import ChannelMember

        # `role` maps onto the channel table's own older vocabulary
        # (`admin`/`member`) — see `member_roles` for why that mapping
        # exists rather than a migration. Un-delete-or-create, because
        # leaving a channel is a soft delete and the unique constraint
        # would refuse a second row.
        ChannelMember.objects.update_or_create(
            channel_id=grant.object_id,
            user_id=user_id,
            defaults={"role": member_role_to_channel_role(role), "is_deleted": False},
        )
        return True

    if grant.object_type == ExternalGrant.ObjectType.PROJECT:
        from origin.services.team_membership import add_project_guest

        # Always the GUEST role, whatever the ceiling says. On a project
        # the external role is a real value in the vocabulary
        # (`ASSIGNABLE_PROJECT_ROLES`) and `editor` there confers member
        # management — an outsider who could add people to the host's
        # project would defeat the grant. Reading the tasks does not come
        # from this column (`can_access_task` asks only about membership),
        # and a View only share is enforced on writes by `services/share_roles`.
        add_project_guest(grant.owner_team_id, grant.object_id, user_id)
        return True

    if grant.object_type == ExternalGrant.ObjectType.NOTE_FOLDER:
        from origin.models.note.common_note_models import NoteFolderPermission

        NoteFolderPermission.objects.update_or_create(
            folder_id=grant.object_id,
            user_id=user_id,
            defaults={
                "team_id": grant.owner_team_id,
                "role_id": _NOTE_ROLE_IDS[role],
                # Provenance: the grant, not a mention group. Lets the UI
                # say "via <team>" and lets the cascades find these rows
                # without guessing.
                "via_group_type": "external_grant",
                "via_group_id": str(grant.id),
                "granted_by": grant.invited_by,
            },
        )
        return True

    return False


def _raise_participant(grant: ExternalGrant, user_id, role: str) -> None:
    """Give a participant the raised role. Changes a row that is there, never makes one: leaving
    a project or a chat takes no share lock, so the person may be gone by now."""
    if grant.object_type == ExternalGrant.ObjectType.CHANNEL:
        from origin.models.chat.unified_models import ChannelMember

        _channel_shareable_or_raise(grant.object_id)
        rows = ChannelMember.objects.filter(
            channel_id=grant.object_id, user_id=user_id, is_deleted=False
        )
        changes = {"role": member_role_to_channel_role(role)}
    elif grant.object_type == ExternalGrant.ObjectType.PROJECT:
        from origin.models.project.prj_models import ProjectMembers

        # Always the GUEST role on a project (see `_write_participant`).
        rows = ProjectMembers.objects.filter(project_id=grant.object_id, attendee_id=user_id)
        changes = {"team_id": grant.owner_team_id, "member_role": GUEST}
    elif grant.object_type == ExternalGrant.ObjectType.NOTE_FOLDER:
        from origin.models.note.common_note_models import NoteFolderPermission

        rows = NoteFolderPermission.objects.filter(folder_id=grant.object_id, user_id=user_id)
        changes = {
            "team_id": grant.owner_team_id,
            "role_id": _NOTE_ROLE_IDS[role],
            "via_group_type": "external_grant",
            "via_group_id": str(grant.id),
            "granted_by": grant.invited_by,
        }
    else:
        return

    # Locked, so it cannot be removed between this read and the save.
    row = rows.select_for_update().first()
    # As in `_write_participant`, asked once the row is held: a share changes nothing for a
    # member of the host team (MIP-2707), one who joined it after being admitted included.
    if row is None or is_team_member(grant.owner_team_id, user_id):
        return
    for name, value in changes.items():
        setattr(row, name, value)
    row.save()  # not `update()`: the receivers on these tables must hear it


def _remove_participant(grant: ExternalGrant, user_id) -> int:
    """Delete one person's participation row. Returns 1 if there was one.

    A row the host team gave its own member is left alone (`_is_hosts_own_row`).

    Deleting, never flag-flipping, except where the table's own
    convention is a soft delete (channels). A row left behind keeps
    granting access — see the module docstring.
    """
    if _is_hosts_own_row(grant, user_id):
        return 0

    if grant.object_type == ExternalGrant.ObjectType.CHANNEL:
        from origin.models.chat.unified_models import ChannelMember
        from origin.search_engine.acl_dirty import mark_channels_dirty
        from origin.services.chat_note_access import revoke_membership_roles

        joined_at = (
            ChannelMember.objects.filter(
                channel_id=grant.object_id, user_id=user_id, is_deleted=False
            )
            .values_list("ts_joined_at", flat=True)
            .first()
        )
        removed = ChannelMember.objects.filter(
            channel_id=grant.object_id, user_id=user_id, is_deleted=False
        ).update(is_deleted=True)
        if removed:
            # The roles the chat's membership wrote on its notes go with it (MIP-1482).
            revoke_membership_roles(
                user_id=user_id, channel_id=grant.object_id, joined_at=joined_at
            )
            # A queryset update fires no receiver; see `acl_dirty`.
            mark_channels_dirty([grant.object_id])
            # Nor does the change feed hear it (MIP-970). The channel belongs to
            # the HOST team, and a guest team's tokens fold the host's keys in.
            change_feed.bump_notes(grant.owner_team_id, chat=True)
        return removed

    if grant.object_type == ExternalGrant.ObjectType.PROJECT:
        from origin.models.project.prj_models import ProjectMembers

        deleted, _ = ProjectMembers.objects.filter(
            project_id=grant.object_id, attendee_id=user_id
        ).delete()
        return 1 if deleted else 0

    if grant.object_type == ExternalGrant.ObjectType.NOTE_FOLDER:
        from origin.models.note.common_note_models import NoteFolderPermission

        deleted, _ = NoteFolderPermission.objects.filter(
            folder_id=grant.object_id, user_id=user_id
        ).delete()
        return 1 if deleted else 0

    return 0
