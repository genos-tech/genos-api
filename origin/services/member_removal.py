"""What has to follow when an owner or editor removes someone (MIP-1371).

Taking the membership row away is the easy part (`team_membership.remove_team_member`
for a team, deleting the `ProjectMembers` row for a project, soft-deleting the
`ChannelMember` for a group chat). Three things are left behind unless somebody
tidies them, and these functions are that tidying, kept apart from the views so the
team, project and chat removals and the agent tool do exactly the same thing:

* **open work still in their name.** The person decides, at removal, whether their open
  tasks and milestones are unassigned (the confirm dialog ticks it by default). Closed and
  deleted tasks keep their assignee: that is history. Unassigning goes through
  `.save()` / `.delete()` per row, not a bulk `.update()`, so the activity feed and the
  other receivers see it like any edit.
* **requests they had pending.** A join request they sent to the team, or to one of its
  projects, would otherwise sit in an owner's inbox and, if approved, put the removed
  person back.
* **search.** Task chunks carry the assignee and reporter in their ACL (a person can
  find a task they are on even outside its project), so a removed person kept finding
  those tasks. The projects they appear on are marked for an ACL refresh, and the chunker
  stops listing a reporter or assignee who is no longer on the team
  (`active_team_member_ids`).
"""

from __future__ import annotations

import logging
from typing import Iterable

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMembers
from origin.services import realtime_push
from origin.views.utils.request_validators import as_uuid

log = logging.getLogger(__name__)

# `InboxItems.item_type`s of the join requests a person sends.
# Team, project, group chat, and note access (MIP-2831): an approved note-access request writes a
# grant, which would outlive the departure like a join would.
_JOIN_REQUEST_TYPES = (1, 2, 3, 4)
_PROJECT_JOIN = 2
_GROUP_JOIN = 3


def open_assigned_tasks(team_id, user_id, *, project_id=None):
    """The person's tasks that are still open: not closed and not deleted. (A milestone's own
    assignees are separate rows, `open_assigned_milestones`.)"""
    from origin.models.task.task_models import TaskMaster
    from origin.services.task_blocking import CLOSED_STATUSES

    qs = TaskMaster.objects.filter(team_id=team_id, assignee_id=user_id, is_deleted=False).exclude(
        status__in=CLOSED_STATUSES
    )
    if project_id is not None:
        qs = qs.filter(project_id=project_id)
    return qs


def open_assigned_milestones(team_id, user_id, *, project_id=None):
    """`MilestoneAssignees` rows of the person on milestones that are still open."""
    from origin.models.task.milestone_models import MilestoneAssignees
    from origin.services.task_blocking import CLOSED_STATUSES

    qs = (
        MilestoneAssignees.objects.filter(
            user_id=user_id, milestone__team_id=team_id, milestone__is_deleted=False
        )
        .exclude(milestone__task__status__in=CLOSED_STATUSES)
        .select_related("milestone")
    )
    if project_id is not None:
        qs = qs.filter(milestone__project_id=project_id)
    return qs


def count_open_work(team_id, user_id, *, project_id=None) -> dict[str, int]:
    """What the confirm dialog names: how many open tasks and milestones the person holds."""
    return {
        "tasks": open_assigned_tasks(team_id, user_id, project_id=project_id).count(),
        "milestones": open_assigned_milestones(team_id, user_id, project_id=project_id).count(),
    }


def unassign_open_work(team_id, user_id, *, project_id=None) -> dict[str, int]:
    """Take the person off their open tasks and milestones. Returns how many of each."""
    from origin.search_engine.acl_dirty import mark_projects_dirty

    tasks = 0
    repeating = set()
    with transaction.atomic():
        for task in open_assigned_tasks(team_id, user_id, project_id=project_id):
            task.assignee = None
            task.save(update_fields=["assignee", "ts_updated_at"])
            tasks += 1
            if task.repeat_id is not None:
                repeating.add(task.task_id)
        milestones = 0
        milestone_projects = set()
        for row in list(open_assigned_milestones(team_id, user_id, project_id=project_id)):
            milestone_projects.add(row.milestone.project_id)
            row.delete()
            milestones += 1
        # The milestone itself is not updated, and `mark_search_acl_dirty` no longer finds the
        # row: ask search to refresh the project here.
        mark_projects_dirty(milestone_projects)
    if repeating:
        from origin.services.task_repeats import assignee_left

        assignee_left(repeating)
    return {"tasks": tasks, "milestones": milestones}


