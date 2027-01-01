"""A team with no live member left has ALL its data permanently deleted (MIP-1958).

Ken's decision (note "Decision: a team with no members left has all its data deleted"): nobody can
reach a team without a member, so its data has no purpose left. Until now the team was only
soft-closed (`TeamMaster.is_deleted = True`) and its chats, tasks, notes, files and search entries
stayed for good.

How it runs, with NO new table and NO migration:

  * The marker is derived. A team is PENDING PURGE when it is closed (`is_deleted`), is not a demo
    team, and has no live member (`has_live_member`). `close_team_if_empty` closes a team the moment
    its last live member goes (`delete_account`, `remove_team_member`); closing is one row in the
    request's own transaction, so it survives a worker restart. The team's shares to other teams
    (`revoke_owned_grants`), its guests' project seats (`remove_guest_seats`) and their group chat
    memberships (`remove_guest_chats`) end with it.
  * The purge itself is NOT in the request. The daily cron `closed-team-purge` runs
    `manage.py purge_closed_teams --apply --yes`, which calls `purge_team` for each pending team.
    The same command, run by hand, is the one-off for teams closed before this change.
  * `purge_team` is idempotent and re-checks everything under a row lock: a team that gained a
    member again, is a demo team (it has its own teardown, `delete_demo_environment`) or is held for
    billing is skipped. A failed database step rolls back whole and the team stays pending.

What stays: a direct chat hosted by the team whose two people share another live team moves to it
with its messages, files and Activity rows (`rehome_before_purge`, MIP-3736).

What goes: every other row that points at the team, found by walking the model's relations (the sweep of
`demo_seeder._delete_remaining_team_rows`, including SET_NULL rows that survive
`TeamMaster.delete()`; no table is listed by hand), the team's stored files, its OpenSearch chunks
and its genos-collab documents. Search, file and collab steps are best-effort (as in the demo
teardown): a leftover chunk is found by `sweep_orphans`, a leftover collab document by genos-collab's
orphan sweep.

Kept on purpose: `SecurityEvent` rows (bare team id; the audit trail, trimmed by its own prune) and
the AI spend/credit ledgers (billing records, trimmed by `retention_purge`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from django.core.files.storage import default_storage
from django.db import models, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from origin.models.common.erasure_models import ErasureObjectType
from origin.models.common.team_models import (
    ExternalGrant,
    TeamConnection,
    TeamMaster,
    TeamMembers,
)
from origin.services import erasure_log, huddles, stored_files
from origin.services.direct_chat_membership import rehome_before_purge
from origin.services.realtime_push import push_memberships_removed
from origin.views.utils.scope_guards import on_team_q

logger = logging.getLogger(__name__)

# Billing: a team whose plan Stripe set and that is still on a paid plan may still be charged;
# purging it would drop the `stripe_customer_id` that maps the webhooks back to it.
HELD_BILLING = "billing"


@dataclass
class PurgeOutcome:
    purged: bool
    held: str = ""  # why a team was not purged ("" when purged or skipped)
    rows: int = 0
    files: int = 0
    collab_documents: int = 0
    counts: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------------------------
# Who is still there
# ---------------------------------------------------------------------------------------------


def _live_members(team_id):
    """Memberships that keep a team alive: not ended, and held by a real person.

    `is_active` is NOT checked: `operator_cutoff` clears it as a reversible incident response, and a
    purge cannot be undone. A deleted account has `is_deleted` set (account_deletion)."""
    return TeamMembers.objects.filter(
        team_id=team_id,
        is_deleted=False,
        attendee__is_deleted=False,
        attendee__is_system_user=False,
    )


def has_live_member(team_id) -> bool:
    """A project guest (`ProjectMembers` only) or a grantee from another team does not count: neither
    can open the team, invite anyone or reach the team's settings."""
    return _live_members(team_id).exists()


def sample_teammates(team_id):
    """The memberships of a demo workspace's seeded sample accounts.

    A demo visitor is `is_demo` too, but signs in and owns a workspace, so is not one. A deleted
    account keeps its anonymised row and is not one either."""
    return TeamMembers.objects.filter(
        team_id=team_id, attendee__is_demo=True, attendee__is_deleted=False
    ).exclude(Exists(TeamMaster.objects.filter(owner_id=OuterRef("attendee_id"))))


