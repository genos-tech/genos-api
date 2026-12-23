"""The read rule of one person's queued notification emails, asked when they are sent (MIP-3559).

`email_notify_tick` sends an outbox row some time after it was written, so it asks here whether
the person can still open what the row is about. The rules are the activity feed's
(`views/chat/activity_views_v3.ActivityListView`), and the people a row is written for:

  * a row of a chat message: a member of the live chat (`channel_scope.chat_member_q`);
  * a row of a task comment in a project chat (`activity_minimal_card.is_comment_row`), or of a
    reply typed under a task's card there, which the task's holders are also told of
    (`v3_activity.thread_participant_ids`): or else a reader of the task;
  * a task-body or note row: the task's or the note's rule
    (`activity_surface_access.unreadable_surface_activity_ids`);
  * a direct @mention written as the minimal card (`activity_minimal_card`) in a task comment, a
    task body or a note, which is for a person who cannot open it: a person of the team, and for
    a comment, whose text the card carries, while the task is there.

A plain message's row has no activity behind it, only the chat in its link, and follows that
chat's rule. The check covers activity rows and plain message rows.

A fixed number of queries for one person, however many rows.
"""

from __future__ import annotations

from typing import Any

from origin.models.chat.unified_models import Activity, ActivityType, Channel, ChannelKind
from origin.models.common.notification_models import EmailNotificationEvent
from origin.models.task.task_models import TaskMaster
from origin.services.activity_minimal_card import (
    is_comment_row,
    minimal_title,
    minimal_url,
    task_reader_pairs,
)
from origin.services.activity_surface_access import unreadable_surface_activity_ids
from origin.services.channel_scope import chat_member_q
from origin.services.live_projects import not_in_gone_project
from origin.services.webpush_dispatch import chat_id_of_url
from origin.views.utils.mention_handler import people_of_team


def _chat_of(row: EmailNotificationEvent) -> Any:
    """The id of the chat whose membership rule covers `row`, else None."""
    act = row.activity
    if act is not None:
        return act.channel_id if act.surface_type is None else None
    if row.inbox_item is None and row.category == "chats":
        return chat_id_of_url(row.url)
    return None


def _in_project_chat(act: Activity) -> bool:
    """Whether the row is a message of a project chat, where a task's comments are mirrored to
    and its holders are told of a reply."""
    return (
        act.message is not None and act.channel is not None and act.channel.kind == ChannelKind.PM
    )


def _task_of(row: EmailNotificationEvent) -> int | None:
    """The task whose readers may also have a chat row, else None."""
    act = row.activity
    if act is None or not _in_project_chat(act):
        return None
    if is_comment_row(act):
        return act.message.task_id
    root = act.message.thread_root
    if act.activity_type == ActivityType.THREAD_REPLY and root is not None:
        return root.task_id
    return None


def _is_minimal_card(row: EmailNotificationEvent) -> bool:
    act = row.activity
    return (
        act is not None
        and act.activity_type == ActivityType.MENTION
        # A mention in a chat message is written for the chat's members: the chat decides.
        and (act.surface_type is not None or (is_comment_row(act) and _in_project_chat(act)))
        and row.url == minimal_url(act.surface_type)
        and row.title == minimal_title(row.actor_name, act.surface_type)
    )


def _cards_still_due(user_id, rows: list[EmailNotificationEvent]) -> set:
    """The ids, among the minimal-card `rows`, still to be sent."""
    teams = {row.activity.team_id for row in rows}
    mine = {t for t in teams if people_of_team([user_id], team_id=t, include_guests=True)}
    # A comment's card quotes the comment; a body or note card has no text.
    quoted = {
        row.id: row.activity.message.task_id
        for row in rows
        if row.activity.surface_type is None and row.activity.message is not None
    }
    live: set = set()
    if quoted:
        live = set(
            TaskMaster.objects.filter(
                not_in_gone_project(), task_id__in=set(quoted.values()), is_deleted=False
            ).values_list("task_id", flat=True)
        )
    return {
        row.id
        for row in rows
        if row.activity.team_id in mine and (row.id not in quoted or quoted[row.id] in live)
    }


def unopenable_row_ids(user_id, rows: list[EmailNotificationEvent]) -> set:
    """The ids, among `user_id`'s outbox `rows`, of those whose chat, task or note they can no
    longer open. Load the rows with `activity__channel`, `activity__message__thread_root` and
    `inbox_item`."""
    lost_surface = unreadable_surface_activity_ids(
        user_id,
        [
            (row.activity.id, row.activity.surface_type, row.activity.meta)
            for row in rows
            if row.activity is not None
        ],
    )
    closed = {row.id for row in rows if row.activity_id in lost_surface}

    chats = {row.id: chat for row in rows if (chat := _chat_of(row)) is not None}
    if chats:
        readable = set(
            Channel.objects.filter(
                chat_member_q(user_id), is_deleted=False, id__in=set(chats.values())
            ).values_list("id", flat=True)
        )
        outside = [row for row in rows if row.id in chats and chats[row.id] not in readable]
        tasks = {row.id: task for row in outside if (task := _task_of(row)) is not None}
        opened = {task for _, task in task_reader_pairs([user_id], set(tasks.values()))}
        closed |= {row.id for row in outside if tasks.get(row.id) not in opened}

    cards = [row for row in rows if row.id in closed and _is_minimal_card(row)]
    if cards:
        closed -= _cards_still_due(user_id, cards)
    return closed
