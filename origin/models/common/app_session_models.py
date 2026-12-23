"""One signed-in Genos phone app (MIP-3484). The rules are in `services/app_sessions.py`.

A row is the session: it is made by a sign-in, moves on with every renewal and is deleted when the
session ends. The renewal token itself is never stored, only its hash.
"""

from __future__ import annotations

import uuid

from django.db import models

from origin.models.common.user_models import CustomUser


class AppSession(models.Model):
    # Also the login family (`fam`) of the access tokens made from it.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="+")
    # Which app, from the fixed list in `services/app_signin.NATIVE_APPS`.
    client_id = models.CharField(max_length=32)
    # The account as it was at sign-in; the session ends when it no longer matches.
    token_version = models.PositiveIntegerField()
    password_stamp = models.CharField(max_length=64)
    # When Google or GitHub confirmed the person (`recent_auth`). Null for the other ways in.
    ts_authenticated_at = models.DateTimeField(null=True, blank=True)
    # SHA-256 of the renewal token the app is known to hold.
    held_hash = models.CharField(max_length=64)
    # The tokens made from it that have not arrived yet, as far as we know: [[generation, SHA-256]].
    successors = models.JSONField(default=list)
    # The ones that can no longer count, because another one made from the same token arrived first
    # or there were too many. Newest last, `MAX_DROPPED` at most: [[generation, SHA-256]].
    # The database default is for the release before this column, while both run.
    dropped = models.JSONField(default=list, db_default=models.Value([], models.JSONField()))
    # The one the app held before, and since when it does not.
    replaced_hash = models.CharField(max_length=64, blank=True, default="")
    ts_replaced_at = models.DateTimeField(null=True, blank=True)
    # Counts the renewals. An access token carries the number it was made with.
    generation = models.PositiveIntegerField(default=1)
    ts_created_at = models.DateTimeField()
    ts_renewed_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "app_session"

    def __str__(self) -> str:
        # The id only: never a hash or an address.
        return f"AppSession({self.id})"
