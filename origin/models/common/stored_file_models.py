"""One row per uploaded file on the media volume: whose it is and how big it is (MIP-4075)."""

from django.db import models
from django.db.models import Q
from django.utils import timezone

from .user_models import CustomUser


class StoredFile(models.Model):
    """Written by the storage itself (`services/media_storage.py`) when a file is saved, and removed
    when it is deleted from there, so no upload path can forget it. `services/stored_files.py`
    reads it: a person's total is the sum of their rows.
    """

    # The name in the storage, such as `chats/<id>/inline/<generated name>`.
    path = models.CharField(max_length=500, unique=True)
    # Who uploaded it. Null: nobody did (a built-in emoji, demo content), it was not known when the
    # row was made for an older file, or the account is deleted.
    owner = models.ForeignKey(
        CustomUser, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    size_bytes = models.BigIntegerField()
    created_at = models.DateTimeField(default=timezone.now)
    # When its owner deleted what it belonged to, for a file that stays in storage after that (of a
    # deleted chat message or emoji). Such a file does not count in the owner's total any more.
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(size_bytes__gte=0), name="storedfile_size_not_negative"
            ),
        ]
