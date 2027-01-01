from django.db import models

from origin.models.common.user_models import CustomUser


class NoteDecision(models.Model):
    """What the Decisions list says about one decision note (MIP-4234): who decided, why in one
    line, and which older decision it replaces. A connected AI app writes it (`create_note` /
    `update_note`); a note without a row is listed without claiming any of it.

    Keyed `(note_type, note_id)` like the tag links (1 personal, 2 task), with no foreign key to
    the note. The note's ACL is the note's: nothing here decides who may read one. A row dies with
    its note (`services/note_satellites.py`); a `replaces_*` pair may outlive the older note and
    is then never shown.
    """

    PERSON = "person"
    AI = "ai"

    note_type = models.IntegerField()
    note_id = models.BigIntegerField()
    # "person", "ai", or "" when nobody said.
    decided_by_kind = models.CharField(max_length=8, blank=True, default="")
    decided_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        to_field="id",
        related_name="+",
    )
    # For an "ai" decision, the AI app's family ("claude", "chatgpt") or "".
    ai_app = models.CharField(max_length=16, blank=True, default="")
    why = models.CharField(max_length=300, blank=True, default="")
    # The older decision this note replaces, wholly or in part.
    replaces_type = models.IntegerField(null=True, blank=True)
    replaces_id = models.BigIntegerField(null=True, blank=True)
    replaces_in_part = models.BooleanField(default=False)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    ts_updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["note_type", "note_id"], name="uniq_note_decision")
        ]