def queue_demo_workspace(team_id) -> None:
    """Queue for the purge a demo workspace that closed because its owner deleted their account
    (MIP-4162). Nothing else would remove it: the demo clean-up finds a workspace through a live
    demo owner, and the purge skips demo teams. Its sample memberships end and it becomes an
    ordinary closed team. Does nothing to any other team."""
    now = timezone.now()
    if TeamMaster.objects.filter(team_id=team_id, is_demo=True, is_deleted=True).update(
        is_demo=False, ts_updated_at=now
    ):
        sample_teammates(team_id).filter(is_deleted=False).update(
            is_deleted=True, ts_updated_at=now
        )


def revoke_owned_grants(team_id) -> int:
    """End every share the team gave to other teams (MIP-2713).

    A closed team keeps no one who can answer for what it lent: each live grant it owns is
    revoked, which removes the participation rows of the guests and, once, pushes
    `membership.removed` to their open sockets. Returns the number of rows withdrawn.
    """
    from origin.models.common.team_models import ShareStatus
    from origin.services.external_grants import (
        cut_off_sockets,
        lock_shares,
        revoke_grant,
        withdraw_requests_for_shares,
    )

    removed: list = []
    total = 0
    with transaction.atomic():
        grants = lock_shares(
            ExternalGrant.objects.filter(owner_team_id=team_id).exclude(status=ShareStatus.REVOKED)
        )
        withdraw_requests_for_shares(grants)
        for grant in grants:
            total += revoke_grant(grant, actor=None, removed=removed)
    cut_off_sockets(removed)
    return total


def remove_guest_seats(team_id) -> int:
    """Remove the seats of the team's guests on its projects, for a team that is closing.

    A guest seat is a `ProjectMembers` row of a person who is not on the team (`on_team_q`: a live
    `TeamMembers` row, or the owner). Deleting the row ends the project chat membership and the
    roles that came with the seat (`post_delete`), and after commit the guest's open sockets leave
    the rooms and the guest is put out of those calls. Returns the number of seats removed.
    """
    from origin.models.project.prj_models import ProjectMembers
    from origin.services.project_manage import project_chats

    seats = ProjectMembers.objects.filter(
        project__team_id=team_id, attendee__is_system_user=False
    ).exclude(on_team_q(team_id, OuterRef("attendee_id")))
    with transaction.atomic():
        lost: dict = {}  # guest -> their projects, read before the rows go
        for user_id, project_id in seats.values_list("attendee_id", "project_id"):
            lost.setdefault(user_id, []).append(project_id)
        if not lost:
            return 0
        seats.delete()
        huddles.after_access_lost(list(lost))
        chats = {p: project_chats(p) for p in set().union(*lost.values())}
        push_memberships_removed(
            [
                {
                    "user_id": user_id,
                    "team_id": team_id,
                    "scope": "project",
                    "project_ids": project_ids,
                    "channels": [chat for p in project_ids for chat in chats[p]],
                }
                for user_id, project_ids in lost.items()
            ]
        )
    return sum(len(project_ids) for project_ids in lost.values())


def remove_guest_chats(team_id) -> int:
    """End the memberships of the team's guests in its group chats and multi-person DMs, for a
    team that is closing.

    A guest is the same person as in `remove_guest_seats`. Each membership ends as a removal from
    the chat does: the row is soft-deleted, the roles it wrote on the chat's notes and the waiting
    draft go, a chat the guest owned is left without an owner (a closing team has nobody to hand
    it to), and after commit the guest's open sockets leave the rooms and the guest is put out of
    those calls. Returns the number of memberships ended.
    """
    from origin.models.chat.unified_models import ChannelKind, ChannelMember
    from origin.services.chat_note_access import revoke_membership_roles

    memberships = (
        ChannelMember.objects.filter(
            channel__team_id=team_id,
            channel__kind__in=[ChannelKind.GM, ChannelKind.MDM],
            is_deleted=False,
            user__is_system_user=False,
        )
        .exclude(on_team_q(team_id, OuterRef("user_id")))
        .select_related("channel")
    )
    with transaction.atomic():
        lost: dict = {}  # guest -> the chats they lose
        for member in list(memberships):
            # `save`, not a queryset update: the search ACL and change feed receivers run.
            member.is_deleted = True
            if member.channel.owner_id == member.user_id:
                member.channel.owner = None
                member.channel.save(update_fields=["owner", "ts_updated_at"])
                member.role = "member"
            member.save(update_fields=["is_deleted", "role", "ts_updated_at"])
            revoke_membership_roles(
                user_id=member.user_id,
                channel_id=member.channel_id,
                joined_at=member.ts_joined_at,
            )
            chat = (int(member.channel.kind), str(member.channel_id))
            lost.setdefault(member.user_id, []).append(chat)
        if not lost:
            return 0
        huddles.after_access_lost(list(lost))
        push_memberships_removed(
            [
                {"user_id": user_id, "team_id": team_id, "scope": "channel", "channels": chats}
                for user_id, chats in lost.items()
            ]
        )
    return sum(len(chats) for chats in lost.values())


