"""Sends a single Web Push via VAPID, and retires dead subscriptions.

What happens to a subscription after a refusal:

* 404 / 410: the endpoint is gone. The row is deleted.
* The push service says the subscription belongs to another VAPID key
  (see `_made_with_another_key`): it cannot be delivered to with ours.
  The row is kept and marked inactive, so nothing is lost; the browser
  registering again reactivates it, and housekeeping deletes idle rows.
* Anything else: kept as it is. It may be temporary, or ours to fix.

`pywebpush` is imported lazily so the rest of Django keeps working if the
dependency isn't installed yet (the dispatch simply no-ops with a warning)
— installing it + setting the VAPID env vars "turns on" delivery.

Designed to be safe to call from a worker thread: it takes plain fields
(not an ORM instance) and only touches the DB to prune a gone endpoint.
"""

import base64
import hashlib
import json
import logging
import re
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.db import close_old_connections

from apis.request_id import describe_exception
from origin.models.common.notification_models import PushSubscription
from origin.services.push_endpoints import is_allowed_push_endpoint

logger = logging.getLogger(__name__)


# How long the push service holds a message for a device that is asleep or offline (MIP-3667). A
# day: a mention, a message, an inbox request or a reminder is still wanted when the laptop opens
# again the same day. A push that is useless late (a ringing call) has its own, short one (`ttl`).
PUSH_TTL_SECONDS = 24 * 60 * 60


def _topic(tag) -> str | None:
    """The `Topic` header of a tag: a message still waiting at the push service is replaced by the
    next one of the same topic, so a chat that moved on arrives as one card. At most 32
    characters of the URL-safe base64 alphabet (RFC 8030); a digest, so that the push service is
    told nothing by it."""
    if not tag:
        return None
    return base64.urlsafe_b64encode(hashlib.sha256(str(tag).encode()).digest()[:24]).decode()


def vapid_configured() -> bool:
    return bool(
        getattr(settings, "WEBPUSH_VAPID_PRIVATE_KEY", "")
        and getattr(settings, "WEBPUSH_VAPID_PUBLIC_KEY", "")
    )


# FCM's wording for a 403 on a subscription created with a different key.
_FCM_OTHER_KEY = "do not correspond to the credentials used to create the subscription"
# Apple's `reason` for the same, sent with a 400.
_APPLE_OTHER_KEY = "VapidPkHashMismatch"


def _refusal_reason(response) -> str:
    """A short, safe-to-log code from the push service's answer; never its text."""
    try:
        body = response.text or ""
        if _FCM_OTHER_KEY in body:
            return "other-vapid-key"
        data = json.loads(body)
        # Apple answers {"reason": "..."}, Mozilla {"errno": 109, ...}.
        reason = data.get("reason")
        if isinstance(reason, str) and re.fullmatch(r"[A-Za-z]{1,40}", reason):
            return reason
        errno = data.get("errno")
        if isinstance(errno, int):
            return f"errno-{errno}"
    except Exception:  # noqa: BLE001 — an unreadable body is just "no reason"
        pass
    return "-"


def _made_with_another_key(host: str, status_code, reason: str) -> bool:
    """True only for the two answers that name a key mismatch. A bare 400 or 403 is not enough."""
    if host == "fcm.googleapis.com":
        return status_code == 403 and reason == "other-vapid-key"
    if host.endswith(".push.apple.com"):
        return status_code == 400 and reason == _APPLE_OTHER_KEY
    return False


class _PushSession(requests.Session):
    """A push service answers the POST itself; its redirects are not followed."""

    def post(self, url, data=None, json=None, **kwargs):
        kwargs["allow_redirects"] = False
        return super().post(url, data=data, json=json, **kwargs)


def send_web_push(
    *,
    subscription_id,
    endpoint: str,
    p256dh: str,
    auth: str,
    payload: dict,
    ttl: int = PUSH_TTL_SECONDS,
    urgency: str | None = None,
) -> None:
    """Best-effort single push. Never raises — push is fire-and-forget.

    Runs in a worker thread (see webpush_dispatch), so it manages its own
    DB connection lifecycle: pool threads aren't request threads, so Django
    won't auto-close the connection a prune or deactivation opens. Bracketing with
    `close_old_connections()` clears a stale connection on entry and closes
    this run's on exit, preventing a connection leak / stale-connection
    errors under load.
    """
    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        logger.warning("[webpush] pywebpush not installed; skipping push")
        return

    if not vapid_configured():
        logger.warning("[webpush] VAPID keys not configured; skipping push")
        return

    close_old_connections()
    try:
        # MIP-2886: rows are checked again here, whenever they were stored.
        if not is_allowed_push_endpoint(endpoint):
            PushSubscription.objects.filter(pk=subscription_id).update(is_active=False)
            logger.info(
                "[webpush] deactivated subscription %s (endpoint not accepted)", subscription_id
            )
            return
        headers = {}
        if topic := _topic(payload.get("tag")):
            headers["Topic"] = topic
        # RFC 8030: "high" asks the push service to wake a sleeping device now.
        if urgency:
            headers["Urgency"] = urgency
        webpush(
            subscription_info={
                "endpoint": endpoint,
                "keys": {"p256dh": p256dh, "auth": auth},
            },
            data=json.dumps(payload),
            vapid_private_key=settings.WEBPUSH_VAPID_PRIVATE_KEY,
            vapid_claims={"sub": f"mailto:{settings.WEBPUSH_VAPID_ADMIN_EMAIL}"},
            timeout=10,
            ttl=ttl,
            headers=headers or None,
            requests_session=_PushSession(),
        )
    except WebPushException as exc:
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        if status_code in (404, 410):
            # Endpoint permanently gone — prune so we stop trying.
            PushSubscription.objects.filter(pk=subscription_id).delete()
            logger.info("[webpush] pruned dead subscription %s (%s)", subscription_id, status_code)
            return
        # The host and a short code only: the error's text embeds the push
        # service's response, and the full endpoint is a device identifier (MIP-622).
        host = urlsplit(endpoint).hostname or "-"
        reason = _refusal_reason(response)
        if _made_with_another_key(host, status_code, reason):
            PushSubscription.objects.filter(pk=subscription_id).update(is_active=False)
            logger.info(
                "[webpush] deactivated subscription %s (%s %s %s)",
                subscription_id,
                status_code,
                host,
                reason,
            )
        else:
            logger.warning(
                "[webpush] send failed (%s) host=%s reason=%s", status_code, host, reason
            )
    except Exception as exc:  # noqa: BLE001 — a push must never break the caller
        logger.warning("[webpush] unexpected send error: %s", describe_exception(exc))
    finally:
        # Close this thread's connection so it isn't leaked / reused stale.
        close_old_connections()
