"""Registering a passkey (MIP-2980, plan sections 6.2 and 8).

`begin` issues a single-use challenge for this person and the creation options; `finish` spends
the challenge, runs py_webauthn's verification (user verification REQUIRED, the RP ID and origin
derived from `FRONTEND_BASE_URL`), and stores the row. Every refusal is a `PasskeyError` with a
stable code; nothing here logs a credential, a key or a label.
"""

from __future__ import annotations

import json
import logging
import secrets
import uuid

from django.db import IntegrityError, transaction
from webauthn import generate_registration_options, options_to_json, verify_registration_response
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    COSEAlgorithmIdentifier,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from origin.models.common.passkey_models import (
    CREDENTIAL_ID_MAX_BYTES,
    UserPasskey,
    WebAuthnUserHandle,
)
from origin.models.common.user_models import CustomUser
from origin.services import passkey_challenges, passkeys

logger = logging.getLogger(__name__)

# ES256, EdDSA, RS256: what py_webauthn can verify.
_ALGS = [
    COSEAlgorithmIdentifier.ECDSA_SHA_256,
    COSEAlgorithmIdentifier.EDDSA,
    COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256,
]
_KNOWN_TRANSPORTS = {"usb", "nfc", "ble", "internal", "hybrid", "smart-card", "cable"}


class PasskeyError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(code)
        self.code = code
        self.message = message
        self.http_status = http_status


def _handle_for(user) -> bytes:
    """The random WebAuthn `user.id`, made on first use. Never the UUID or the email."""
    row = WebAuthnUserHandle.objects.filter(user=user).first()
    if row is None:
        try:
            with transaction.atomic():
                row = WebAuthnUserHandle.objects.create(user=user, handle=secrets.token_bytes(32))
        except IntegrityError:  # a parallel first request made it
            row = WebAuthnUserHandle.objects.get(user=user)
    return bytes(row.handle)


def begin(user) -> tuple[str, dict]:
    """(challenge_id, creation options as a JSON-ready dict). Raises `PasskeyError` at the limit
    and `ChallengeStoreUnavailable` when the cache is down."""
    if not passkeys.can_add(user):
        raise PasskeyError(
            "passkey_limit_reached",
            f"You have {passkeys.MAX_PASSKEYS_PER_USER} passkeys, the most allowed. Remove one first.",
            409,
        )
    rp_id = passkeys.rp_id()  # before the challenge: a bad setting must not leave one behind
    challenge = passkey_challenges.issue("register", user.pk)
    existing = [
        PublicKeyCredentialDescriptor(id=bytes(cid))
        for cid in UserPasskey.objects.filter(user=user).values_list("credential_id", flat=True)
    ]
    options = generate_registration_options(
        rp_id=rp_id,
        rp_name=passkeys.RP_NAME,
        user_id=_handle_for(user),
        user_name=user.email,
        user_display_name=user.username,
        challenge=challenge.challenge,
        timeout=passkeys.CEREMONY_TIMEOUT_MS,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=existing,
        supported_pub_key_algs=_ALGS,
    )
    return challenge.challenge_id, json.loads(options_to_json(options))


def _transports(credential) -> list[str]:
    raw = (
        (credential.get("response") or {}).get("transports")
        if isinstance(credential, dict)
        else None
    )
    if not isinstance(raw, list):
        return []
    return [t for t in raw if isinstance(t, str) and t in _KNOWN_TRANSPORTS][:8]


def finish(user, *, challenge_id, credential, label, user_agent: str) -> UserPasskey:
    """Verify the browser's answer and store the passkey. Returns the new row."""
    if not isinstance(credential, dict):
        raise PasskeyError("passkey_registration_failed", "That passkey could not be saved.")
    if label is not None and passkeys.clean_label(label) is None:
        raise PasskeyError("invalid_label", "Use 1 to 64 characters for the name.")
    expected = passkey_challenges.consume(challenge_id, "register", user.pk)
    if expected is None:
        raise PasskeyError("passkey_challenge_invalid", "That request expired. Start again.", 400)
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=expected,
            expected_rp_id=passkeys.rp_id(),
            expected_origin=passkeys.expected_origins(),
            require_user_verification=True,
            supported_pub_key_algs=_ALGS,
        )
    except Exception:  # noqa: BLE001 - every library failure is the same answer
        raise PasskeyError(
            "passkey_registration_failed", "That passkey could not be saved."
        ) from None
    if len(verified.credential_id) > CREDENTIAL_ID_MAX_BYTES:
        raise PasskeyError("passkey_registration_failed", "That passkey could not be saved.")
    try:
        aaguid = uuid.UUID(verified.aaguid) if verified.aaguid else None
    except ValueError:
        aaguid = None
    final_label = (
        passkeys.clean_label(label) if label is not None else passkeys.default_label(user_agent)
    )
    try:
        with transaction.atomic():
            # Lock the person's row so two requests cannot both pass the limit.
            current = CustomUser.objects.select_for_update().get(pk=user.pk)
            # The password changed after this request was authenticated: save nothing.
            if current.password != user.password:
                raise PasskeyError(
                    "passkey_challenge_invalid", "That request expired. Start again.", 400
                )
            if not passkeys.can_add(user):
                raise PasskeyError(
                    "passkey_limit_reached",
                    f"You have {passkeys.MAX_PASSKEYS_PER_USER} passkeys, the most allowed. Remove one first.",
                    409,
                )
            return UserPasskey.objects.create(
                user=user,
                credential_id=verified.credential_id,
                public_key=verified.credential_public_key,
                sign_count=verified.sign_count,
                transports=_transports(credential),
                aaguid=aaguid,
                backup_eligible=verified.credential_device_type.value == "multi_device",
                backup_state=bool(verified.credential_backed_up),
                label=final_label,
            )
    except IntegrityError:
        raise PasskeyError(
            "passkey_registration_failed", "That passkey could not be saved."
        ) from None
