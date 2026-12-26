"""Proving who you are with a passkey (MIP-2981, plan sections 6.4, 6.5 and 8).

Three ceremonies share one verification, told apart by the challenge's *purpose*:

- `signin`: no account is named. The options carry no credential list, so the endpoint says
  nothing about who has an account; the passkey found by its credential id IS the account.
- `second_step`: the person already passed the password (a pending token). The options list only
  that person's passkeys, and an assertion from anyone else's is refused.
- `reauth`: a signed-in person proves it again ("Confirm it's you").

`verify` refuses with one `AuthRefused` whatever went wrong (unknown credential, bad signature,
wrong origin or RP ID hash, replayed or expired challenge, inactive account, paused passkey, a
passkey of another person); the caller answers every one the same way and keeps the reason for
the security event only.

**The counter.** The library is told the stored count is 0, so it never refuses on its own; the
rule is `passkeys.check_counter`, applied here with one conditional UPDATE so two requests
carrying the same new count cannot both pass. A count that went backwards is refused in every
mode; `credential_guard.mode()` decides the rest: `enforce` pauses the passkey, `shadow` only
leaves the event, `off` leaves nothing but the refusal.
"""

from __future__ import annotations

import json
import logging

from django.db.models import Q
from django.utils import timezone
from webauthn import (
    generate_authentication_options,
    options_to_json,
    verify_authentication_response,
)
from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.structs import (
    PublicKeyCredentialDescriptor,
    UserVerificationRequirement,
)

from origin.models.common.passkey_models import UserPasskey, WebAuthnUserHandle
from origin.models.common.security_event_models import SecurityAction
from origin.services import credential_guard, passkey_challenges, passkeys
from origin.services.security_events import record_security_event

logger = logging.getLogger(__name__)


class AuthRefused(Exception):
    """The assertion is not accepted. `reason` is for the security event, never for the answer."""

    def __init__(self, reason: str, passkey: UserPasskey | None = None):
        super().__init__(reason)
        self.reason = reason
        self.passkey = passkey


class NoPasskeys(Exception):
    """The person has no usable passkey, so there is nothing to ask the browser for."""


def _usable(user):
    return UserPasskey.objects.filter(user=user, suspended_at__isnull=True)


