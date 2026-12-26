"""Browsers a person has signed in from (MIP-3834): so that a sign-in from another one can be told
to them. See `services/signin_notice`."""

import uuid

from django.db import models

from origin.models.common.user_models import CustomUser


class KnownBrowser(models.Model):
    """One browser of one person: the SHA-256 of a random value in its `known_browser` cookie.
    Nothing about the browser, its address or its place is kept."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="+")
    token_hash = models.CharField(max_length=64)
    ts_first_seen_at = models.DateTimeField(auto_now_add=True)
    ts_last_seen_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "token_hash"], name="known_browser_once"),
        ]
        indexes = [models.Index(fields=["ts_last_seen_at"])]
