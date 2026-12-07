"""Passkeys: WebAuthn credentials a person signs in with (MIP-2980, plan note "Passkey sign-in").

A passkey is a public key the person's device holds the private half of. Nothing here is secret:
the credential id and the COSE public key are safe in a database dump, so nothing is encrypted
and nothing is added to the field-key rotation. The rows carry no biometric data: the phone
checks the face or fingerprint itself and only says "verified".

`WebAuthnUserHandle` is the random `user.id` the device stores next to the credential. It is
never the account UUID or the email, so a passkey leaks neither to the device's password manager.
"""

from __future__ import annotations

import uuid

from django.db import models

from origin.models.common.user_models import CustomUser

# Longest credential id the WebAuthn spec allows (section 4).
CREDENTIAL_ID_MAX_BYTES = 1023
LABEL_MAX_LENGTH = 64


class WebAuthnUserHandle(models.Model):
    user = models.OneToOneField(
        CustomUser, on_delete=models.CASCADE, related_name="webauthn_user_handle"
    )
    # 32 random bytes. Unique, so a handle names one person.
    handle = models.BinaryField(max_length=32, unique=True)
    ts_created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "webauthn_user_handle"


class UserPasskey(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="passkeys")
    # The authenticator's raw credential id. Unique across accounts: one credential, one person.
    credential_id = models.BinaryField(max_length=CREDENTIAL_ID_MAX_BYTES, unique=True)
    # COSE public key. Not secret.
    public_key = models.BinaryField()
    # Synced passkeys always report 0; see `services/passkeys.check_counter`.
    sign_count = models.BigIntegerField(default=0)
    # Hints from the browser ("internal", "hybrid", "usb", ...), used to narrow later prompts.
    transports = models.JSONField(default=list, blank=True)
    # The authenticator model id the browser sends anyway; kept so a later change can name it.
    aaguid = models.UUIDField(null=True, blank=True)
    # BE flag: this passkey may be synced. BS flag: it is synced now (updated on each use).
    backup_eligible = models.BooleanField(default=False)
    backup_state = models.BooleanField(default=False)
    label = models.CharField(max_length=LABEL_MAX_LENGTH)
    ts_created_at = models.DateTimeField(auto_now_add=True)
    # Written at most once a minute per row (`services/passkeys.touch_last_used`).
    last_used_at = models.DateTimeField(null=True, blank=True)
    # A paused passkey cannot sign in, be the second step or confirm. "counter": the signature
    # counter went backwards, and it can only be removed. "reset_review": added shortly before a
    # password reset, and its owner re-enables it with the new password.
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspended_reason = models.CharField(max_length=32, blank=True, default="")

    class Meta:
        db_table = "user_passkey"
        indexes = [models.Index(fields=["user", "ts_created_at"], name="user_passkey_user_created")]

    @property
    def is_suspended(self) -> bool:
        return self.suspended_at is not None

    def __str__(self) -> str:
        # The id only: never the credential id, the key or the label text.
        return f"UserPasskey({self.id})"
