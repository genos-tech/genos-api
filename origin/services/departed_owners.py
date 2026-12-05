"""What someone who left the team owned passes to a live owner (MIP-2829).

`ProjectMaster.owner` is the source of truth for project ownership, and the project guards honour
it with no membership row (`scope_guards.is_project_member`, `member_roles.resolve_project_role`).
A departure (`remove_team_member`: removed by a manager, or left) deleted the person's
`ProjectMembers` rows but kept the owner FK, so a removed owner still passed every project guard:
they could open the project by id and invite themselves back as its guest, with nobody's approval.

The rule (Ken, 2026-12-05, decision note on MIP-2829): on departure, every project of that team the
person owns passes to the team owner, as account deletion already does for a project chat
(`deleted_account_channel_owners._reassign_project_chat`): the team owner gets a `ProjectMembers`
seat when they have none (its signal mirrors them into the project chat), the project's save hands
the chat over too, the search ACL is refreshed, and an `owner.transferred` event is recorded.

No live team owner to hand it to (none, a deleted account, or the leaver themselves): the project
is left as is and counted. The invite route refuses a non-member on its own, so that case cannot
re-admit anybody through an invite.

Departure also hands over the person's Team Notes folders (`note_spaces.hand_over_team_folders_of_
leaver`) and group chats (`team_membership._hand_over_owned_groups`). `prune` applies all three
rules to what owners who ALREADY left before this shipped still hold: a dry run (counts only) by
default, the change with `apply=True` (management command `hand_over_departed_owners`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Exists, OuterRef

from origin.models.common.security_event_models import SecurityAction
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.search_engine.acl_dirty import mark_projects_dirty
from origin.services.security_events import record_security_event

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HandOverCounts:
    """Counts only."""

    projects: int = 0  # projects looked at
    transferred: int = 0  # handed to the team owner
    seats_added: int = 0  # of those, how many gave the team owner a new project seat
    left: int = 0  # no live team owner to hand it to: unchanged


def _live_team_owner_id(team_id, leaver_id):
    """The team's owner when they can take a project over: a live account still on the team, and
    not the person leaving. None otherwise."""
    team = TeamMaster.objects.filter(team_id=team_id, is_deleted=False).only("owner_id").first()
    if team is None or team.owner_id is None or str(team.owner_id) == str(leaver_id):
        return None
    if not CustomUser.objects.filter(pk=team.owner_id, is_deleted=False, is_active=True).exists():
        return None
    # No `TeamMembers` test: the team owner needs no row (`scope_guards`) and cannot leave.
    return team.owner_id


def _hand_over(project: ProjectMaster, from_id, to_id, *, via: str) -> bool:
    """Hand one project to `to_id`. Returns whether a new seat was written."""
    with transaction.atomic():
        _, seat = ProjectMembers.objects.get_or_create(
            project_id=project.project_id, attendee_id=to_id, defaults={"team_id": project.team_id}
        )
        project.owner_id = to_id
        # The post_save receiver writes the new owner onto the project chat (`pm_channel_signals`).
        project.save(update_fields=["owner", "ts_updated_at"])
        # The owner is on the search ACL of the project's tasks with no member row (MIP-1591).
        mark_projects_dirty([project.project_id])
        record_security_event(
            SecurityAction.OWNER_TRANSFERRED,
            actor=None,
            actor_label="system",
            team_id=project.team_id,
            target_type="project",
            target_id=project.project_id,
            target_label=project.project_name,
            metadata={"from_user_id": str(from_id), "to_user_id": str(to_id), "via": via},
        )
    return seat


def hand_over_owned_projects(
    team_id, leaver_id, *, via: str = "member_left_team"
) -> HandOverCounts:
    """Give every project of `team_id` that `leaver_id` owns to the team owner. Idempotent.

    Soft-deleted projects are included: a restore must not bring the leaver back as owner."""
    projects = list(ProjectMaster.objects.filter(team_id=team_id, owner_id=leaver_id))
    if not projects:
        return HandOverCounts()
    heir = _live_team_owner_id(team_id, leaver_id)
    if heir is None:
        logger.warning(
            "project owner left team %s with no live team owner: %d project(s) unchanged",
            team_id,
            len(projects),
        )
        return HandOverCounts(projects=len(projects), left=len(projects))
    seats = sum(_hand_over(p, leaver_id, heir, via=via) for p in projects)
    return HandOverCounts(projects=len(projects), transferred=len(projects), seats_added=seats)


def _not_on_team(model, team_field: str = "team_id"):
    """Rows of `model` whose `owner` is a live account that is no longer on the row's team: no live
    `TeamMembers` row and not the team's owner. Deleted accounts are left to account deletion's own
    clean-up (`prune_deleted_account_memberships`): they cannot sign in."""
    live_row = TeamMembers.objects.filter(
        team_id=OuterRef(team_field), attendee_id=OuterRef("owner_id"), is_deleted=False
    )
    team_owner = TeamMaster.objects.filter(
        team_id=OuterRef(team_field), owner_id=OuterRef("owner_id")
    )
    return (
        model.objects.filter(owner_id__isnull=False, owner__is_deleted=False)
        .exclude(**{f"{team_field}__isnull": True})
        .exclude(Exists(live_row))
        .exclude(Exists(team_owner))
    )


def _departed_owner_projects():
    # An owner off the team who still holds a seat is a guest the project was handed to: theirs.
    seat = ProjectMembers.objects.filter(
        project_id=OuterRef("project_id"), attendee_id=OuterRef("owner_id")
    )
    return _not_on_team(ProjectMaster).exclude(Exists(seat))


def _departed_owner_folders():
    from origin.models.note.common_note_models import NoteFolderPermission
    from origin.models.note.personal_note_models import PersonalNoteFolder
    from origin.views.utils.note_role import ROLE_OWNER

    # A guest of a shared folder may create a subfolder in it and holds an Owner grant on it: theirs.
    grant = NoteFolderPermission.objects.filter(
        folder_id=OuterRef("folder_id"), user_id=OuterRef("owner_id"), role_id=ROLE_OWNER
    )
    return (
        _not_on_team(PersonalNoteFolder)
        .filter(scope=PersonalNoteFolder.SCOPE_TEAM)
        .exclude(Exists(grant))
    )


def _departed_owner_groups():
    from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember

    # Still in the chat (an external participant it was handed to): theirs.
    seat = ChannelMember.objects.filter(
        channel_id=OuterRef("pk"), user_id=OuterRef("owner_id"), is_deleted=False
    )
    return _not_on_team(Channel).filter(kind=ChannelKind.GM, is_deleted=False).exclude(Exists(seat))


@dataclass(frozen=True)
class BackfillCounts:
    """What `prune` found (dry run) or did (apply). Counts only."""

    projects: int = 0
    project_owners: int = 0
    projects_transferred: int = 0
    seats_added: int = 0
    projects_left: int = 0
    folders: int = 0
    folders_transferred: int = 0
    groups: int = 0


def pending() -> BackfillCounts:
    """Dry run: what departed owners still hold (projects live and soft-deleted, Team Notes
    folders, group chats)."""
    projects = _departed_owner_projects()
    return BackfillCounts(
        projects=projects.count(),
        project_owners=projects.values("owner_id").distinct().count(),
        folders=_departed_owner_folders().count(),
        groups=_departed_owner_groups().count(),
    )


def prune(*, apply: bool) -> BackfillCounts:
    """Dry run (default) or hand everything departed owners still hold to a live owner, by the
    rules a departure now applies (`remove_team_member`)."""
    from origin.services.deleted_account_channel_owners import reassign_owner_after_leave
    from origin.services.note_spaces import hand_over_folder

    found = pending()
    if not apply:
        return found
    transferred = seats = left = 0
    for team_id, owner_id in list(
        _departed_owner_projects().values_list("team_id", "owner_id").distinct()
    ):
        c = hand_over_owned_projects(team_id, owner_id, via="departed_owner_backfill")
        transferred, seats, left = transferred + c.transferred, seats + c.seats_added, left + c.left
    folders_done = 0
    for folder_id, owner_id in list(_departed_owner_folders().values_list("folder_id", "owner_id")):
        if hand_over_folder(folder_id, owner_id, via="departed_owner_backfill") is not None:
            folders_done += 1
    groups = list(_departed_owner_groups())
    for channel in groups:
        reassign_owner_after_leave(channel, channel.owner_id)
    return BackfillCounts(
        projects=found.projects,
        project_owners=found.project_owners,
        projects_transferred=transferred,
        seats_added=seats,
        projects_left=left,
        folders=found.folders,
        folders_transferred=folders_done,
        groups=len(groups),
    )
