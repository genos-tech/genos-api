"""A Sign in with Apple grant that Genos still has to end at Apple (`services/apple_signin.py`)."""

from django.db import models
from django.utils import timezone


class AppleRevocation(models.Model):
    """One per grant of a deleted account. No link to a person: the account is gone, and the row
    goes too once Apple has taken it."""

    refresh_token_encrypted = models.TextField()
    # The app the grant was made for: Apple wants the same one back.
    client_id = models.CharField(max_length=255)
    attempts = models.PositiveIntegerField(default=0)
    ts_next_attempt_at = models.DateTimeField(db_index=True)
    ts_created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "apple_revocation"
