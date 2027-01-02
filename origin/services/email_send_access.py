"""The read rule of one person's queued notification emails, asked when they are sent (MIP-3559).

`email_notify_tick` sends an outbox row some time after it was written, so it asks here whether
the person can still open what the row is about. The rules are the activity feed's
(`views/chat/activity_views_v3.ActivityListView`), and the people a row is written for:

  * a row of a chat message: a member of the live chat (`channel_scope.chat_member_q`);
  * a row of a task comment in a project chat, or of a reply typed under a task's card there
    (`activity_minimal_card.task_row_ids`): or else a reader of the task;
  * a task-body or note row: the task's or the note's rule
    (`activity_surface_access.unreadable_surface_activity_ids`);
  * a direct @mention written as the minimal card (`activity_minimal_card`) in a task comment, a
    task body or a note, which is for a person who cannot open it: a person of the team, and for
    a comment, whose text the card carries, while the task is there.

A plain message's row has no activity behind it, only the chat in its link, and follows that
chat's rule. A row written from an activity row is sent only while that activity row is there:
a mention taken back or a deleted note takes its waiting email with it, whichever path removed
the row (the outbox's link is set null).

Whoever can open it, a row of a message that has since been deleted is not sent: its title and
body are a copy of what the message said. A plain message's row names no message, so the delete
takes it from the outbox (`email_enqueue.erase_queued_message_emails`), and a row no longer
there when this asks is not sent.

Nor is a row about something a person they block did (`block_effects`).

A fixed number of queries for one person, however many rows.
"""

from __future__ import annotations

from typing import Any

from origin.models.chat.unified_models import ActivityType, Channel
from origin.models.common.notification_models import EmailNotificationEvent
from origin.models.task.task_models import TaskMaster
from origin.services import block_effects, notice_titles
from origin.services.activity_minimal_card import (
    is_comment_row,
    minimal_title,
    minimal_url,
    task_reader_pairs,
    task_row_ids,
)
from origin.services.activity_surface_access import unreadable_surface_activity_ids
from origin.services.channel_scope import chat_member_q
from origin.services.live_projects import not_in_gone_project
from origin.services.webpush_dispatch import chat_id_of_url
from origin.views.utils.mention_handler import people_of_team

#: The categories written with no activity row behind them: a plain message, an inbox item and
#: the one-off notices (`email_enqueue`). A new one-off category is listed here, or it is not
#: sent. A row of any other category is written from an activity row.
_WRITTEN_WITHOUT_AN_ACTIVITY = frozenset({"chats", "inbox", "agent_run_done"})


def _chat_of(row: EmailNotificationEvent) -> Any:
    """The id of the chat whose membership rule covers `row`, else None."""
    act = row.activity
    if act is not None:
        return act.channel_id if act.surface_type is None else None
    if row.inbox_item is None and row.category == "chats":
        return chat_id_of_url(row.url)
    return None


def _is_minimal_card(row: EmailNotificationEvent) -> bool:
    act = row.activity
    return (
        act is not None
        and act.activity_type == ActivityType.MENTION
        # A mention in a chat message is written for the chat's members: the chat decides.
        and (act.surface_type is not None or is_comment_row(act))
        and row.url == minimal_url(act.surface_type)
        # Said in the reader's language when the row was written, whichever that was then.
        and row.title
        in {
            notice_titles.in_language(minimal_title(row.actor_name, act.surface_type), language)
            for language in notice_titles.LANGUAGES
        }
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
    """The ids, among `user_id`'s outbox `rows`, of those not to send: their chat, task or note
    is one they can no longer open, their activity row is gone, or their message is deleted. Load
    the rows with `activity__channel`, `activity__message__thread_root` and `inbox_item`."""
    lost_surface = unreadable_surface_activity_ids(
        user_id,
        [
            (row.activity.id, row.activity.surface_type, row.activity.meta)
            for row in rows
            if row.activity is not None
        ],
    )
    closed = {row.id for row in rows if row.activity_id in lost_surface}
    closed |= {
        row.id
        for row in rows
        if row.activity_id is None and row.category not in _WRITTEN_WITHOUT_AN_ACTIVITY
    }

    chats = {row.id: chat for row in rows if (chat := _chat_of(row)) is not None}
    if chats:
        readable = set(
            Channel.objects.filter(
                chat_member_q(user_id), is_deleted=False, id__in=set(chats.values())
            ).values_list("id", flat=True)
        )
        outside = [row for row in rows if row.id in chats and chats[row.id] not in readable]
        of_activity = task_row_ids(row.activity for row in outside)
        tasks = {
            row.id: of_activity[row.activity_id]
            for row in outside
            if row.activity_id in of_activity
        }
        opened = {task for _, task in task_reader_pairs([user_id], set(tasks.values()))}
        closed |= {row.id for row in outside if tasks.get(row.id) not in opened}

    cards = [row for row in rows if row.id in closed and _is_minimal_card(row)]
    if cards:
        closed -= _cards_still_due(user_id, cards)
    # After the cards: nothing brings a deleted message's row back.
    closed |= {
        row.id
        for row in rows
        if row.activity is not None
        and row.activity.message is not None
        and row.activity.message.deleted_at is not None
    }
    # A delete takes a plain message's row out of the outbox, also after the tick loaded it.
    blocked = block_effects.blocked_ids(user_id)
    if blocked:
        closed |= {r.id for r in rows if r.activity is not None and r.activity.actor_id in blocked}
        items = {r.inbox_item_id: r.id for r in rows if r.inbox_item is not None}
        quiet = block_effects.quiet_inbox_ids(r.inbox_item for r in rows)
        closed |= {items[item_id] for item_id in quiet}
    plain = {
        row.id
        for row in rows
        if row.activity_id is None and row.inbox_item_id is None and row.category == "chats"
    }
    if plain:
        closed |= plain - set(
            EmailNotificationEvent.objects.filter(id__in=plain).values_list("id", flat=True)
        )
    return closed
