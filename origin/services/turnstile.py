"""Cloudflare Turnstile on sign-up, sign-in and password-reset request (MIP-2294).

The web form sends the widget's one-use token as `turnstile_token`; we ask Cloudflare's
siteverify whether a person's browser earned it, before any password is checked.

- **Off unless both** `TURNSTILE_ENFORCE` is on and `TURNSTILE_SECRET_KEY` is set. Off, nothing
  is read and nothing is sent anywhere.
- A missing or refused token is refused. Everything that is not Cloudflare's judgement of the
  token **fails open** with a log line and an ops alert: unreachable, slow, an unreadable
  answer, or our own secret being wrong. The per-address throttles and the per-account backoff still apply.
- Neither the token, the visitor's address, nor anything else about the request is logged.
  The visitor's address is not sent to siteverify (it is optional there, and the widget's own
  call already reaches Cloudflare from the browser).
"""

from __future__ import annotations

import logging

import requests
from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

logger = logging.getLogger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
# The member is waiting on a sign-in button: give up quickly and fail open.
TIMEOUT_SECONDS = 3
# Cloudflare's own maximum; anything longer is not a Turnstile token.
MAX_TOKEN_LENGTH = 2048
TOKEN_FIELD = "turnstile_token"
FAILED_CODE = "human_check_failed"
# `error-codes` that are about us or about Cloudflare, not about the visitor's token.
_OUR_FAULT = {"missing-input-secret", "invalid-input-secret", "bad-request", "internal-error"}


def enforced() -> bool:
    return bool(settings.TURNSTILE_ENFORCE and settings.TURNSTILE_SECRET_KEY)


def passes(token: object) -> bool:
    """May this request go on? Only ever False while `enforced()`."""
    if not enforced():
        return True
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        return False
    try:
        answer = requests.post(
            SITEVERIFY_URL,
            data={"secret": settings.TURNSTILE_SECRET_KEY, "response": token},
            timeout=TIMEOUT_SECONDS,
        )
        answer.raise_for_status()
        result = answer.json()
        if result.get("success") is True:
            return True
        errors = {str(code) for code in result.get("error-codes") or []}
    except Exception as exc:
        # The type only: a requests error's text can carry the URL and more.
        logger.warning("turnstile.unreachable, letting the request through: %s", type(exc).__name__)
        _alert_skipped("turnstile.unreachable", "Human check unreachable: requests let through")
        return True
    if errors & _OUR_FAULT:
        logger.error(
            "turnstile.misconfigured, letting the request through: %s",
            ",".join(sorted(errors & _OUR_FAULT)),
        )
        _alert_skipped("turnstile.misconfigured", "Human check misconfigured: requests let through")
        return True
    return False


def _alert_skipped(key: str, summary: str) -> None:
    from origin.services import ops_alerts  # noqa: PLC0415 — imports models

    ops_alerts.note_check_skipped(key, summary)


def refusal(request) -> Response | None:
    """The 400 to answer with, or None to carry on."""
    body = getattr(request, "data", None)
    token = body.get(TOKEN_FIELD) if hasattr(body, "get") else None
    if passes(token):
        return None
    return Response(
        {"code": FAILED_CODE, "detail": "The human check did not pass. Please try again."},
        status=status.HTTP_400_BAD_REQUEST,
    )
