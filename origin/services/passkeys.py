"""Passkey settings and small rules (MIP-2980).

**The switch.** `PASSKEYS_ENABLED` is off by default. With it off every passkey endpoint answers
404 and nothing else changes (`enabled()`; the views check it first).

**The relying party is derived, not configured.** The RP ID is the hostname of
`FRONTEND_BASE_URL` (`genosai.dev` in production, `localhost` in development) and the one
accepted origin is `FRONTEND_BASE_URL` itself. The ceremony runs in the page, so the RP ID must
be the page's domain, not the API's. It can never change after launch without breaking every
passkey, which is why it is read from the one setting the frontend host already follows.

**After a password reset** (MIP-3018) a passkey added in the previous `RESET_REVIEW_WINDOW` is
paused with the reason `RESET_REVIEW`; older ones are untouched. Its owner re-enables it by typing
the new password (`PasskeyConfirmView`). Only this reason can be re-enabled.

**The counter.** Synced passkeys always report 0, so nothing is compared while the stored value
is 0; once it is above 0, a new value at or below it (0 included) is a possible clone.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from webauthn.helpers import bytes_to_base64url

from origin.models.common.passkey_models import (
    LABEL_MAX_LENGTH,
    UserPasskey,
    WebAuthnUserHandle,
)
from origin.models.common.security_event_models import SecurityAction
from origin.services.security_events import record_security_event

# A person may hold at most this many passkeys (refused with `passkey_limit_reached`).
MAX_PASSKEYS_PER_USER = 20
# `last_used_at` is written at most this often per row, to keep writes off the sign-in path.
LAST_USED_WRITE_INTERVAL = timedelta(minutes=1)
RP_NAME = "Genos"
CEREMONY_TIMEOUT_MS = 5 * 60 * 1000
RESET_REVIEW = "reset_review"
RESET_REVIEW_WINDOW = timedelta(days=7)


def enabled() -> bool:
    return bool(getattr(settings, "PASSKEYS_ENABLED", False))


def _frontend_parts():
    parts = urlsplit(str(getattr(settings, "FRONTEND_BASE_URL", "") or ""))
    if not parts.scheme or not parts.hostname:
        raise ValueError(
            "FRONTEND_BASE_URL has no scheme and host: passkeys cannot derive an RP ID"
        )
    return parts


def rp_id() -> str:
    return _frontend_parts().hostname.lower()


def expected_origins() -> list[str]:
    parts = _frontend_parts()
    host = parts.hostname.lower()
    port = f":{parts.port}" if parts.port else ""
    return [f"{parts.scheme.lower()}://{host}{port}"]


def accepted_credentials(user) -> dict | None:
    """What the browser's `signalAllAcceptedCredentials` takes, so the password manager can stop
    offering a passkey that was removed. For the owner's own browser only, never for a log or an
    audit row. Paused passkeys are listed too: the password manager drops whatever is missing, and
    a paused passkey can come back. None when the account never had a handle."""
    handle = WebAuthnUserHandle.objects.filter(user=user).values_list("handle", flat=True).first()
    if handle is None:
        return None
    ids = UserPasskey.objects.filter(user=user).values_list("credential_id", flat=True)
    return {
        "rpId": rp_id(),
        "userId": bytes_to_base64url(bytes(handle)),
        "allAcceptedCredentialIds": [bytes_to_base64url(bytes(i)) for i in ids],
    }


def check_counter(stored: int, new: int) -> bool:
    """True when the signature counter is acceptable. A stored 0 means the authenticator never
    counted (synced passkeys), so anything goes; once it has counted, every later value must be
    higher, and a report of 0 is a step backwards too (the WebAuthn rule)."""
    if stored > 0:
        return new > stored
    return True


def can_add(user) -> bool:
    return UserPasskey.objects.filter(user=user).count() < MAX_PASSKEYS_PER_USER


def pause_for_reset_review(user, *, request=None) -> int:
    """Pause the passkeys `user` added in the last `RESET_REVIEW_WINDOW`, with one event each.
    Called inside the password reset's transaction. A passkey that is already paused keeps its
    reason, so a repeated reset changes nothing and writes nothing. Returns how many it paused.
    Does nothing while the switch is off."""
    if not enabled():
        return 0
    now = timezone.now()
    recent = UserPasskey.objects.select_for_update().filter(
        user=user, suspended_at__isnull=True, ts_created_at__gte=now - RESET_REVIEW_WINDOW
    )
    ids = list(recent.values_list("pk", flat=True))
    if not ids:
        return 0
    UserPasskey.objects.filter(pk__in=ids).update(suspended_at=now, suspended_reason=RESET_REVIEW)
    for passkey_id in ids:
        record_security_event(
            SecurityAction.PASSKEY_SUSPENDED,
            request=request,
            actor=user,
            target_type="passkey",
            target_id=passkey_id,
            metadata={"passkey_id": str(passkey_id), "reason": RESET_REVIEW, "paused": True},
        )
    return len(ids)


def touch_last_used(passkey: UserPasskey, *, now=None) -> bool:
    """Record a use, at most once per `LAST_USED_WRITE_INTERVAL`. A single conditional UPDATE, so
    two requests at once write once. Returns whether a write happened."""
    now = now or timezone.now()
    cutoff = now - LAST_USED_WRITE_INTERVAL
    changed = (
        UserPasskey.objects.filter(pk=passkey.pk)
        .filter(Q(last_used_at__isnull=True) | Q(last_used_at__lte=cutoff))
        .update(last_used_at=now)
    )
    if changed:
        passkey.last_used_at = now
    return bool(changed)


def clean_label(value) -> str | None:
    """A label the person typed: 1 to 64 characters, trimmed, no control characters. None = refuse."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > LABEL_MAX_LENGTH:
        return None
    # Control, format (bidi overrides, zero-width), line and paragraph separators: a name must not
    # be able to disguise itself in the list or in the owner email.
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in value):
        return None
    return value


_BROWSERS = (
    (re.compile(r"Edg(e|A|iOS)?/"), "Edge"),
    (re.compile(r"OPR/|Opera"), "Opera"),
    (re.compile(r"Firefox/|FxiOS/"), "Firefox"),
    (re.compile(r"Chrome/|CriOS/"), "Chrome"),
    (re.compile(r"Safari/"), "Safari"),
)
_DEVICES = (
    (re.compile(r"iPhone"), "iPhone"),
    (re.compile(r"iPad"), "iPad"),
    (re.compile(r"Android"), "Android"),
    (re.compile(r"Windows"), "Windows"),
    (re.compile(r"Macintosh|Mac OS X"), "Mac"),
    (re.compile(r"CrOS"), "Chromebook"),
    (re.compile(r"Linux|X11"), "Linux"),
)


def default_label(user_agent: str | None) -> str:
    return device_name(user_agent) or "Passkey"


def device_name(user_agent: str | None) -> str:
    """ "iPhone · Safari", "Mac · Chrome", built from the User-Agent; "" when it says nothing."""
    ua = (user_agent or "")[:512]
    device = next((name for rx, name in _DEVICES if rx.search(ua)), "")
    browser = next((name for rx, name in _BROWSERS if rx.search(ua)), "")
    return " · ".join(part for part in (device, browser) if part)
