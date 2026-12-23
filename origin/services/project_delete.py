"""Deleting a project: what the page and the agent share (MIP-882).

A project delete is hard and cascades. Its tasks (with their comments, attachments and
notes), milestones, sprints, members and tags go with it, and there is no undo. The page
puts a confirm dialog in front of that; an agent has no dialog, so its tool asks for the
project's name as well (see `delete_project`).

Chat history outlives the project. Every project has a chat channel, `Channel.project` is
PROTECT, and `Message.channel` is PROTECT too, deliberately, so a project can't be deleted
while its channel still points at it and the channel can't be hard-deleted without losing
messages. The way through is to soft-delete the channel and let go of the project: the
channel leaves every sidebar, its messages stay on disk, and nobody can open them.

Who may delete (the owner) is checked by the caller: the page's view, the tool.
"""

from __future__ import annotations

import logging
import uuid

from django.db import transaction
from django.db.models import Q

from origin.models.chat.unified_models import Channel, ChannelKind, Message
from origin.models.common.inbox_models import InboxItems
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_models import TaskMaster
from origin.services import collab_push, huddles, thread_summary_cleanup
from origin.services.activity_suppression import suppress_task_activity
from origin.services.chat_note_access import revoke_membership_roles
from origin.services.note_delete import forget_deleted_notes, forget_note_attachments
from origin.services.note_satellites import batched_note_cleanup
from origin.services.realtime_push import push_memberships_removed
from origin.services.task_files import remove_after_commit, stored_files_of_tasks
from origin.services.workspace_changes import record as record_workspace_change
from origin.views.utils.note_role import NOTE_TYPE_TASK

logger = logging.getLogger(__name__)


def project_contents(project: ProjectMaster) -> dict[str, int]:
    """How much a delete would take with it, for the person to read."""
    pid = project.project_id
    return {
        "tasks": TaskMaster.objects.filter(project=pid).count(),
        "milestones": MilestoneMaster.objects.filter(project=pid).count(),
        "sprints": Sprint.objects.filter(project=pid).count(),
        "members": ProjectMembers.objects.filter(project=pid).count(),
    }


def _revoke_chat_note_roles(project: ProjectMaster) -> None:
    """End the roles the project's membership wrote on its chat's notes (MIP-1500).

    The `ProjectMembers` `post_delete` receiver does this for one member who leaves, but it finds
    the chat through `Channel.project`, and by the time the cascade removes the members the chat
    has been detached from the project. So it is done here, per member, while the chat can still
    be found. Same rule as leaving (`revoke_membership_roles`): rows written while the person was
    a member go, an explicit share the owner made to someone outside the project stays.
    """
    channel_ids = list(
        Channel.objects.filter(project=project, kind=ChannelKind.PM).values_list("id", flat=True)
    )
    if not channel_ids:
        return
    members = list(
        ProjectMembers.objects.filter(project=project, attendee_id__isnull=False).values_list(
            "attendee_id", "ts_joined_at"
        )
    )
    for channel_id in channel_ids:
        for attendee_id, joined_at in members:
            revoke_membership_roles(user_id=attendee_id, channel_id=channel_id, joined_at=joined_at)


def _reminded_message_ids(team_id, channel_ids, task_ids) -> list:
    """The messages of this project that the team's reminder cards quote. Read from the cards,
    not from `MessageReminder`: a card can outlive its reminder row. Call before the delete,
    which unsets `Message.task`."""
    from origin.services.message_reminders import ITEM_TYPE_MESSAGE_REMINDER

    quoted = set()
    for value in InboxItems.objects.filter(
        team_id=team_id, item_type=ITEM_TYPE_MESSAGE_REMINDER
    ).values_list("item_optionals__message_id", flat=True):
        try:
            quoted.add(uuid.UUID(str(value)))
        except ValueError:
            continue  # a to-do or task reminder card names no message
    return list(
        Message.objects.filter(
            Q(channel_id__in=channel_ids) | Q(task_id__in=task_ids), id__in=quoted
        ).values_list("id", flat=True)
    )