def withdraw_join_requests(team_id, user_id, *, project_id=None) -> int:
    """Close the join requests the person sent that are still pending, so approving one
    later cannot put them back. For a team removal that is every request into the team
    (the team itself, its projects, its group chats); for a project removal only the
    requests for that project. Returns how many."""
    qs = _pending_requests(team_id, user_id)
    if project_id is not None:
        # The id was stored as a number by some senders and a string by others.
        qs = qs.filter(item_type=_PROJECT_JOIN).filter(
            Q(item_optionals__project_id=project_id) | Q(item_optionals__project_id=str(project_id))
        )
    return _close(qs)


def withdraw_group_join_requests(team_id, user_id, channel_id) -> int:
    """The same for one group chat the person leaves or is removed from."""
    qs = _pending_requests(team_id, user_id).filter(item_type=_GROUP_JOIN)
    # The id is stored as the sender's client spelled it, so it is compared as a UUID.
    ids = [
        item_id
        for item_id, optionals in qs.values_list("item_id", "item_optionals")
        if isinstance(optionals, dict) and as_uuid(optionals.get("gm_id")) == as_uuid(channel_id)
    ]
    return _close(qs.filter(item_id__in=ids))


def withdraw_requests_on_project_exit(team_id, user_id, *project_ids) -> int:
    """What leaving or being removed from projects withdraws: those projects' requests, or, for a
    guest who has no other project in the team, every request into the team. Projects lost
    together are named together, so that none of them counts as one the person keeps."""
    from origin.models.project.prj_models import ProjectMembers
    from origin.views.utils.scope_guards import is_team_member

    stays = (
        is_team_member(team_id, user_id)
        or ProjectMembers.objects.filter(
            project__team_id=team_id, project__is_deleted=False, attendee_id=user_id
        )
        .exclude(project_id__in=project_ids)
        .exists()
    )
    if not stays:
        return withdraw_join_requests(team_id, user_id)
    return sum(withdraw_join_requests(team_id, user_id, project_id=p) for p in project_ids)


def with_pending_requests(team_ids, user_ids) -> set[str]:
    """Which of `user_ids` have any join request pending in `team_ids`, in one query. For a caller
    with a whole roster to close requests for, most of whom have none."""
    return {
        str(sender_id)
        for sender_id in InboxItems.objects.filter(
            team_id__in=team_ids,
            sender_id__in=user_ids,
            request_status="pending",
            item_type__in=_JOIN_REQUEST_TYPES,
        ).values_list("sender_id", flat=True)
    }


def _pending_requests(team_id, user_id):
    return InboxItems.objects.filter(
        team_id=team_id,
        sender_id=user_id,
        request_status="pending",
        item_type__in=_JOIN_REQUEST_TYPES,
    )


def _close(qs) -> int:
    """Close the pending requests in `qs`. Returns how many.

    A withdrawn card has no buttons and no unread dot, so it is marked read too: left unread,
    the receiver's Inbox badge would keep counting it (MIP-2625). `update()` runs neither
    `auto_now` nor `post_save`, so `ts_updated_at` is set here (the delta sync is bounded by it)
    and each receiver is told their Inbox changed."""
    rows = list(qs.values_list("item_id", "receiver_id", "team_id"))
    if not rows:
        return 0
    # Still `pending` at the write: one answered since it was read keeps its answer.
    updated = qs.filter(item_id__in=[item_id for item_id, _, _ in rows]).update(
        request_status="rejected", is_read=True, ts_updated_at=timezone.now()
    )
    for receiver_id, receiving_team_id in {(r, t) for _, r, t in rows if r is not None}:
        realtime_push.push_inbox_changed(receiver_id, receiving_team_id)
    return updated