def close_team_if_empty(team_id) -> bool:
    """Close the team when no live member is left. True when it was closed by this call.

    Call it after a membership has ended, inside the same transaction. Demo teams are left to
    their own teardown.
    """
    from origin.services.external_grants import lock_team_shares

    with transaction.atomic():
        # Shares before anything else (the lock order in `services/external_grants`); a departure
        # calling this holds them already.
        lock_team_shares([team_id])
        # Row lock next: two last members leaving at once each see the other's uncommitted membership
        # as live and neither would close the team. After the lock, the check reads what the first
        # transaction committed.
        if not list(
            TeamMaster.objects.select_for_update(no_key=True).filter(
                team_id=team_id, is_deleted=False, is_demo=False
            )
        ):
            return False
        updated = (
            TeamMaster.objects.filter(team_id=team_id, is_deleted=False, is_demo=False)
            .exclude(Exists(_live_members(OuterRef("team_id"))))
            .update(is_deleted=True, ts_updated_at=timezone.now())
        )
        if updated:
            revoke_owned_grants(team_id)
            remove_guest_seats(team_id)
            remove_guest_chats(team_id)
            huddles.end_after_commit(team_id=team_id)
        return bool(updated)


def pending_purge_team_ids() -> list:
    """Closed, non-demo teams with no live member: what the cron (or the one-off) purges."""
    return list(
        TeamMaster.objects.filter(is_deleted=True, is_demo=False)
        .exclude(Exists(_live_members(OuterRef("team_id"))))
        .exclude(_BILLING_HOLD_Q)
        .order_by("ts_updated_at")
        .values_list("team_id", flat=True)
    )


# A held team stays out of the pending list, so it cannot fill the cron's batch and starve the rest.
_BILLING_HOLD_Q = (
    models.Q(stripe_customer_id__isnull=False, plan_set_by="stripe")
    & ~models.Q(stripe_customer_id="")
    & ~models.Q(plan="free")
)


def _billing_hold(team: TeamMaster) -> bool:
    return bool(team.stripe_customer_id) and team.plan != "free" and team.plan_set_by == "stripe"


def held_team_count() -> int:
    """Closed teams with no live member that are kept for billing (counts only)."""
    return (
        TeamMaster.objects.filter(is_deleted=True, is_demo=False)
        .exclude(Exists(_live_members(OuterRef("team_id"))))
        .filter(_BILLING_HOLD_Q)
        .count()
    )


# ---------------------------------------------------------------------------------------------
# What a team holds (counts only: never a name, title or address)
# ---------------------------------------------------------------------------------------------


def survey(team_id) -> dict[str, int]:
    """Row counts per kind of data, by walking every relation to the team. Safe on any team."""
    from origin.models.chat.unified_models import Message
    from origin.models.note.chat_note_models import ChatNoteMaster
    from origin.models.note.personal_note_models import PersonalNoteMaster
    from origin.models.note.task_note_models import TaskNoteMaster
    from origin.models.project.prj_models import ProjectMaster
    from origin.models.task.task_models import TaskMaster
    from origin.search_engine.models import RagChunk

    total = 0
    for rel in TeamMaster._meta.related_objects:
        if rel.one_to_many or rel.one_to_one:
            total += rel.related_model._base_manager.filter(**{rel.field.name: team_id}).count()
    return {
        "messages": Message.all_rows.filter(channel__team=team_id).count(),
        "tasks": TaskMaster.objects.filter(team=team_id).count(),
        "projects": ProjectMaster.objects.filter(team=team_id).count(),
        "notes": (
            PersonalNoteMaster.objects.filter(team=team_id).count()
            + TaskNoteMaster.objects.filter(team=team_id).count()
            + ChatNoteMaster.objects.filter(team=team_id).count()
        ),
        "search chunks": RagChunk.objects.filter(team_id=team_id).count(),
        "rows pointing at the team (all tables)": total,
    }