def _options(challenge, allow) -> dict:
    options = generate_authentication_options(
        rp_id=passkeys.rp_id(),
        challenge=challenge.challenge,
        timeout=passkeys.CEREMONY_TIMEOUT_MS,
        allow_credentials=allow,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return json.loads(options_to_json(options))


# The sign-ins that name no account: the web's and the phone app's.
_ANONYMOUS = frozenset({"signin", "app_signin"})


def begin_signin(purpose: str = "signin") -> tuple[str, dict]:
    """(challenge_id, request options) for a sign-in. No account is named and no credential is
    listed (discoverable credentials), so this answers the same for everyone."""
    if purpose not in _ANONYMOUS:
        raise ValueError(purpose)
    passkeys.rp_id()  # a bad setting must not leave a challenge behind
    challenge = passkey_challenges.issue(purpose)
    return challenge.challenge_id, _options(challenge, [])


def begin_for_user(user, purpose: str) -> tuple[str, dict]:
    """(challenge_id, request options) bound to `user`, listing only their usable passkeys.
    Raises `NoPasskeys`. Only for the second step (the password was just proved) and for a
    signed-in person: listing credential ids to anyone else would be an account probe."""
    if purpose not in ("second_step", "app_second_step", "reauth"):
        raise ValueError(purpose)
    rows = list(_usable(user).values_list("credential_id", "transports"))
    if not rows:
        raise NoPasskeys
    passkeys.rp_id()
    allow = [PublicKeyCredentialDescriptor(id=bytes(cid)) for cid, _ in rows]
    challenge = passkey_challenges.issue(purpose, user.pk)
    return challenge.challenge_id, _options(challenge, allow)


def _credential_id(credential) -> bytes | None:
    if not isinstance(credential, dict):
        return None
    raw = credential.get("rawId") or credential.get("id")
    if not isinstance(raw, str) or not raw or len(raw) > 2048:
        return None
    try:
        return base64url_to_bytes(raw)
    except Exception:  # noqa: BLE001
        return None


def _handle_matches(passkey: UserPasskey, credential) -> bool:
    """When the authenticator reports a user handle it must be this person's. (A security key
    that stores none reports nothing, which is fine.)"""
    response = credential.get("response")
    if not isinstance(response, dict):
        return False
    handle = response.get("userHandle")
    if handle in (None, ""):
        return True
    if not isinstance(handle, str):
        return False
    try:
        sent = base64url_to_bytes(handle)
    except Exception:  # noqa: BLE001
        return False
    mine = (
        WebAuthnUserHandle.objects.filter(user_id=passkey.user_id)
        .values_list("handle", flat=True)
        .first()
    )
    return mine is not None and bytes(mine) == sent


def _counter_regressed(passkey: UserPasskey, *, request) -> None:
    mode = credential_guard.mode()
    paused = False
    if mode == credential_guard.MODE_ENFORCE:
        paused = bool(
            UserPasskey.objects.filter(pk=passkey.pk, suspended_at__isnull=True).update(
                suspended_at=timezone.now(), suspended_reason="counter"
            )
        )
    if mode != credential_guard.MODE_OFF:
        record_security_event(
            SecurityAction.PASSKEY_SUSPENDED,
            request=request,
            actor=passkey.user,
            target_type="passkey",
            target_id=passkey.id,
            metadata={"passkey_id": str(passkey.id), "reason": "counter", "paused": paused},
        )


def verify(credential, challenge_id, purpose: str, *, user=None, request=None) -> UserPasskey:
    """The passkey that signed the challenge, or `AuthRefused`. `user` is required for
    `second_step` and `reauth` (the challenge is bound to them) and absent for `signin`.
    Raises `passkey_challenges.ChallengeStoreUnavailable` when the cache is down."""
    if purpose in _ANONYMOUS and user is not None:
        raise ValueError("a sign-in names no account")
    if purpose not in _ANONYMOUS and user is None:
        raise ValueError("this ceremony needs the account")
    expected = passkey_challenges.consume(challenge_id, purpose, user.pk if user else None)
    if expected is None:
        raise AuthRefused("challenge")
    raw_id = _credential_id(credential)
    if raw_id is None:
        raise AuthRefused("malformed")
    passkey = UserPasskey.objects.select_related("user").filter(credential_id=raw_id).first()
    if passkey is None:
        raise AuthRefused("unknown_credential")
    if user is not None and passkey.user_id != user.pk:
        # Another person's passkey: never reported against its owner.
        raise AuthRefused("other_account")
    if not passkey.user.is_active:
        raise AuthRefused("inactive", passkey)
    if passkey.user.primary_auth_provider == "email" and not passkey.user.is_email_verified:
        # The password path asks the same before it signs anyone in.
        raise AuthRefused("email_unverified", passkey)
    if passkey.is_suspended:
        raise AuthRefused("suspended", passkey)
    if not _handle_matches(passkey, credential):
        raise AuthRefused("handle_mismatch", passkey)
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=expected,
            expected_rp_id=passkeys.rp_id(),
            expected_origin=passkeys.expected_origins(),
            credential_public_key=bytes(passkey.public_key),
            credential_current_sign_count=0,  # the counter rule below is ours
            require_user_verification=True,
        )
    except Exception:  # noqa: BLE001 - every library failure is the same refusal
        raise AuthRefused("bad_assertion", passkey) from None
    new = verified.new_sign_count
    if not passkeys.check_counter(passkey.sign_count, new):
        _counter_regressed(passkey, request=request)
        raise AuthRefused("counter", passkey)
    changes = {"backup_state": bool(verified.credential_backed_up)}
    if new > 0:
        changes["sign_count"] = new
        # Atomic: a concurrent request that carried the same or a higher count wins.
        won = (
            UserPasskey.objects.filter(pk=passkey.pk)
            .filter(Q(sign_count=0) | Q(sign_count__lt=new))
            .update(**changes)
        )
        if not won:
            # Two uses can arrive out of order, so this refuses without pausing the passkey.
            raise AuthRefused("counter_race", passkey)
    else:
        UserPasskey.objects.filter(pk=passkey.pk).update(**changes)
    passkeys.touch_last_used(passkey)
    return passkey
