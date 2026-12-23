"""One browser sign-in (or connect) that is on its way back to a Genos app (MIP-3495).

A row is written when the provider has confirmed a person in the browser, and is deleted when the
app presents the one-time code: right or wrong, a code is looked at once. It lives a few minutes
(`services/app_signin.py`), so nothing here is a record; the security log is. A person who has no
account yet gets one only when they press Continue; until then this row is all there is of them.

`AppSignInUsedTicket` remembers, for as long as it could still be presented, that a connect's start
link has been used.
"""

from __future__ import annotations

import uuid

from django.db import models

from origin.models.common.user_models import CustomUser
from origin.services.crypto import EncryptedTextField


class AppSignInKind(models.TextChoices):
    LOGIN = "login", "Sign in"
    CONNECT = "connect", "Connect an account"


class AppSignInGrant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=16, choices=AppSignInKind.choices)
    # Login: who signed in. Connect: who started it in the app, and the only one who may finish.
    # Null for a person with no account yet, until Continue makes it (`new_account`).
    user = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, related_name="+", null=True, blank=True
    )
    provider = models.CharField(max_length=32)
    # What the app sent when it started; the code is only good together with all of it.
    client_id = models.CharField(max_length=32)
    redirect_uri = models.CharField(max_length=255)
    code_challenge = models.CharField(max_length=64)
    app_state = models.CharField(max_length=256)
    # SHA-256 of the random value in the browser's cookie: only that browser may decide.
    bind_hash = models.CharField(max_length=64, db_index=True)
    # SHA-256 of the one-time code. Null until the person pressed Continue.
    code_hash = models.CharField(max_length=64, null=True, blank=True, unique=True)
    # Connect only: the provider's own code, not exchanged until the app has finished.
    provider_code = EncryptedTextField(blank=True, default="")
    # Connect GitHub (the App): the team, and the installation id GitHub put in the callback URL.
    params = models.JSONField(default=dict, blank=True)
    # What Continue needs to make the account of a new person, as JSON (the address, the name, the
    # provider's tokens, the moment they agreed to the terms). Emptied once the account exists.
    new_account = EncryptedTextField(blank=True, default="")
    # The account's session state when `user` was set (`app_signin.user_stamp`).
    user_stamp = models.CharField(max_length=64, blank=True, default="")
    # When the provider confirmed the person: the session's `auth_time`.
    ts_authenticated_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "app_signin_grant"

    def __str__(self) -> str:
        # The id only: never a hash, a state or an address.
        return f"AppSignInGrant({self.id})"


class AppSignInUsedTicket(models.Model):
    """One connect start link that has opened its browser flow. The primary key is what makes a
    second use lose, also between server processes."""

    ticket_hash = models.CharField(primary_key=True, max_length=64)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "app_signin_used_ticket"