def delete_project(project: ProjectMaster) -> None:
    # Atomic because ATOMIC_REQUESTS is off: without it a failure between the two
    # statements would strand a detached channel against a live project, and the revoke
    # must not outlive a delete that failed.
    with transaction.atomic():
        # Read BEFORE the delete: afterwards nothing names what the project held.
        task_ids = list(
            TaskMaster.objects.filter(project=project).values_list("task_id", flat=True)
        )
        milestone_ids = list(
            MilestoneMaster.objects.filter(project=project).values_list("milestone_id", flat=True)
        )
        chats = list(Channel.objects.filter(project=project).values_list("id", "kind"))
        # Who loses it, for the live notice below (MIP-2710). The owner may hold no row.
        member_ids = set(
            ProjectMembers.objects.filter(project=project, attendee_id__isnull=False).values_list(
                "attendee_id", flat=True
            )
        ) | ({project.owner_id} - {None})
        team_id, project_id = project.team_id, project.project_id
        _revoke_chat_note_roles(project)
        Channel.objects.filter(project=project).update(is_deleted=True, project=None)
        # The project chat's cached thread summaries hold its text and key it by a bare uuid, so
        # nothing cascades to them (MIP-1802). Their search chunks go with `_forget_search`.
        thread_summary_cleanup.forget_channels([channel_id for channel_id, _kind in chats])
        # The project's task notes go with it (by the project and by their task), and so must
        # what other people hold about them: recents, favorites, mention rows (MIP-1514).
        note_ids = set(
            TaskNoteMaster.objects.filter(project=project).values_list("note_id", flat=True)
        ) | set(
            TaskNoteMaster.objects.filter(task__project=project).values_list("note_id", flat=True)
        )
        # A big project has many notes: their permission/version/summary rows go in one pass
        # (MIP-1517), not three statements per note.
        forget_note_attachments(NOTE_TYPE_TASK, note_ids)  # before the notes cascade away
        # The tasks' own attachment and body-image files (MIP-1824): named by their rows only until
        # the delete below, so they are read here, in one pass, and removed after the commit.
        task_files, _kept = stored_files_of_tasks(task_ids)
        # Under `suppress_task_activity`: deleting a task that blocks another one (a starter
        # project has one) makes the dependency's delete signal re-derive the blocked task's
        # status, and the "status changed" activity row that writes lands after Django has
        # collected the cascade, so it names a task and a project that are gone and the COMMIT
        # fails on the deferred foreign key. The project's history goes with it anyway.
        # Recorded before the delete, in the same transaction: the row keeps the project's id and
        # no FK, so it outlives the project row (the team's log still says who deleted it).
        record_workspace_change(
            team_id=project.team_id,
            project_id=project.project_id,
            entity_kind="project",
            entity_id=project.project_id,
            action="delete",
        )
        # A fired reminder's card quotes what it was about: the task's title (MIP-3058), or the
        # text of a comment or chat message (MIP-3068). Imported here: the purge module imports
        # from this one.
        from origin.services.deleted_task_purge import erase_notification_traces

        message_ids = _reminded_message_ids(
            team_id, [channel_id for channel_id, _kind in chats], task_ids
        )
        erase_notification_traces([], message_ids, task_ids=task_ids)
        with batched_note_cleanup(), suppress_task_activity():
            project.delete()
        forget_deleted_notes(NOTE_TYPE_TASK, note_ids)
        collab_push.forget_task_bodies_after_commit(task_ids)  # MIP-1937
        remove_after_commit(task_files, family="task")
        # Their open apps leave the rooms and refresh their lists, as for a removal.
        push_memberships_removed(
            [
                {
                    "user_id": user_id,
                    "team_id": team_id,
                    "scope": "project",
                    "project_ids": [project_id],
                    "channels": [(kind, channel_id) for channel_id, kind in chats],
                }
                for user_id in sorted(member_ids, key=str)
            ]
        )
        huddles.end_after_commit(channel_id__in=[channel_id for channel_id, _kind in chats])
        # After the commit, so a delete that rolls back never touches the index.
        transaction.on_commit(
            lambda: _forget_search(task_ids, milestone_ids, note_ids, chats), robust=True
        )


def _forget_search(task_ids, milestone_ids, note_ids, chats) -> None:
    """Drop the search chunks of what the delete took: tasks (and their comments), milestones, task
    notes (and their summaries) and the project chat. Best-effort and never raises: a failed purge
    must not undo or fail a delete that has committed, and the reindex's `sweep_orphans` retries
    whatever this misses (a failed OpenSearch delete keeps its `RagChunk` tracking row).

    A project delete cascades with no hook of its own, so without this a deleted project's tasks
    stayed searchable (Spotlight, the agent, MCP) until the next `opensearch_reindex` pass (MIP-1734).
    One call for the rows named by id, so a big project is one bulk request, not one per task.
    """
    from origin.search_engine.purge import purge_chat, purge_entities

    pairs = [("task", f"task:{task_id}") for task_id in task_ids]
    pairs += [("milestone", f"milestone:{milestone_id}") for milestone_id in milestone_ids]
    for note_id in note_ids:
        pairs.append(("note", f"note:task:{note_id}"))
        pairs.append(("note_summary", f"note_summary:{NOTE_TYPE_TASK}:{note_id}"))
    try:
        if pairs:
            purge_entities(pairs)
    except Exception:  # noqa: BLE001
        logger.exception("Best-effort search purge failed after deleting a project")
    for channel_id, kind in chats:
        purge_chat(channel_id, kind)  # best-effort on its own
