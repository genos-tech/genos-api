"""Which browser a sign-up was made in, so its email link can sign that browser in (MIP-4355).

The answer to a sign-up that says "we sent an email" gives the browser a random secret in an
HttpOnly cookie, and the account remembers the secret's hash. The link in the mail then signs in
only when it is opened with that cookie: the link alone never does.

* Bound to the newest sign-up: a later sign-up for the address forgets the earlier secret.
* Short lived, and used up by the first link that reaches the account.
* The answer to a sign-up is the same, cookie included, whether or not the address is taken.
* Kept in the cache, not on the account row. A cache that cannot be read signs nobody in, and the
  person signs in with their password as before.
"""

from __future__ import annotations

import hashlib
import logging
import secrets

from django.conf import settings
from django.core.cache import cache
from django.urls import reverse

logger = logging.getLogger(__name__)

COOKIE = "signup_browser"
LIFETIME_SECONDS = 60 * 60


def _key(user_id) -> str:
    return f"signup-browser:{user_id}"


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _path() -> str:
    """The cookie is sent to the one route that reads it."""
    return reverse("verify_email_sign_in")


def give(response, *, new_account=None, known_account=None) -> None:
    """Put a new secret in `response`'s cookie. It counts for `new_account` only: for an address
    that already has one, the answer looks the same and any earlier secret of it is forgotten."""
    secret = secrets.token_urlsafe(32)
    try:
        if new_account is not None:
            cache.set(_key(new_account.pk), _hash(secret), LIFETIME_SECONDS)
        elif known_account is not None:
            cache.delete(_key(known_account.pk))
    except Exception:  # noqa: BLE001 - the sign-up stands without it
        logger.warning("sign-up browser secret not stored")
    response.set_cookie(
        COOKIE,
        secret,
        max_age=LIFETIME_SECONDS,
        path=_path(),
        httponly=True,
        secure=settings.AUTH_COOKIE_SECURE,
        samesite=settings.AUTH_COOKIE_SAMESITE,
    )


def take(request, user) -> bool:
    """Whether this browser made the newest sign-up of `user`. Uses the secret up either way."""
    try:
        stored = cache.get(_key(user.pk))
        cache.delete(_key(user.pk))
    except Exception:  # noqa: BLE001 - no cache, no sign-in by link
        logger.warning("sign-up browser secret not read")
        return False
    sent = request.COOKIES.get(COOKIE, "")
    return bool(stored and sent) and secrets.compare_digest(str(stored), _hash(sent))


def drop(response) -> None:
    """Take the used secret out of the browser."""
    response.delete_cookie(COOKIE, path=_path(), samesite=settings.AUTH_COOKIE_SAMESITE)
