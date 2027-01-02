"""A person's ask of their own AI app, typed in a comment (MIP-4335, MIP-4343).

The comment is an ordinary one with an "AI app" mention in it. This row keeps the words the person
typed and what happened to them. It is made only by `services/ai_asks` and
`services/ai_surface_asks` from a comment a signed-in person typed in Genos, never from an AI app's
or a key's write.

`surface` says where the comment is. Empty: a task comment (`task` and `comment_id`). Otherwise the
comment lives in a collaborative document and is named by `thread_ref` and `comment_ref`: a note
comment (`note_type`, `note_id`) or a comment on a task's description (`task`).

`chat` (MIP-4344): a chat message, named by `thread_ref` (the channel) and `comment_ref` (the
message). It keeps no copy of the words (`text` is empty): they are read from the message.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskMaster


class TaskAiAsk(models.Model):
    team = models.ForeignKey(TeamMaster, on_delete=models.CASCADE, to_field="team_id")
    # None for a note comment.
    task = models.ForeignKey(
        TaskMaster,
        on_delete=models.CASCADE,
        related_name="ai_asks",
        to_field="task_id",
        null=True,
        blank=True,
    )
    # The task comment that holds the ask (TaskComments.comment_id is per task), else None.
    comment_id = models.IntegerField(null=True, blank=True)
    surface = models.CharField(max_length=12, blank=True, default="", db_default="")
    # 1 personal, 2 task, 3 chat (`NOTE_TYPE_*`).
    note_type = models.SmallIntegerField(null=True, blank=True)
    note_id = models.BigIntegerField(null=True, blank=True)
    thread_ref = models.CharField(max_length=64, blank=True, default="", db_default="")
    comment_ref = models.CharField(max_length=64, blank=True, default="", db_default="")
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
    done_comment_ref = models.CharField(max_length=64, blank=True, default="", db_default="")
    # A chat ask only: what came of it, shown to the asker under their message.
    done_text = models.CharField(max_length=500, blank=True, default="", db_default="")
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task", "comment_id"], name="unique_task_ai_ask"),
            models.UniqueConstraint(
                fields=["note_type", "note_id", "comment_ref"],
                condition=Q(surface="note"),
                name="unique_note_ai_ask",
            ),
            models.UniqueConstraint(
                fields=["task", "comment_ref"],
                condition=Q(surface="task_body"),
                name="unique_task_body_ai_ask",
            ),
            models.UniqueConstraint(
                fields=["comment_ref"],
                condition=Q(surface="chat"),
                name="unique_chat_ai_ask",
            ),
        ]
        indexes = [
            models.Index(
                fields=["asker", "asked_at"],
                condition=Q(done_at__isnull=True, cancelled_at__isnull=True),
                name="task_ai_ask_open",
            ),
            models.Index(
                fields=["note_type", "note_id"],
                condition=Q(surface="note"),
                name="note_ai_ask",
            ),
            models.Index(
                fields=["thread_ref", "asker"],
                condition=Q(surface="chat"),
                name="chat_ai_ask",
            ),
        ]
