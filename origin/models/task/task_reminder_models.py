import uuid

from django.db import models

from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskMaster


class TaskReminder(models.Model):
    """ "Remind me about this task at T" (MIP-3058): a due row, drained by the
    `message_reminder_tick` cron like the message and to-do reminders.

    Private to the user who set it. A milestone is reminded about through its
    backing task, so one table covers both. At most one PENDING row per user and
    task: setting again cancels the old one. `fired_at` is both the done stamp and
    the claim (see `MessageReminder`). `remind_at` is UTC, computed client-side.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="task_reminders",
        to_field="id",
    )
    task = models.ForeignKey(
        TaskMaster,
        on_delete=models.CASCADE,
        related_name="reminders",
        to_field="task_id",
    )
    remind_at = models.DateTimeField()
    # Null = still pending. Set when the tick has filed the inbox item.
    fired_at = models.DateTimeField(null=True, blank=True)
    # Null = not cancelled. Set (rather than deleted) so what was asked for survives.
    cancelled_at = models.DateTimeField(null=True, blank=True)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "task"],
                condition=models.Q(fired_at__isnull=True, cancelled_at__isnull=True),
                name="uniq_pending_task_reminder",
            ),
        ]
        indexes = [
            # The tick's only query: pending rows that are due. Partial, so it stays small.
            models.Index(
                fields=["remind_at"],
                condition=models.Q(fired_at__isnull=True, cancelled_at__isnull=True),
                name="task_reminder_due_idx",
            ),
            models.Index(fields=["user", "remind_at"], name="task_reminder_user_idx"),
        ]
