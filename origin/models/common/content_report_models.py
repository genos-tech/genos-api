"""Reports of content or a person, blocks between two people, and a team's allowed words (MIP-3627).

What may be read by whom, and the limits, are in `services/content_reports.py`,
`services/user_blocks.py` and `services/allowed_words.py`. How long a row stays:

* `ContentReportText`, the only place private words are kept (the reporter's note and the copy of
  the item): 90 days after the answer;
* `ContentReport`: one year after the answer. An unanswered report is never removed by age;
* `UserBlock`: until it is undone, or either account is deleted;
* `TeamAllowedWord`: until it is removed, or its team is.
"""

from __future__ import annotations

import uuid

from django.db import models

from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.services.crypto import EncryptedPIITextField


class ReportKind(models.TextChoices):
    MESSAGE = "message", "Message"
    TASK_COMMENT = "task_comment", "Task comment"
    TASK_BODY_COMMENT = "task_body_comment", "Comment in a task's text"
    NOTE = "note", "Note"
    NOTE_COMMENT = "note_comment", "Comment in a note"
    PERSON = "person", "Person"
    ASSISTANT_ANSWER = "assistant_answer", "Assistant answer"


class ReportReason(models.TextChoices):
    HARASSMENT = "harassment", "Harassment or bullying"
    HATE = "hate", "Hate or threats"
    SEXUAL = "sexual", "Sexual content"
    SPAM = "spam", "Spam or scam"
    PRIVATE_INFO = "private_info", "Private information"
    OTHER = "other", "Something else"


class ReportAudience(models.TextChoices):
    TEAM = "team", "The team's owner and editors"
    SUPPORT = "support", "Genos support"


class ReportStatus(models.TextChoices):
    OPEN = "open", "Open"
    ANSWERED = "answered", "Answered"


class ReportOutcome(models.TextChoices):
    KEPT = "kept", "Nothing had to change"
    HANDLED = "handled", "Handled"
    # Set only by the code that deletes the reported item itself.
    ITEM_DELETED = "item_deleted", "The reported item was deleted"


class ContentReport(models.Model):
    """One report. It holds ids and choices, never a word anybody wrote.

    The item is named by `kind` and `item_key` and not by a foreign key, so the report outlives an
    item that is deleted while somebody still has to answer."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # The team the item belongs to. A report goes with a team that is removed for good.
    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.CASCADE,
        to_field="team_id",
        related_name="content_reports",
        null=True,
        db_index=False,  # `content_report_team_idx` starts with it
    )
    # Null once the reporter's account is deleted.
    reporter = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
        db_index=False,  # `content_report_mine_idx` starts with it
    )
    # Who wrote the item, or the reported person. For an assistant answer: the teammate who asked
    # for it, and null when the reporter asked.
    reported_user = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    kind = models.CharField(max_length=20, choices=ReportKind.choices)
    item_key = models.CharField(max_length=120)
    reason = models.CharField(max_length=16, choices=ReportReason.choices)
    audience = models.CharField(max_length=8, choices=ReportAudience.choices)
    # When a report for the team also went to support.
    escalated_at = models.DateTimeField(null=True)
    status = models.CharField(
        max_length=10, choices=ReportStatus.choices, default=ReportStatus.OPEN
    )
    outcome = models.CharField(max_length=16, choices=ReportOutcome.choices, blank=True, default="")
    answered_by = models.ForeignKey(
        CustomUser, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    answered_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "content_report"
        constraints = [
            models.UniqueConstraint(
                fields=["reporter", "kind", "item_key"],
                condition=models.Q(status="open"),
                name="content_report_one_open",
            ),
            models.CheckConstraint(
                check=models.Q(status="open", answered_at__isnull=True)
                | models.Q(status="answered", answered_at__isnull=False),
                name="content_report_answered_has_time",
            ),
        ]
        indexes = [
            models.Index(fields=["team", "status", "-created_at"], name="content_report_team_idx"),
            models.Index(
                fields=["audience", "status", "-created_at"], name="content_report_queue_idx"
            ),
            models.Index(fields=["reporter", "-created_at"], name="content_report_mine_idx"),
            models.Index(
                fields=["answered_at"],
                condition=models.Q(answered_at__isnull=False),
                name="content_report_answered_idx",
            ),
        ]


class ContentReportText(models.Model):
    """The private words of a report. Apart from it, so that a list never loads them and removing
    them is removing this row."""

    report = models.OneToOneField(
        ContentReport, on_delete=models.CASCADE, primary_key=True, related_name="text"
    )
    note = EncryptedPIITextField(blank=True, default="")
    # The item as it was, as JSON text made by the server.
    item_copy = EncryptedPIITextField(blank=True, default="")

    class Meta:
        db_table = "content_report_text"


class UserBlock(models.Model):
    """`blocker` does not want to hear from `blocked`. For the whole account, not per team."""

    # No index of its own: the unique pair starts with it.
    blocker = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, related_name="+", db_index=False
    )
    blocked = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "user_block"
        constraints = [
            models.UniqueConstraint(fields=["blocker", "blocked"], name="uniq_user_block"),
            models.CheckConstraint(
                check=~models.Q(blocker=models.F("blocked")), name="user_block_not_self"
            ),
        ]


class TeamAllowedWord(models.Model):
    """A word this team may use although the word filter knows it."""

    # No index of its own: the unique pair starts with it.
    team = models.ForeignKey(
        TeamMaster,
        on_delete=models.CASCADE,
        to_field="team_id",
        related_name="allowed_words",
        db_index=False,
    )
    # As `allowed_words.normalise` leaves it, which is also how text is compared with it.
    word = models.CharField(max_length=64)
    added_by = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "team_allowed_word"
        constraints = [
            models.UniqueConstraint(fields=["team", "word"], name="uniq_team_allowed_word"),
        ]
