"""`python manage.py rotation_check` — did this container load the rotated secrets? (MIP-2687)

Run by `rotate` (genos-platform tools/rotate) over `railway ssh` after each deploy. Prints one
JSON line: a short SHA-256 of each secret's raw variable, how session tokens are signed, and
whether OpenSearch answers with the loaded settings.
Never a value. Every listed secret is random or vendor-issued, so twelve hex characters of its
hash say "same" or "different" and nothing else; a password a person chose must not be added.
Writes nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import time

from django.conf import settings
from django.core.management.base import BaseCommand

NAMES = (
    "ANYMAIL_RESEND_SIGNING_SECRET",
    "BLIND_INDEX_KEYS",
    "CLAUDE_API_KEY",
    "COLLAB_INTERNAL_SECRET",
    "DJANGO_SECRET_KEY",
    "EXTERNAL_CRON_HEARTBEAT_TOKEN",
    "FIELD_ENCRYPTION_KEYS",
    "FILE_PURGE_TRIGGER_TOKEN",
    "GEMINI_API_KEY",
    "GEMINI_SA_BASE64",
    "GIPHY_API_KEY",
    "GITHUB_APP_CLIENT_SECRET",
    "GITHUB_APP_PRIVATE_KEY",
    "GITHUB_APP_WEBHOOK_SECRET",
    "GITHUB_OAUTH_CLIENT_SECRET",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "JWT_PRIVATE_KEY",
    "JWT_SECRET_KEY",
    "OPENAI_API_KEY",
    "OPENSEARCH_PASSWORD",
    "OPS_HEALTH_TOKEN",
    "RESEND_API_KEY",
    "SOCKETS_INTERNAL_SECRET",
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "TAVILY_API_KEY",
    "WEBPUSH_VAPID_PRIVATE_KEY",
)
# What this release can do, so `rotate` never starts a step an older release would break on.
FEATURES = ("django_secret_fallbacks", "jwt_extra_public_keys")


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def token_report() -> dict:
    """Sign and verify one ten-second token that names no user."""
    from rest_framework_simplejwt.exceptions import TokenBackendError
    from rest_framework_simplejwt.state import token_backend

    payload = {"token_type": "rotation_check", "exp": int(time.time()) + 10}
    try:
        ok = token_backend.decode(token_backend.encode(payload))["token_type"] == "rotation_check"
    except TokenBackendError:
        ok = False
    return {
        "algorithm": token_backend.signing_algorithm,
        "signs_and_verifies": ok,
        "accepts_hs256": token_backend.accept_hs256,
    }


def search_report() -> dict:
    """One cheap request with this container's settings (TLS and sign-in). The error is its
    class name only: a message could quote a setting."""
    from origin.search_engine.opensearch_client import get_client

    try:
        get_client().info(request_timeout=10)
    except Exception as exc:  # noqa: BLE001 - any failure is the answer
        return {"ok": False, "error": type(exc).__name__}
    return {"ok": True}


class Command(BaseCommand):
    help = "Which secrets this container loaded (fingerprints) and how it signs session tokens."

    def handle(self, *args, **options):
        fingerprints = {n: fingerprint(os.environ[n]) for n in NAMES if os.environ.get(n)}
        self.stdout.write(
            json.dumps(
                {
                    "fingerprints": fingerprints,
                    "jwt": token_report(),
                    "opensearch": search_report(),
                    "keyrings": {
                        "FIELD_ENCRYPTION_KEYS": len(settings.FIELD_ENCRYPTION_KEYS),
                        "BLIND_INDEX_KEYS": len(settings.BLIND_INDEX_KEYS),
                    },
                    "features": list(FEATURES),
                }
            )
        )
