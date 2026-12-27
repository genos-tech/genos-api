"""Two tasks a person said are NOT the same work (MIP-4097), so that Genos stops asking. The rules
are in `origin.services.tidy_pairs`."""

from __future__ import annotations

from django.db import models

from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskMaster

__all__ = ["TaskNotSame"]


class TaskNotSame(models.Model):
    """One pair, the lower task id first. The answer is about the two tasks, not about the person:
    everyone in the project gets the same list of what can be tidied."""

    task_low = models.ForeignKey(
        TaskMaster, on_delete=models.CASCADE, related_name="not_same_low", to_field="task_id"
    )
    task_high = models.ForeignKey(
        TaskMaster, on_delete=models.CASCADE, related_name="not_same_high", to_field="task_id"
    )
    # Who said so. Kept when the account goes: the answer still holds.
    said_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="tasks_said_not_same",
        to_field="id",
    )
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task_low", "task_high"], name="task_not_same_unique"),
            models.CheckConstraint(
                condition=models.Q(task_low__lt=models.F("task_high")), name="task_not_same_order"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.task_low_id} is not {self.task_high_id}"
