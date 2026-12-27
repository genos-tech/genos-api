""" "Not the same" on two tasks that look like one piece of work (MIP-4097).

The answer changes neither task. It is remembered for the pair, for everyone in the project, so the
tidy report does not name the two again. Whoever can open both tasks (the people who can edit them)
may say it and take it back.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db.models import Q

from origin.models.task.task_models import TaskMaster
from origin.models.task.tidy_models import TaskNotSame
from origin.views.utils.scope_guards import can_access_task


class PairNotFound(Exception):
    """One of the two is not a task this person can open, or the two are not a pair. One answer
    for all of it, so that nothing is said about a task they cannot see."""


def _pair(user_id: Any, task_id: Any, other_id: Any) -> tuple[int, int]:
    ids = [task_id, other_id]
    if any(isinstance(i, bool) or not isinstance(i, int) for i in ids) or task_id == other_id:
        raise PairNotFound
    if not all(0 < i < 2**63 and can_access_task(i, user_id) for i in ids):
        raise PairNotFound
    # Only two tasks of one project are ever offered as a pair.
    if TaskMaster.objects.filter(task_id__in=ids).values("project_id").distinct().count() != 1:
        raise PairNotFound
    return min(ids), max(ids)


def say_not_same(user_id: Any, task_id: Any, other_id: Any) -> None:
    low, high = _pair(user_id, task_id, other_id)
    TaskNotSame.objects.get_or_create(
        task_low_id=low, task_high_id=high, defaults={"said_by_id": user_id}
    )


def take_back(user_id: Any, task_id: Any, other_id: Any) -> None:
    low, high = _pair(user_id, task_id, other_id)
    TaskNotSame.objects.filter(task_low_id=low, task_high_id=high).delete()


def not_same(task_ids: Iterable[int]) -> set[tuple[int, int]]:
    """The answered pairs with one of these tasks, as (lower id, higher id)."""
    ids = list(task_ids)
    return set(
        TaskNotSame.objects.filter(Q(task_low_id__in=ids) | Q(task_high_id__in=ids)).values_list(
            "task_low_id", "task_high_id"
        )
    )