# ---------------------------------------------------------------------------------------------
# The purge
# ---------------------------------------------------------------------------------------------


def _stored_files(team_id) -> list[str]:
    """Names of the files of rows `delete_demo_team_data` does not already take care of (task and
    note files it removes itself): the team's, projects' and chats' pictures, message attachments
    and custom emojis. Read BEFORE their rows go."""
    from origin.models.chat.unified_models import Channel, MessageAttachment
    from origin.models.common.team_emoji_models import TeamEmojiMaster
    from origin.models.project.prj_models import ProjectMaster

    names: list[str] = []
    team = TeamMaster._base_manager.filter(team_id=team_id).only("profile_image_file").first()
    if team is not None and team.profile_image_file:
        names.append(team.profile_image_file.name)
    names += [
        f
        for f in ProjectMaster._base_manager.filter(team=team_id)
        .exclude(profile_image_url="")
        .exclude(profile_image_url__isnull=True)
        .values_list("profile_image_url", flat=True)
        if f
    ]
    names += [
        f
        for f in Channel._base_manager.filter(team=team_id)
        .exclude(profile_image_file="")
        .exclude(profile_image_file__isnull=True)
        .values_list("profile_image_file", flat=True)
        if f
    ]
    names += [
        f
        for f in MessageAttachment._base_manager.filter(message__channel__team=team_id).values_list(
            "file", flat=True
        )
        if f
    ]
    names += [
        f
        for f in TeamEmojiMaster._base_manager.filter(team=team_id).values_list("image", flat=True)
        if f
    ]
    return [str(n) for n in names]


def _collab_documents(team_id) -> list[str]:
    from origin.models.note.chat_note_models import ChatNoteMaster
    from origin.models.note.personal_note_models import PersonalNoteMaster
    from origin.models.note.task_note_models import TaskNoteMaster
    from origin.models.task.task_models import TaskMaster
    from origin.services import collab_push

    docs = [
        collab_push.task_body_document(t)
        for t in TaskMaster.objects.filter(team=team_id).values_list("task_id", flat=True)
    ]
    for kind, model in (
        ("personal", PersonalNoteMaster),
        ("task", TaskNoteMaster),
        ("chat", ChatNoteMaster),
    ):
        docs += [
            collab_push.note_document_name(kind, n)
            for n in model.objects.filter(team=team_id).values_list("note_id", flat=True)
        ]
    return docs


def _clear_cross_team_links(team_id) -> None:
    """Grants and connections between this team and another are PROTECT rows: withdraw each grant
    (which removes the access it lent in the OTHER team), then delete grants, then connections."""
    from origin.services.external_grants import (
        lock_shares,
        revoke_grant,
        withdraw_requests_for_shares,
    )

    grants = ExternalGrant.objects.filter(
        models.Q(owner_team_id=team_id) | models.Q(guest_team_id=team_id)
    )
    connections = TeamConnection.objects.filter(
        models.Q(team_lo_id=team_id)
        | models.Q(team_hi_id=team_id)
        | models.Q(requested_by_team_id=team_id)
    )
    with transaction.atomic():
        # Connections before shares (the lock order in `services/external_grants`).
        list(connections.order_by("pk").select_for_update())
        locked = lock_shares(grants)
        withdraw_requests_for_shares(locked)
        for grant in locked:
            revoke_grant(grant, actor=None)
        grants.delete()
        connections.delete()


