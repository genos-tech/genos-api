"""The quiet line under the title of a new task: "Looks like DEMO-12 ..." (MIP-4098).

It is asked for while somebody types, so it is words only (`services.task_duplicates`): no model, no
credits, and at most one task. It never stops the task from being made.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings

from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.services.task_duplicates import find_same_work, title_key
from origin.services.task_organize_suggestions import with_ancestors

#: The longest title a task can have. A longer text is cut, so it costs no more to read.
MAX_TITLE = 255
#: Matches read, so that one is left when the closest is the task the new one goes under.
_PER_TITLE = 5


def enabled() -> bool:
    return bool(settings.TASK_TITLE_HINT_ENABLED)


def hint_for_title(
    *,
    project_id: int,
    team_id: str,
    title: str,
    parent_task_id: int | None = None,
    milestone_id: int | None = None,
) -> dict[str, Any] | None:
    """The task or milestone of this project that is very likely the same work as `title`, or None.
    Where the new task goes (its parent, its milestone and all above them) is never named.

    The caller must have checked that the reader may see the project.
    """
    title = title[:MAX_TITLE]
    # "Add", "The", "2": no word yet that says which job, and half the project would be read.
    if not title_key(title).weights:
        return None
    found = find_same_work(
        project_id=project_id, team_id=team_id, titles=[title], per_title=_PER_TITLE
    )[0]
    if found and (parent_task_id or milestone_id):
        above = with_ancestors(project_id, [parent_task_id, _row_of(project_id, milestone_id)])
        found = [match for match in found if match["task_id"] not in above]
    if not found:
        return None
    best = found[0]
    row = (
        TaskMaster.objects.filter(task_id=best["task_id"], is_deleted=False)
        .values("is_milestone", "custom_status_id")
        .first()
    )
    if row is None:
        return None
    return {
        "taskId": best["task_id"],
        "displayId": best["display_id"],
        "title": best["title"],
        "status": best["status"],
        "customStatusId": row["custom_status_id"],
        "isMilestone": row["is_milestone"],
    }


def _row_of(project_id: int, milestone_id: int | None) -> int | None:
    """The task row that stands for a milestone."""
    if not milestone_id:
        return None
    return (
        MilestoneMaster.objects.filter(milestone_id=milestone_id, project_id=project_id)
        .values_list("task_id", flat=True)
        .first()
    )
