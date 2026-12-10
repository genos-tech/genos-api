"""What the project chat's filter needs to know about each task card (MIP-3053).

The project chat (PM) shows one card per task or milestone. Its filter narrows those cards: to the
ones the viewer is involved in, to the ones still open, or by the same fields the task table
filters on (status, priority, tags, milestone, sprint, assignee, effort). The facts are the TASK's,
not the message's: a collaborator being added, a tag being changed or a parent being closed
rewrites no card, so the messages delta never re-sends them and they cannot ride on the messages.
This answers them in a fixed number of queries, however many cards the chat holds.

`mine` is the viewer's roles in each task, the roles `comments_for_me` already calls "involved",
named so that the client can let the viewer pick which ones count:

  * assignee: the task's assignee, or any assignee of the milestone a backing task stands for (a
    milestone copies only its first assignee onto the task row);
  * reporter;
  * collaborator;
  * commenter: a live task comment of theirs, or a reply of theirs under the task's card;
  * mentioned: @mentioned in a comment or reply under the card, or in the task's description.

`assigneeIds` is everyone the task counts as assigned to: its assignee, and for a milestone every
assignee of the milestone, which the filter's Assignee choice needs.

A task's own `effectiveStatus` reads the closed-ancestor rule (`task_ancestry`): a task under a
Closed, Rejected or Deleted parent or milestone reads as that. Closing a parent changes no child
row, so this value is a snapshot: the client re-reads it when any card changes.

Only cards of THIS chat's project, only live ones, and only for someone who reads the project: the
same people the chat's messages already reach, so nothing is shown that the cards do not.
"""

from __future__ import annotations

from origin.models.chat.unified_models import Activity, ActivityType, Channel, Message
from origin.models.task.milestone_models import MilestoneAssignees
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import task_ancestry
from origin.views.utils.scope_guards import task_reader_ids

ROLE_ASSIGNEE = "assignee"
ROLE_REPORTER = "reporter"
ROLE_COLLABORATOR = "collaborator"
ROLE_COMMENTER = "commenter"
ROLE_MENTIONED = "mentioned"
ROLES = (ROLE_ASSIGNEE, ROLE_REPORTER, ROLE_COLLABORATOR, ROLE_COMMENTER, ROLE_MENTIONED)

# `Activity.surface_type` of a comment or mention on a task's body (the legacy chat_type namespace).
_SURFACE_TASK_BODY = 5


def _tag_names(raw) -> list[str]:
    """The names of a task's tags. `TaskMaster.tags` is a list of `{tagName, tagColor}` objects (the
    table's `concatTags` is built from the names), and the filter matches by name."""
    if not isinstance(raw, list):
        return []
    return [
        tag["tagName"]
        for tag in raw
        if isinstance(tag, dict) and isinstance(tag.get("tagName"), str) and tag["tagName"]
    ]


def _int_ids(raw) -> set[int]:
    """The ints among `raw`: a JSON `meta.taskId` may be a number or a numeric string."""
    found: set[int] = set()
    for value in raw:
        try:
            found.add(int(value))
        except (TypeError, ValueError):
            continue
    return found


def _assignees(task_ids: list[int], rows: dict[int, dict]) -> dict[int, list[str]]:
    """`{task_id: [user ids]}`: the task's assignee, and every assignee of the milestone it backs
    (the backing task copies only the first). One query, in a fixed order."""
    found: dict[int, list[str]] = {task_id: [] for task_id in task_ids}
    for task_id, row in rows.items():
        if row["assignee_id"] is not None:
            found[task_id].append(str(row["assignee_id"]))
    for task_id, user_id in (
        MilestoneAssignees.objects.filter(
            milestone__task_id__in=task_ids, milestone__is_deleted=False
        )
        .order_by("ts_created_at", "pk")
        .values_list("milestone__task_id", "user_id")
    ):
        if task_id in found and str(user_id) not in found[task_id]:
            found[task_id].append(str(user_id))
    return found


