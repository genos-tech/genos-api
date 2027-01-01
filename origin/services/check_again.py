"""The "check again" date of a waiting task (MIP-4216).

No new field and no new place: the date becomes a to-do with a 09:00 reminder in the person's own
list, so it comes up in Today and the Inbox on that day, once. The to-do's first line links the
task, and that block's id (`genos-check-again:<task id>`, which the app keeps on edit) is how it is
found again: the date is moved rather than a second to-do made, and a task that no longer waits
takes its to-do with it (completed, never deleted).
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from django.conf import settings
from django.db import transaction

from origin.models.chat.todo_models import ToDoItem
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.acl import task_acl_user_ids
from origin.services import todo_items, todo_reminders
from origin.services.reminder_input import ReminderInputError, resolve_remind_at
from origin.services.user_time import zone_for_user_id

#: The statuses that wait for something, so have a date to check again.
WAITING = ("Pending", "Blocked")
_MARKER = "genos-check-again:"
_TITLE_MAX = ToDoItem._meta.get_field("title").max_length


def marker(task_id: int) -> str:
    return f"{_MARKER}{task_id}"


def _open_items(user_id: str, task_id: int):
    """The person's unticked check-again to-dos for this task, in any team."""
    return ToDoItem.objects.select_related("group").filter(
        group__user_id=user_id,
        is_completed=False,
        notes__contains=[{"id": marker(task_id)}],
    )


def _first_line(task: TaskMaster) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": "Task: ", "styles": {"italic": True}}]
    name = {"type": "text", "text": str(task.display_id), "styles": {}}
    if task.project_id is None:
        content.append(name)
    else:
        href = (
            f"{settings.FRONTEND_BASE_URL.rstrip('/')}"
            f"/workspace/tasks/project/{task.project_id}/task/{task.task_id}"
        )
        content.append({"type": "link", "href": href, "content": [name]})
    return {
        "id": marker(task.task_id),
        "type": "paragraph",
        "props": {"textColor": "default", "textAlignment": "left", "backgroundColor": "default"},
        "content": content,
        "children": [],
    }


def _empty_line() -> dict[str, Any]:
    """BlockNote's trailing sentinel, so the notes open ready to type in."""
    return {"id": str(uuid.uuid4()), "type": "paragraph", "content": [], "children": []}


def schedule(*, user_id: str, team_id: str, task: TaskMaster, day: date) -> dict[str, Any]:
    """Put (or move) the person's to-do for `task` on `day`, with its reminder. No reminder when
    09:00 of that day has passed already: the to-do is on today's list by then."""
    try:
        remind_at = resolve_remind_at(remind_at=day.isoformat(), zone=zone_for_user_id(user_id))
    except ReminderInputError:
        remind_at = None
    moved = None
    with transaction.atomic():
        item = _open_items(user_id, task.task_id).filter(group__team_id=team_id).first()
        done = "added" if item is None else "moved"
        if item is None:
            item = ToDoItem.objects.create(
                group=todo_items.get_or_create_group(team_id, user_id, day),
                title=f"Check again: {task.display_id} {task.title or ''}".strip()[:_TITLE_MAX],
                notes=[_first_line(task), _empty_line()],
            )
            todo_items.recompute_group_completion(item.group_id)
        elif item.group.local_date == day:
            done = "unchanged"
        else:
            moved = todo_items.save_item(item, move_to=day)
        if remind_at is None:
            todo_reminders.cancel_pending(item=item)
        else:
            todo_reminders.set_reminder(item=item, remind_at=remind_at)
    if moved is not None:
        moved.purge_stale_chunks()  # after the commit: it talks to the search engine
    return {
        "date": day.isoformat(),
        "todo": done,
        "reminder": remind_at is not None,
    }


def _complete(item: ToDoItem) -> None:
    todo_items.apply_completion(item, True)
    todo_items.save_item(item)


def retire(*, user_id: str, task_id: int) -> int:
    """Tick off the person's open check-again to-dos of a task that no longer waits."""
    items = list(_open_items(user_id, task_id))
    for item in items:
        _complete(item)
    return len(items)


def retire_if_moot(item: ToDoItem) -> bool:
    """At the moment its reminder is due: tick off a check-again to-do whose task was resumed or
    finished by any other way (the app, a merged PR). True when it did."""
    first = item.notes[0] if isinstance(item.notes, list) and item.notes else None
    block_id = str(first.get("id") or "") if isinstance(first, dict) else ""
    task_id = block_id.removeprefix(_MARKER)
    if task_id == block_id or not task_id.isdigit():
        return False
    # The block id is text a person can write, so only a task the to-do's owner may read, in the
    # to-do's team, is looked at: another one must not be told apart by what happens here.
    task = TaskMaster.objects.filter(task_id=int(task_id), team_id=item.group.team_id).first()
    if task is None or str(item.group.user_id) not in task_acl_user_ids(
        task.project_id, task.assignee_id, task.reporter_id
    ):
        return False
    if task.status in WAITING and not task.is_deleted:
        return False
    with transaction.atomic():
        # Read again under a lock: the reminder run holds a copy it loaded with the whole batch.
        fresh = ToDoItem.objects.select_for_update().select_related("group").get(pk=item.pk)
        if not fresh.is_completed:
            _complete(fresh)
    return True
