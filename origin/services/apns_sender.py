"""Sends one notification to one iPhone, straight to Apple (MIP-3487): APNs over HTTP/2 with a
token key (`settings.APNS_*`). No push service of anybody else is in between.

What happens to a device after a refusal:

* 410 (`Unregistered`, `ExpiredToken`): the app is gone from the phone. The row is deleted.
* 400 `BadDeviceToken` or `DeviceTokenNotForTopic`: the token cannot be reached as it was
  registered. The row is kept and marked inactive; the app registering again turns it back on.
* Anything else: kept as it is. It may be temporary, or ours to fix.

A call goes to a phone's other token (`send_ring`, MIP-4046). Apple refusing that one says nothing
about the first: only it is forgotten, and the phone is told of calls like of everything else.

Safe to call from a worker thread: it takes plain fields and only touches the DB to retire a token.
The log never holds a token or anything of the notification.
"""

import json
import logging
import re
import threading
import time

import httpx
import jwt
from django.conf import settings
from django.db import close_old_connections

from apis.request_id import describe_exception
from origin.models.common.notification_models import AppPushDevice

logger = logging.getLogger(__name__)

# A ring for a phone that is offline now is not kept: later there is nobody to answer. Apple asks
# for a few seconds at most.
RING_TTL_SECONDS = 5
# How long Apple holds a notification for a phone that is off or offline: as long as Web Push.
TTL_SECONDS = 24 * 60 * 60
# Apple refuses a provider token older than an hour, and a new one more often than every 20 minutes.
_TOKEN_LIFETIME_SECONDS = 40 * 60
_TIMEOUT_SECONDS = 10


class _KeepTokensOutOfLogs(logging.Filter):
    """httpx logs every request's address at INFO, and Apple's address holds the device token."""

    def filter(self, record):
        return "/3/device/" not in record.getMessage()


logging.getLogger("httpx").addFilter(_KeepTokensOutOfLogs())

_TAKEN = "taken"
_DEAD = frozenset({"Unregistered", "ExpiredToken"})
_UNREACHABLE = frozenset({"BadDeviceToken", "DeviceTokenNotForTopic"})

# One request at a time on the one connection: the volume is small, and the HTTP/2 client is not
# safe to share between threads.
_lock = threading.Lock()
_client: httpx.Client | None = None
# ((key id, team id, key), token, when it was made)
_token: tuple[tuple[str, str, str], str, float] | None = None


def apns_configured() -> bool:
    return bool(
        getattr(settings, "APNS_PRIVATE_KEY", "")
        and getattr(settings, "APNS_KEY_ID", "")
        and getattr(settings, "APNS_TEAM_ID", "")
    )


def _new_client() -> httpx.Client:
    # An idle connection is kept: Apple asks for one that stays open, not one per notification.
    return httpx.Client(
        http2=True,
        timeout=_TIMEOUT_SECONDS,
        limits=httpx.Limits(max_connections=2, keepalive_expiry=600),
    )


def _http() -> httpx.Client:
    global _client
    if _client is None:  # made on first use, so after a gunicorn fork
        _client = _new_client()
    return _client


def reset() -> None:
    """Forget the connection and the provider token (tests)."""
    global _client, _token
    with _lock:
        if _client is not None:
            _client.close()
        _client, _token = None, None


def _provider_token() -> str:
    global _token
    made_from = (settings.APNS_KEY_ID, settings.APNS_TEAM_ID, settings.APNS_PRIVATE_KEY)
    now = time.time()
    if _token and _token[0] == made_from and now - _token[2] < _TOKEN_LIFETIME_SECONDS:
        return _token[1]
    token = jwt.encode(
        {"iss": settings.APNS_TEAM_ID, "iat": int(now)},
        settings.APNS_PRIVATE_KEY,
        algorithm="ES256",
        headers={"kid": settings.APNS_KEY_ID},
    )
    _token = (made_from, token, now)
    return token


