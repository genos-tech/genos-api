"""A repeating project task (MIP-4105): "on the 25th of every month, make this task again".

`TaskRepeat` is the rule. The tasks it made, and the one it was set on, point at it
(`TaskMaster.repeat`, with `repeat_date`: the date each one is for). The logic is
`origin.services.task_repeats`.

A stopped rule keeps its row, so its tasks keep saying which repeat they came from; every reader
treats it as none.
"""

from __future__ import annotations

from django.db import models
from django.utils import timezone

from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMaster

__all__ = ["TaskRepeat"]


class TaskRepeat(models.Model):
    class State(models.TextChoices):
        ACTIVE = "active", "Active"
        PAUSED = "paused", "Paused"
        STOPPED = "stopped", "Stopped"

    class Frequency(models.TextChoices):
        DAILY = "daily", "Every day"
        WEEKDAYS = "weekdays", "Monday to Friday"
        WEEKLY = "weekly", "On chosen days of the week"
        MONTHLY = "monthly", "On a day of the month"

    class PausedReason(models.TextChoices):
        MANUAL = "manual", "By a person"
        TOO_MANY_OPEN = "too_many_open", "Too many of its tasks are open"
        NO_TASKS = "no_tasks", "All its tasks were deleted or moved"
        PLAN = "plan", "The owner's plan does not include it"
        NO_OWNER = "no_owner", "Nobody can create tasks for it"

    project = models.ForeignKey(
        ProjectMaster, on_delete=models.CASCADE, related_name="task_repeats", to_field="project_id"
    )
    # The new tasks are made in this person's name and count in their monthly number. When they
    # can no longer make tasks here, the project's owner takes over.
    owner = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, null=True, related_name="owned_task_repeats"
    )
    frequency = models.CharField(max_length=10, choices=Frequency.choices)
    # Weekly only: 0 (Monday) to 6 (Sunday).
    weekdays = models.JSONField(default=list, blank=True)
    # Monthly only: 1 to 31. A shorter month uses its last day.
    month_day = models.PositiveSmallIntegerField(null=True, blank=True)
    # How many days before its date a task is made.
    days_before = models.PositiveSmallIntegerField(default=0)
    # Where "today" is: the time zone of the person who set it, at that moment.
    time_zone = models.CharField(max_length=64)

    state = models.CharField(max_length=10, choices=State.choices, default=State.ACTIVE)
    paused_reason = models.CharField(
        max_length=16, choices=PausedReason.choices, blank=True, default=""
    )
    # The date of the next task and the moment it is made. Null unless active.
    next_date = models.DateField(null=True, blank=True)
    next_run_at = models.DateTimeField(null=True, blank=True)

    ts_created_at = models.DateTimeField(auto_now_add=True)
    # When what a task list shows of it last changed. Not moved by the making of a task.
    ts_changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(
                fields=["next_run_at"],
                name="taskrepeat_due_idx",
                condition=models.Q(state="active"),
            ),
            models.Index(fields=["project", "state"], name="taskrepeat_project_idx"),
        ]