def _roles(channel: Channel, me: str, task_ids: list[int], rows: dict[int, dict]):
    """`{task_id: {roles}}` for the viewer: one query per kind of involvement."""
    roles: dict[int, set[str]] = {task_id: set() for task_id in task_ids}
    for task_id, row in rows.items():
        if row["assignee_id"] is not None and str(row["assignee_id"]) == me:
            roles[task_id].add(ROLE_ASSIGNEE)
        if row["reporter_id"] is not None and str(row["reporter_id"]) == me:
            roles[task_id].add(ROLE_REPORTER)

    def add(role: str, found) -> None:
        for task_id in found:
            if task_id in roles:
                roles[task_id].add(role)

    add(
        ROLE_ASSIGNEE,
        MilestoneAssignees.objects.filter(
            user_id=me, milestone__task_id__in=task_ids, milestone__is_deleted=False
        ).values_list("milestone__task_id", flat=True),
    )
    add(
        ROLE_COLLABORATOR,
        TaskMaster.collaborators.through.objects.filter(
            customuser_id=me, taskmaster_id__in=task_ids
        ).values_list("taskmaster_id", flat=True),
    )
    add(
        ROLE_COMMENTER,
        TaskComments.objects.filter(
            task_id__in=task_ids, sender_id=me, is_deleted=False
        ).values_list("task_id", flat=True),
    )
    # A reply typed under the card is not stored as a task comment; a comment's own copy is also
    # a reply of the commenter's, so both ways of commenting are read here.
    add(
        ROLE_COMMENTER,
        Message.objects.filter(
            channel=channel,
            sender_id=me,
            is_thread_reply=True,
            deleted_at__isnull=True,
            thread_root__task_id__in=task_ids,
        ).values_list("thread_root__task_id", flat=True),
    )
    # A task's own card @-mentions its assignee, so only a reply under the card counts among the
    # messages; the task's description is its own surface.
    add(
        ROLE_MENTIONED,
        Activity.objects.filter(
            recipient_id=me,
            team_id=channel.team_id,
            activity_type=ActivityType.MENTION,
            message__channel=channel,
            message__is_thread_reply=True,
            message__thread_root__task_id__in=task_ids,
        ).values_list("message__thread_root__task_id", flat=True),
    )
    add(
        ROLE_MENTIONED,
        _int_ids(
            Activity.objects.filter(
                recipient_id=me,
                team_id=channel.team_id,
                activity_type=ActivityType.MENTION,
                surface_type=_SURFACE_TASK_BODY,
            ).values_list("meta__taskId", flat=True)
        ),
    )
    return roles


def card_facets(channel: Channel, user) -> list[dict]:
    """The facts of every task that has a live card in the project chat `channel`, for `user`.

    `channel` is a project chat the caller already verified `user` belongs to. Empty for a chat
    that is not tied to a project, or when `user` does not read the project (a person who is in
    the chat without being on the project: the chat's rule, the cards and these facts agree).
    """
    project_id = channel.project_id
    if project_id is None:
        return []
    me = str(user.id)
    if me not in task_reader_ids(project_id, None, None, [me], team_id=channel.team_id):
        return []

    cards = Message.objects.filter(
        channel=channel,
        task_id__isnull=False,
        is_thread_reply=False,
        deleted_at__isnull=True,
    ).values("task_id")
    rows = {
        row["task_id"]: row
        for row in TaskMaster.objects.filter(
            task_id__in=cards,
            project_id=project_id,
            team_id=channel.team_id,
            is_deleted=False,
            is_init_task=False,
        ).values(
            "task_id",
            "is_milestone",
            "status",
            "custom_status_id",
            "priority",
            "effort_level",
            "tags",
            "milestone_id",
            "sprint_id",
            "assignee_id",
            "reporter_id",
            "due_date",
        )
    }
    if not rows:
        return []
    task_ids = sorted(rows)
    effective = task_ancestry.effective_statuses(task_ids, channel.team_id)
    roles = _roles(channel, me, task_ids, rows)
    assignees = _assignees(task_ids, rows)

    facets = []
    for task_id in task_ids:
        row = rows[task_id]
        read = effective.get(task_id)
        facets.append(
            {
                "taskId": task_id,
                "isMilestone": bool(row["is_milestone"]),
                "status": row["status"],
                "customStatusId": row["custom_status_id"],
                "effectiveStatus": read.status if read is not None else row["status"],
                "priority": row["priority"],
                "effortLevel": row["effort_level"],
                "tags": _tag_names(row["tags"]),
                "milestoneId": row["milestone_id"],
                "sprintId": row["sprint_id"],
                "assigneeIds": assignees[task_id],
                "dueDate": row["due_date"].isoformat() if row["due_date"] else None,
                "mine": [role for role in ROLES if role in roles[task_id]],
            }
        )
    return facets