def _reason(response: httpx.Response) -> str:
    """Apple's code for a refusal (`{"reason": "..."}`), safe to log."""
    try:
        reason = json.loads(response.content).get("reason")
    except (ValueError, AttributeError):
        return "-"
    return reason if isinstance(reason, str) and re.fullmatch(r"[A-Za-z]{1,40}", reason) else "-"


def _post(url: str, headers: dict, payload: bytes) -> httpx.Response:
    headers = {**headers, "authorization": f"bearer {_provider_token()}"}
    try:
        return _http().post(url, content=payload, headers=headers)
    except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError):
        # A kept connection that Apple closed meanwhile. Once more on a new one.
        return _http().post(url, content=payload, headers=headers)


def send_app_push(
    *,
    device_pk,
    token: str,
    environment: str,
    topic: str,
    payload: bytes,
    collapse_id: str,
    ttl: int = TTL_SECONDS,
    urgent: bool = True,
) -> bool:
    """Best-effort single notification. Never raises. True when Apple took it. `urgent=False`:
    Apple may wait for a good moment for the phone's battery."""
    headers = {
        "apns-topic": topic,
        "apns-push-type": "alert",
        "apns-expiration": str(int(time.time()) + ttl),
        **({"apns-collapse-id": collapse_id} if collapse_id else {}),
        **({} if urgent else {"apns-priority": "5"}),
    }
    reason = _send(environment, token, headers, payload)
    # Only the row that still holds this token: the app may have registered a new one since.
    if reason in _DEAD:
        _retire(device_pk, reason, lambda rows: rows.delete(), token=token)
    elif reason in _UNREACHABLE:
        _retire(device_pk, reason, lambda rows: rows.update(is_active=False), token=token)
    return reason == _TAKEN


def send_ring(*, device_pk, voip_token: str, environment: str, topic: str, payload: bytes) -> bool:
    """A call, for the phone's own call screen. Never raises. True when Apple took it."""
    headers = {
        "apns-topic": f"{topic}.voip",
        "apns-push-type": "voip",
        "apns-expiration": str(int(time.time()) + RING_TTL_SECONDS),
    }
    reason = _send(environment, voip_token, headers, payload)
    if reason in _DEAD | _UNREACHABLE:
        _retire(device_pk, reason, lambda rows: rows.update(voip_token=""), voip_token=voip_token)
    return reason == _TAKEN


def _retire(device_pk, reason: str, change, **token) -> None:
    close_old_connections()
    try:
        change(AppPushDevice.objects.filter(pk=device_pk, **token))
        logger.info("[apns] retired a token of device %s (%s)", device_pk, reason)
    except Exception as exc:  # noqa: BLE001 — a push must never break the caller
        logger.warning("[apns] could not retire a token: %s", describe_exception(exc))
    finally:
        close_old_connections()


def _send(environment: str, token: str, headers: dict, payload: bytes) -> str:
    """Apple's answer to one request: `_TAKEN`, its code for a refusal, or "" when there is none."""
    global _token
    if not apns_configured():
        return ""
    host = settings.APNS_HOSTS.get(environment)
    if not host:
        return ""
    headers = {"apns-priority": "10", **headers}
    try:
        url = f"{host}/3/device/{token}"
        with _lock:
            response = _post(url, headers, payload)
            if response.status_code == 403 and _reason(response) == "ExpiredProviderToken":
                _token = None
                response = _post(url, headers, payload)
        if response.status_code == 200:
            return _TAKEN
        reason = _reason(response)
        if response.status_code == 410:
            return reason if reason in _DEAD else "Unregistered"
        if reason in _DEAD or (response.status_code == 400 and reason in _UNREACHABLE):
            return reason
        logger.warning("[apns] send failed (%s) reason=%s", response.status_code, reason)
    except Exception as exc:  # noqa: BLE001 — a push must never break the caller
        logger.warning("[apns] unexpected send error: %s", describe_exception(exc))
    return ""
