"""A person's ask of their own AI app, typed in a task comment (MIP-4335).

The comment is an ordinary task comment with an "AI app" mention in it. This row keeps the words the
person typed and what happened to them. It is made only by `services/ai_asks` from a comment a
signed-in person typed in Genos, never from an AI app's or a key's write.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskMaster


class TaskAiAsk(models.Model):
    team = models.ForeignKey(TeamMaster, on_delete=models.CASCADE, to_field="team_id")
    task = models.ForeignKey(
        TaskMaster, on_delete=models.CASCADE, related_name="ai_asks", to_field="task_id"
    )
    # The comment that holds the ask (TaskComments.comment_id is per task).
    comment_id = models.IntegerField()
    # Whose AI apps are asked: the comment's writer.
    asker = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, related_name="ai_asks", to_field="id"
    )
    # The words as the person typed them: an AI app's later edit of the comment changes nothing.
    text = models.CharField(max_length=1000)
    asked_at = models.DateTimeField()

    seen_at = models.DateTimeField(null=True, blank=True)
    seen_app = models.CharField(max_length=16, blank=True, default="", db_default="")
    done_at = models.DateTimeField(null=True, blank=True)
    # Empty when the person marked it done themselves.
    done_app = models.CharField(max_length=16, blank=True, default="", db_default="")
    done_comment_id = models.IntegerField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task", "comment_id"], name="unique_task_ai_ask")
        ]
        indexes = [
            models.Index(
                fields=["asker", "asked_at"],
                condition=Q(done_at__isnull=True, cancelled_at__isnull=True),
                name="task_ai_ask_open",
            )
        ]
