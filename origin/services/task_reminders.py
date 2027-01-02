"""Task and milestone reminders (MIP-3058): set one, cancel one, fire the due ones.

The same promise `todo_reminders` and `message_reminders` make, about a task. A
milestone is reminded about through its backing task.

* Closing the task does NOT cancel the reminder: the person asked to look at it on
  that day, finished or not. This is the one difference from a to-do.
* It is dropped, unfired, when the task is deleted or the person can no longer open
  it, checked when it fires.
* Firing is idempotent: the inbox item and the `fired_at` stamp are one
  transaction, and the stamp doubles as the claim.

Delivery is Web Push (category `task_reminder`) plus an Inbox item of type 9,
told apart from the other reminders by `item_optionals["kind"]`.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from origin.models.common.inbox_models import InboxItems
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_reminder_models import TaskReminder
from origin.services import notice_titles
from origin.services.reminder_window import (  # noqa: F401 - re-exported for the views
    ReminderWindowError,
    validate_remind_at,
)
from origin.services.reminder_window import warn_if_overdue as _warn_if_overdue
from origin.services.webpush_dispatch import schedule_push_for_reminder
from origin.views.utils.scope_guards import can_access_task, is_project_member

logger = logging.getLogger(__name__)

# `InboxItems.item_type`, shared with the message and to-do reminders.
ITEM_TYPE_REMINDER = 9
REMINDER_KIND = "task_reminder"
PUSH_CATEGORY = "task_reminder"
# Matches `message_reminders.PREVIEW_MAX`.
PREVIEW_MAX = 140


def may_remind(task, user_id) -> bool:
    """Whoever can read the task. A reminder on a milestone is for its project's members only, so
    its backing task's assignee and reporter do not count on their own."""
    if not can_access_task(task.task_id, user_id):
        return False
    return not task.is_milestone or is_project_member(task.project_id, user_id)


def set_reminder(*, user, task, remind_at):
    """Schedule `user`'s reminder about `task`, replacing a pending one."""
    with transaction.atomic():
        cancel_pending(user=user, task_id=task.task_id)
        return TaskReminder.objects.create(user=user, task=task, remind_at=remind_at)


def cancel_pending(*, user, task_id) -> int:
    """Cancel the user's pending reminder on a task. Returns rows affected."""
    return TaskReminder.objects.filter(
        user=user, task_id=task_id, fired_at__isnull=True, cancelled_at__isnull=True
    ).update(cancelled_at=timezone.now())


def pending_for_user(user):
    """The user's outstanding task reminders, soonest first."""
    return TaskReminder.objects.filter(
        user=user, fired_at__isnull=True, cancelled_at__isnull=True
    ).order_by("remind_at")


def warn_if_overdue(reminders, *, now=None) -> int:
    """The dead-cron canary (see `reminder_window.warn_if_overdue`)."""
    return _warn_if_overdue(reminders, label="task-reminders", now=now, log=logger)


def _truncate(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= PREVIEW_MAX else text[: PREVIEW_MAX - 1].rstrip() + "…"


def _live_milestone_id(task) -> int | None:
    return (
        MilestoneMaster.objects.filter(task_id=task.task_id, is_deleted=False)
        .values_list("milestone_id", flat=True)
        .first()
    )


def _card(task, reminder) -> tuple[dict, dict]:
    """The inbox card's `(item_body, item_optionals)`.

    `item_body` is the English fallback; the optionals carry the facts, so the client
    words the card in the reader's language.
    """
    milestone_id = _live_milestone_id(task) if task.is_milestone else None
    preview = _truncate(f"{task.display_id} · {task.title}")
    if not task.project_id:
        href = "/workspace/tasks"
    elif milestone_id is not None:
        href = f"/workspace/tasks/project/{task.project_id}/milestone/{milestone_id}"
    else:
        href = f"/workspace/tasks/project/{task.project_id}/task/{task.task_id}"
    body = {
        "title": notice_titles.say("reminder_milestone" if task.is_milestone else "reminder_task"),
        "text": preview,
    }
    optionals = {
        "kind": REMINDER_KIND,
        "reminder_id": str(reminder.id),
        "task_id": str(task.task_id),
        "project_id": str(task.project_id) if task.project_id else "",
        "milestone_id": str(milestone_id) if milestone_id is not None else "",
        "is_milestone": bool(task.is_milestone),
        "preview": preview,
        "href": href,
        "remind_at": reminder.remind_at.isoformat(),
        "set_at": reminder.ts_created_at.isoformat(),
    }
    return body, optionals


def _moot_reason(reminder) -> str | None:
    """Why there is nothing to deliver, or None."""
    user = reminder.user
    task = reminder.task
    if user.is_deleted or not user.is_active:
        return "account deleted"
    if task.is_deleted or task.status == "Deleted":
        return "task deleted"
    if not may_remind(task, user.id):
        return "no longer open to this user"
    return None


def fire(reminder, *, now=None) -> bool:
    """Deliver one due reminder. True when it was delivered by this call."""
    now = now or timezone.now()
    reason = _moot_reason(reminder)
    if reason is not None:
        TaskReminder.objects.filter(
            pk=reminder.pk, fired_at__isnull=True, cancelled_at__isnull=True
        ).update(cancelled_at=now)
        logger.info("[task-reminders] retired reminder=%s (%s)", reminder.id, reason)
        return False

    task = reminder.task
    user = reminder.user
    body, optionals = _card(task, reminder)
    team_id = task.project.team_id if task.project_id else task.team_id
    with transaction.atomic():
        claimed = TaskReminder.objects.filter(
            pk=reminder.pk, fired_at__isnull=True, cancelled_at__isnull=True
        ).update(fired_at=now)
        if not claimed:
            return False
        item = InboxItems.objects.create(
            team_id=team_id,
            # The person's own appointment with themselves: they are both ends.
            sender=user,
            receiver=user,
            item_type=ITEM_TYPE_REMINDER,
            item_body=body,
            item_optionals=optionals,
            request_status="",
        )
        schedule_push_for_reminder(
            recipient_id=user.id,
            category=PUSH_CATEGORY,
            title=body["title"],
            body=optionals["preview"],
            url=optionals["href"],
            tag=f"task_reminder:{reminder.id}",
            actor=user,
            team_id=item.team_id,
        )
    logger.info(
        "[task-reminders] fired reminder=%s user=%s inbox_item=%s",
        reminder.id,
        user.id,
        item.item_id,
    )
    return True


def due_reminders(*, now=None, limit=200):
    """Pending reminders whose time has come, oldest due first."""
    now = now or timezone.now()
    return list(
        TaskReminder.objects.filter(
            fired_at__isnull=True, cancelled_at__isnull=True, remind_at__lte=now
        )
        .select_related("user", "task", "task__project")
        .order_by("remind_at")[:limit]
    )


def fire_due(*, now=None, limit=200) -> dict:
    """Fire every due task reminder; same counts as the message and to-do passes."""
    now = now or timezone.now()
    due = due_reminders(now=now, limit=limit)
    fired = skipped = 0
    for reminder in due:
        try:
            if fire(reminder, now=now):
                fired += 1
            else:
                skipped += 1
        except Exception:  # noqa: BLE001 - one bad row must not stall the batch
            logger.exception("[task-reminders] failed to fire reminder=%s", reminder.id)
    max_late = int((now - due[0].remind_at).total_seconds()) if due else 0
    return {"fired": fired, "skipped": skipped, "due": len(due), "max_late_seconds": max_late}
