"""Passkey settings and small rules (MIP-2980).

**The switch.** `PASSKEYS_ENABLED` is off by default. With it off every passkey endpoint answers
404 and nothing else changes (`enabled()`; the views check it first).

**The relying party is derived, not configured.** The RP ID is the hostname of
`FRONTEND_BASE_URL` (`genosai.dev` in production, `localhost` in development) and the one
accepted origin is `FRONTEND_BASE_URL` itself. The ceremony runs in the page, so the RP ID must
be the page's domain, not the API's. It can never change after launch without breaking every
passkey, which is why it is read from the one setting the frontend host already follows.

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

from origin.models.common.passkey_models import LABEL_MAX_LENGTH, UserPasskey

# A person may hold at most this many passkeys (refused with `passkey_limit_reached`).
MAX_PASSKEYS_PER_USER = 20
# `last_used_at` is written at most this often per row, to keep writes off the sign-in path.
LAST_USED_WRITE_INTERVAL = timedelta(minutes=1)
RP_NAME = "Genos"
CEREMONY_TIMEOUT_MS = 5 * 60 * 1000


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


def check_counter(stored: int, new: int) -> bool:
    """True when the signature counter is acceptable. A stored 0 means the authenticator never
    counted (synced passkeys), so anything goes; once it has counted, every later value must be
    higher, and a report of 0 is a step backwards too (the WebAuthn rule)."""
    if stored > 0:
        return new > stored
    return True


def can_add(user) -> bool:
    return UserPasskey.objects.filter(user=user).count() < MAX_PASSKEYS_PER_USER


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
    """ "iPhone · Safari", "Mac · Chrome". Built from the User-Agent; falls back to "Passkey"."""
    ua = (user_agent or "")[:512]
    device = next((name for rx, name in _DEVICES if rx.search(ua)), "")
    browser = next((name for rx, name in _BROWSERS if rx.search(ua)), "")
    label = " · ".join(part for part in (device, browser) if part)
    return label or "Passkey"
