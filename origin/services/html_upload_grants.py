"""The one-time grant behind an HTML note's upload address (MIP-3440).

`upload_html_note` makes a grant and hands its token to the connected AI, which sends the page with
`Authorization: Upload <token>` (`views/public/mcp/html_upload.py`). The grant says who asked (member,
team, credential) and what the page is for (the target, title, summary and tags), so the upload itself
carries nothing but the page.

- The token is 256 random bits. Only its SHA-256 is a key in the store; the token is kept nowhere.
- It lives `TTL_SECONDS` and is spent by the first upload that reaches the save (`consume`: one
  atomic delete, so of two requests at once one wins).
- It travels in a header, never in the address, which servers and proxies log.
- The store is the shared Redis that reports its errors (`throttle`): when it cannot be reached no
  grant is made and none is honoured.

A grant is not a permission. Every right is judged again when the page arrives.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from typing import Any

from origin.services import throttles

logger = logging.getLogger(__name__)

TTL_SECONDS = 600


class GrantStoreDown(Exception):
    """The store cannot be reached: nothing was made."""


def storage_key(token: str) -> str:
    return "html_upload:" + hashlib.sha256(token.encode()).hexdigest()


def _store():
    return throttles.throttle_cache(breaker=False)


def mint(grant: dict[str, Any]) -> str:
    token = secrets.token_urlsafe(32)
    try:
        _store().set(storage_key(token), grant, TTL_SECONDS)
    except throttles.CACHE_ERRORS as exc:
        logger.warning("html_upload.store_unavailable action=mint", exc_info=True)
        raise GrantStoreDown from exc
    return token


def read(token: str) -> dict[str, Any] | None:
    """The grant, without spending it, or None for one that is unknown, spent or expired."""
    try:
        return _store().get(storage_key(token))
    except throttles.CACHE_ERRORS:
        logger.warning("html_upload.store_unavailable action=read", exc_info=True)
        return None


def consume(token: str) -> bool:
    """Spend the grant: True for exactly one caller."""
    try:
        return bool(_store().delete(storage_key(token)))
    except throttles.CACHE_ERRORS:
        logger.warning("html_upload.store_unavailable action=consume", exc_info=True)
        return False