def memberships_in_team(team_id, user_id) -> tuple[list[int], list[tuple[int, str]]]:
    """(project ids, [(channel kind, channel id)]) the person is in within the team, read BEFORE
    a removal deletes the rows, for the live socket cut-off (`push_membership_removed`)."""
    from origin.models.chat.unified_models import ChannelMember
    from origin.models.project.prj_models import ProjectMembers

    projects = list(
        ProjectMembers.objects.filter(team_id=team_id, attendee_id=user_id).values_list(
            "project_id", flat=True
        )
    )
    channels = [
        (int(kind), str(cid))
        for kind, cid in ChannelMember.objects.filter(
            channel__team_id=team_id, user_id=user_id, is_deleted=False
        ).values_list("channel__kind", "channel_id")
    ]
    return projects, channels


def memberships_ended(channels, user_id) -> list[tuple[int, str]]:
    """Of `channels` (`memberships_in_team`), the ones the person no longer has a row on, asked
    after the removal: a direct chat that stays with them is not one they lost (MIP-3736)."""
    from origin.models.chat.unified_models import ChannelMember

    kept = {
        str(c)
        for c in ChannelMember.objects.filter(
            user_id=user_id, channel_id__in=[cid for _, cid in channels], is_deleted=False
        ).values_list("channel_id", flat=True)
    }
    return [(kind, cid) for kind, cid in channels if cid not in kept]


def mark_search_acl_dirty(team_id, user_id) -> None:
    """Ask search to refresh the projects whose tasks the person is on.

    Their membership rows already mark the projects they WERE members of; this covers the
    others: a project where they only appeared as assignee or reporter (of a task, or as an
    assignee of a milestone), or that they own without a member row. Best-effort, like every
    ACL mark."""
    from origin.models.project.prj_models import ProjectMaster
    from origin.models.task.milestone_models import MilestoneAssignees
    from origin.models.task.task_models import TaskMaster
    from origin.search_engine.acl_dirty import mark_projects_dirty

    ids = set(
        TaskMaster.objects.filter(team_id=team_id, is_deleted=False)
        .filter(Q(assignee_id=user_id) | Q(reporter_id=user_id))
        .exclude(project_id__isnull=True)
        .values_list("project_id", flat=True)
        .distinct()
    )
    # And the projects they OWN: the owner is on a task's search ACL with no member row of their
    # own (MIP-1591), so a project they own and are not listed on is not marked by the rows.
    ids.update(
        ProjectMaster.objects.filter(team_id=team_id, owner_id=user_id).values_list(
            "project_id", flat=True
        )
    )
    ids.update(
        MilestoneAssignees.objects.filter(user_id=user_id, milestone__team_id=team_id)
        .exclude(milestone__project_id__isnull=True)
        .values_list("milestone__project_id", flat=True)
    )
    mark_projects_dirty(list(ids))


def clean_up_after_removal(team_id, user_id, *, project_id=None, unassign: bool) -> dict[str, int]:
    """Everything that follows a removal. `project_id` narrows it to one project."""
    out = {"tasks": 0, "milestones": 0}
    if unassign:
        out = unassign_open_work(team_id, user_id, project_id=project_id)
    if project_id is None:
        withdraw_join_requests(team_id, user_id)
    else:
        withdraw_requests_on_project_exit(team_id, user_id, project_id)
    mark_search_acl_dirty(team_id, user_id)
    if project_id is None:
        # Leaving the TEAM: their connected AI apps stop listing it now, not within the hour.
        from origin.models.common.user_models import CustomUser
        from origin.services.mcp_connections import prune_user_connections

        user = CustomUser.objects.filter(id=user_id).first()
        if user is not None:
            prune_user_connections(user)
    return out


def active_team_member_ids(team_id, candidates: Iterable) -> set[str]:
    """Which of `candidates` are current members of the team (or its owner).

    The search ACL lists a task's assignee and reporter even outside the project; that
    stays, but only for someone still on the team."""
    from origin.models.common.team_models import TeamMaster

    ids = {str(c) for c in candidates if c}
    if not ids:
        return set()
    live = {
        str(a)
        for a in TeamMembers.objects.filter(
            team_id=team_id, attendee_id__in=ids, is_deleted=False
        ).values_list("attendee_id", flat=True)
    }
    owner = TeamMaster.objects.filter(team_id=team_id).values_list("owner_id", flat=True).first()
    if owner is not None and str(owner) in ids:
        live.add(str(owner))
    return live