def _repoint_mcp_connections(team_id) -> None:
    """`McpConnection.default_team` is CASCADE: purging a team would delete the whole connection of a
    person who still belongs to other teams. Move such a connection to another team it names and a
    live person is still in; a connection with none left goes with the team."""
    from origin.models.common.mcp_connection_models import McpConnection

    tid = str(team_id)
    for conn in McpConnection.objects.filter(default_team_id=team_id):
        rest = [t for t in (conn.team_ids or []) if str(t) != tid]
        target = next(
            (
                t
                for t in rest
                if TeamMembers.objects.filter(
                    team_id=t, attendee_id=conn.user_id, is_deleted=False
                ).exists()
            ),
            None,
        )
        if target is not None:
            conn.default_team_id = target
            conn.team_ids = rest
            conn.save(update_fields=["default_team", "team_ids", "ts_updated_at"])


def purge_team(team_id) -> PurgeOutcome:
    """Delete everything of one pending team. Idempotent; re-checks under a lock.

    A team that is no longer pending (member again, demo, gone) returns `purged=False`. A team held
    for billing returns `held="billing"`.
    """
    from origin.models.chat.unified_models import Channel
    from origin.models.common.user_models import CustomUser
    from origin.models.project.prj_models import ProjectMaster
    from origin.search_engine.models import NoteSummary
    from origin.services import change_feed, collab_push
    from origin.services.demo_seeder import delete_demo_team_data
    from origin.services.thread_summary_cleanup import forget_channels

    with transaction.atomic():
        team = (
            TeamMaster.objects.select_for_update()
            .filter(team_id=team_id, is_deleted=True, is_demo=False)
            .first()
        )
        if team is None or has_live_member(team_id):
            return PurgeOutcome(purged=False)
        if _billing_hold(team):
            return PurgeOutcome(purged=False, held=HELD_BILLING)

        # A direct chat its two people still use from another team moves there first (MIP-3736).
        rehome_before_purge(team_id)
        counts = survey(team_id)
        files = _stored_files(team_id)
        documents = _collab_documents(team_id)
        system_user_ids = list(
            ProjectMaster.objects.filter(team=team_id, project_system_user__isnull=False)
            .values_list("project_system_user_id", flat=True)
            .distinct()
        )
        channel_ids = list(Channel.objects.filter(team=team_id).values_list("id", flat=True))
        sample_ids = list(sample_teammates(team_id).values_list("attendee_id", flat=True))

        _repoint_mcp_connections(team_id)
        _clear_cross_team_links(team_id)
        forget_channels(channel_ids)
        stored_files.release_chats(channel_ids)
        NoteSummary.objects.filter(team_id=str(team_id)).delete()
        # Search chunks go first inside this call (best-effort, the index is not transactional): if
        # a later database step rolls back, the team is retried by the next run.
        # Search chunks, channels, messages, notes, tasks, projects, agent history, every
        # remaining relation (SET_NULL ones too) and the team row itself.
        delete_demo_team_data(team_id)

        # A project's system account belongs to that project only. Whoever else still has a
        # membership somewhere is not touched.
        still_in_a_team = set(
            TeamMembers.objects.filter(attendee_id__in=system_user_ids).values_list(
                "attendee_id", flat=True
            )
        )
        gone = [u for u in system_user_ids if u not in still_in_a_team]
        if gone:
            CustomUser.objects.filter(id__in=gone, is_system_user=True).delete()
        if sample_ids:
            # As the demo clean-up does: the sample accounts go with their workspace.
            elsewhere = TeamMembers.objects.filter(attendee_id__in=sample_ids).values("attendee_id")
            CustomUser.objects.filter(id__in=sample_ids, is_demo=True).exclude(
                id__in=elsewhere
            ).delete()

        def _after_commit():
            for name in files:
                try:
                    default_storage.delete(name)
                except Exception:  # noqa: BLE001 - rows are gone; never log a file name
                    logger.warning("team purge: could not remove a stored file")
            for doc in documents:
                collab_push.forget_document(doc)
            change_feed.bump_team(team_id)

        erasure_log.record(ErasureObjectType.TEAM, team_id)  # MIP-2249
        transaction.on_commit(_after_commit, robust=True)

    logger.warning(
        "[team-purge] purged a team: tasks=%d messages=%d files=%d collab_documents=%d",
        counts["tasks"],
        counts["messages"],
        len(files),
        len(documents),
    )
    return PurgeOutcome(
        purged=True,
        rows=counts["rows pointing at the team (all tables)"],
        files=len(files),
        collab_documents=len(documents),
        counts=counts,
    )
