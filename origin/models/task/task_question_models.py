"""An agent's question to a person, kept next to the task comment that shows it (MIP-3285).

The comment is an ordinary task comment (readable text, the decider @mentioned); this row holds
the structure around it and, later, the answer. A question is OPEN while `answered_at` is null.
Task status is never read or written here: it keeps its human meaning.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskMaster


class TaskQuestion(models.Model):
    team = models.ForeignKey(TeamMaster, on_delete=models.CASCADE, to_field="team_id")
    task = models.ForeignKey(
        TaskMaster, on_delete=models.CASCADE, related_name="questions", to_field="task_id"
    )
    # The task comment that shows the question (TaskComments.comment_id is per task).
    comment_id = models.IntegerField()
    asked_by = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, null=True, related_name="+", to_field="id"
    )
    decider = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, related_name="questions_to_decide", to_field="id"
    )
    question = models.CharField(max_length=300)
    options = models.JSONField(default=list)
    recommendation = models.CharField(max_length=300, blank=True, default="")
    due_date = models.DateField(null=True, blank=True)
    # How the asking app arrived (`write_via.recorded_via()`); read through `via_for_viewer`.
    ask_via = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    answered_at = models.DateTimeField(null=True, blank=True)
    answer_option = models.CharField(max_length=80, blank=True, default="")
    answer_text = models.CharField(max_length=1000, blank=True, default="")
    answered_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        to_field="id",
    )
    # Free short text: "Claude Code terminal", "chat", "Genos".
    answered_where = models.CharField(max_length=60, blank=True, default="")
    answer_via = models.JSONField(null=True, blank=True)
    answer_recorded_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        to_field="id",
    )
    # The person's own plain comment, when the answer was recorded from one.
    answer_comment_id = models.IntegerField(null=True, blank=True)

    # The answer's way back to the asking app (MIP-4196, `services/task_answer_pickup`). The first
    # time one of the asker's AI apps was given the answer, and which kind of app it was.
    picked_up_at = models.DateTimeField(null=True, blank=True)
    picked_up_app = models.CharField(max_length=16, blank=True, default="", db_default="")
    # A keyed hash of the Claude Code session that asked, when its plugin said so, and when that
    # session was given the answer. Another session taking it first does not take it from this one.
    asked_session = models.CharField(max_length=32, blank=True, default="", db_default="")
    session_got_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task", "comment_id"], name="unique_task_question")
        ]
        indexes = [
            models.Index(
                fields=["decider", "created_at"],
                condition=Q(answered_at__isnull=True),
                name="taskq_open_decider",
            )
        ]
