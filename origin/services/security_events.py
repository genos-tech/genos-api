"""Write the security audit log (MIP-725).

`record_security_event` is the one writer of `SecurityEvent`. Call it
at the point an action is known to have happened (or been refused),
with whatever the call site knows; it fills in the rest from the active
request — IP, user agent, and whether the caller came in through the
app, an API key, MCP or the agent.

**It never raises.** An audit row that can't be written must not turn a
successful sign-in or export into a 500, so a failure logs at ERROR and
the action goes ahead. Every row is also logged as a `security.event`
line, so the Railway logs hold a copy even when the insert failed. The line
has no client address (the row has it; the line's event id leads there):
Railway keeps logs for a period nobody has documented (MIP-1788).

**Alerts.** Two anomalies write an `alert.*` row and log a
`security.alert` WARNING:

- every data export, since one export is a whole account's data leaving;
- a burst of refused requests from one caller: `SECURITY_FORBIDDEN_BURST`
  403s within a minute (`ForbiddenBurstMiddleware`). That is what
  walking through someone else's ids looks like.

Two more page the operator only, with no row in anyone's security log (`page_operator_only`):

- many 401s from one address (`note_unauthenticated`);
- a key or connected app used from a new address (`SECURITY_NEW_ADDRESS_ALERTS`, off by default).

Every `alert.*` row also opens an `OpsAlert`, which `ops_alert_tick`
mails to `OPS_ALERT_EMAIL` (MIP-772). The WARNING line stays, as the
copy in the logs; search them for `security.alert`. WARNING rather than
ERROR because ERROR on this logger is what the cron tripwire treats as
a failed run.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import time
from datetime import timedelta

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from rest_framework.throttling import BaseThrottle

from apis.log_redaction import ip_marker
from origin.middleware import current_user
from origin.models.common.security_event_models import (
    SecurityAction,
    SecurityEvent,
    SecuritySource,
)
from origin.services import throttles
from origin.services.pii_mask import is_address, mask_email

logger = logging.getLogger(__name__)

# MCP is an API-key route like the rest of the public API; only the path
# tells it apart.
_MCP_PATH = "/api/public/v1/mcp"

# Alerts that only page the operator: no `SecurityEvent` row is written, so these are not
# `SecurityAction` choices.
ALERT_UNAUTHENTICATED_BURST = "alert.unauthenticated_burst"
ALERT_NEW_ADDRESS = "alert.new_address"

_LABEL_MAX = 254

# What a failed sign-in stores when the box held something that is not an address.
NOT_AN_ADDRESS = "(not an address)"
_UA_MAX = 512


# The four actions that repeat per key or connection and address and hour (MIP-1789): most of the
# table's rows, and little audit value once a breach window has passed. They keep 90 days
# (`retention_purge`, policy `security_events_high_volume`, off until a period is set); every other
# action keeps `retention_days()`.
HIGH_VOLUME_ACTIONS = (
    SecurityAction.API_KEY_USED,
    SecurityAction.API_KEY_REJECTED,
    SecurityAction.MCP_USED,
    SecurityAction.MCP_REJECTED,
)


def retention_days() -> int:
    """How long events are kept: `SECURITY_EVENT_RETENTION_DAYS`, never
    under the floor. A trail that is gone by the time a breach is noticed
    is no trail."""
    return max(
        int(getattr(settings, "SECURITY_EVENT_RETENTION_DAYS", 365)),
        int(getattr(settings, "SECURITY_EVENT_RETENTION_MIN_DAYS", 90)),
    )


def prune_before():
    return timezone.now() - timedelta(days=retention_days())


def delete_rows(qs) -> int:
    """Delete the rows of `qs` (a `SecurityEvent` queryset), for a retention policy that names
    them by action. The append-only guard refuses every ORM delete, so this goes past it the way
    `SecurityEventQuerySet.prune` does; it is the only other place a row leaves. Batches are the
    caller's (`retention._apply`)."""
    deleted, _ = models.QuerySet.delete(qs)
    return deleted


def blank_network_fields(qs, *, batch: int = 1_000) -> int:
    """Clear `ip` and `user_agent` on the rows of `qs` (a `SecurityEvent` queryset), in batches.
    Every other column stays: the action, the time, the team and the actor are the record.
    Returns how many rows changed. Used when the person a row is about has been deleted
    (MIP-1789). Like `delete_rows`, it goes past the append-only guard, and only for these two
    columns."""
    from origin.models.common.security_event_models import SecurityEvent  # noqa: PLC0415

    changed = 0
    while True:
        ids = list(qs.values_list("pk", flat=True)[:batch])
        if not ids:
            break
        changed += models.QuerySet.update(
            SecurityEvent.objects.filter(pk__in=ids), ip=None, user_agent=""
        )
        if len(ids) < batch:
            break
    return changed


def client_ip(request) -> str | None:
    """The caller's address, resolved the way the throttles resolve it
    (`NUM_PROXIES` makes it the address Railway's proxy saw, not one a
    client wrote into X-Forwarded-For). None unless it is one address."""
    if request is None:
        return None
    raw = BaseThrottle().get_ident(request) or ""
    try:
        return str(ipaddress.ip_address(raw.strip()))
    except ValueError:
        return None


def _api_key(request):
    """The credential that made the request (an API key, or another kind that satisfies
    `Credential`, MIP-1078), or None. Named for the key it was written for."""
    from origin.views.public.credentials import credential_of  # noqa: PLC0415

    return credential_of(request)


def _source(request, key=None) -> tuple[str, str | None]:
    """(`SecuritySource`, api key id) for the request."""
    via = getattr(current_user._state, "via", None)
    if via is not None and via.get("kind") == "agent":
        return SecuritySource.AGENT, None
    if request is None:
        return SecuritySource.SYSTEM, None
    key = key or _api_key(request)
    if key is not None:
        path = (getattr(request, "path", "") or "").rstrip("/")
        return (SecuritySource.MCP if _on_mcp(path) else SecuritySource.API_KEY), str(key.id)
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return SecuritySource.APP, None
    return SecuritySource.ANONYMOUS, None


def _label(user) -> str:
    if user is None:
        return ""
    return str(getattr(user, "email", "") or getattr(user, "pk", ""))[:_LABEL_MAX]


def _log_actor(event) -> str:
    """Who to name in the log line: the user id, or the label when it isn't
    an email. A failed sign-in has no user, and its label is the address
    that was typed; the row keeps it, and the line's event id leads there
    (MIP-622)."""
    if event.actor_id:
        return str(event.actor_id)
    label = event.actor_label or ""
    if not label:
        return "-"
    return "[EMAIL]" if "@" in label else label


def typed_address_label(typed) -> str:
    """The label for text a visitor typed into an email box before anyone is
    known: the address, masked, when the whole of it is one; else a fixed word.

    The box is where a password gets pasted by mistake, and `mask_email` keeps
    every character that is not an address (MIP-1789). The row only needs to say
    whose account was tried, which the target and the masked address do."""
    text = str(typed or "").strip()
    if not text:
        return ""
    return mask_email(text) if is_address(text) else NOT_AN_ADDRESS


def user_label(user_id) -> str:
    """A target user's email, captured now because the row keeps no FK
    and deletion anonymises the address. Empty if it can't be read."""
    from django.contrib.auth import get_user_model  # noqa: PLC0415

    try:
        email = get_user_model().objects.filter(pk=user_id).values_list("email", flat=True).first()
    except Exception:
        return ""
    return str(email or "")[:_LABEL_MAX]


def _mail_mfa_change(action: str, event, metadata: dict) -> None:
    """Mailed from the event, so every code path that changes two-factor tells its owner."""
    from origin.services import mfa_alert  # noqa: PLC0415 — it imports this module's users

    if action == SecurityAction.OPERATOR_MFA_RESET:
        kind = mfa_alert.PASSKEYS_RESET if metadata.get("passkeys_only") else mfa_alert.RESET
        mfa_alert.notify(event.target_id, event=kind)
        return
    kind = mfa_alert.DISABLED if action == SecurityAction.MFA_DISABLED else mfa_alert.RECOVERY_USED
    mfa_alert.notify(event.actor_id, event=kind)


def record_security_event(
    action: str,
    *,
    request=None,
    actor=None,
    actor_label: str = "",
    api_key=None,
    team_id=None,
    target_type: str = "",
    target_id="",
    target_label: str = "",
    metadata: dict | None = None,
    force_source: str | None = None,
) -> SecurityEvent | None:
    """Append one event. Returns it, or None if it couldn't be written.

    `request` defaults to the one `CurrentUserMiddleware` holds, and
    `actor` to the acting user, so most call sites pass only the action,
    the team and the target. Pass `actor` when the request's user isn't
    the one acting: a sign-in, where nobody is authenticated yet.
    `actor_label` is for when there is no user at all, such as the
    address a failed sign-in tried. Both labels are stored with any email
    in them masked (`k***@gmail.com`, `pii_mask.mask_email`), here and
    not at the call sites: the row outlives the user, and a dump of this
    table must not hand over addresses (MIP-765). `api_key` is for the authenticator,
    which runs before DRF has put the key on the request; anywhere else
    it is read from `request.auth`. `force_source` overrides what is worked out
    from the request, for a caller that has no request to work it out
    from: the operator command passes `SecuritySource.OPERATOR`.
    """
    try:
        if request is None:
            request = getattr(current_user._state, "request", None)
        if actor is None:
            user = getattr(request, "user", None) if request is not None else None
            if user is not None and getattr(user, "is_authenticated", False):
                actor = user
            else:
                actor = current_user.get_current_user()
        source, api_key_id = _source(request, api_key)
        if source == SecuritySource.ANONYMOUS and actor is not None:
            # Not authenticated, but it proved who it was another way: a
            # password, an OAuth round trip, a reset token, the cookie
            # being signed out. That is a person using the app.
            source = SecuritySource.APP
        if force_source:
            source = force_source
        meta = getattr(request, "META", None) or {}
        # A savepoint, so a failed insert can't poison a transaction the
        # caller is in the middle of.
        with transaction.atomic():
            event = SecurityEvent.objects.create(
                action=action,
                actor_id=getattr(actor, "pk", None),
                actor_label=mask_email(actor_label or _label(actor))[:_LABEL_MAX],
                team_id=team_id or None,
                target_type=target_type,
                target_id=str(target_id or "")[:64],
                target_label=mask_email(str(target_label or ""))[:_LABEL_MAX],
                source=source,
                api_key_id=api_key_id,
                ip=client_ip(request),
                user_agent=str(meta.get("HTTP_USER_AGENT") or "")[:_UA_MAX],
                metadata=metadata or {},
            )
    except Exception:
        logger.exception("security.event write failed action=%s", action)
        return None

    logger.info(
        "security.event id=%s action=%s actor=%s team=%s target=%s:%s source=%s",
        event.event_id,
        event.action,
        _log_actor(event),
        event.team_id or "-",
        event.target_type or "-",
        event.target_id or "-",
        event.source,
    )
    if action in (
        SecurityAction.MFA_DISABLED,
        SecurityAction.MFA_RECOVERY_USED,
        SecurityAction.OPERATOR_MFA_RESET,
    ):
        _mail_mfa_change(action, event, metadata or {})
    elif action == SecurityAction.EXPORT:
        _alert(SecurityAction.ALERT_EXPORT, event, {"summary": "account data exported"})
    elif action.startswith("alert."):
        _page(event)
    elif action == SecurityAction.PASSKEY_SUSPENDED and (metadata or {}).get("paused"):
        # Mailed from the event, so every code path that pauses a passkey tells its owner.
        # `paused` is false for the detector's shadow mode, which only records.
        from origin.services import passkey_alert  # noqa: PLC0415 — it imports this module

        passkey_alert.notify_paused(event.target_id)
    elif action == SecurityAction.CREDENTIAL_SUSPENDED:
        # Written only when a key or app really was paused (`credential_guard.suspend`).
        from origin.services import credential_pause_alert  # noqa: PLC0415

        credential_pause_alert.notify_paused(
            event.target_type, event.target_id, reason=(metadata or {}).get("reason", "")
        )
    return event


def page_operator_only(action: str, *, request, metadata: dict, api_key=None) -> None:
    """Page the operator about an `alert.*` without writing a security event, so nothing appears
    in anyone's security log (MIP-2636). Who it is about is worked out as `record_security_event`
    does; pass `api_key` from inside the authenticator, as there. Never raises."""
    try:
        user = api_key.user if api_key is not None else getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            user = current_user.get_current_user()
        source, api_key_id = _source(request, api_key)
        _page(
            SecurityEvent(  # never saved: only what the alert is worded and keyed from
                action=action,
                actor_id=getattr(user, "pk", None),
                source=source,
                api_key_id=api_key_id,
                ip=client_ip(request),
                metadata=metadata,
            )
        )
    except Exception:
        logger.exception("security.alert page failed action=%s", action)


def _page(event: SecurityEvent) -> None:
    from origin.services import ops_alerts  # noqa: PLC0415 — imports models

    ops_alerts.raise_security_alert(event)


def _alert(action: str, cause: SecurityEvent, metadata: dict) -> None:
    """Write the alert row for `cause` and log the WARNING that is the
    alert itself. The line goes out even if the row can't be written."""
    logger.warning(
        "security.alert action=%s actor=%s source=%s cause=%s %s",
        action,
        _log_actor(cause),
        cause.source,
        cause.event_id,
        " ".join(f"{k}={v}" for k, v in metadata.items()),
    )
    try:
        with transaction.atomic():
            alert = SecurityEvent.objects.create(
                action=action,
                actor_id=cause.actor_id,
                # Masked again, not copied as stored: a cause written before
                # MIP-765 (or before its backfill ran) still holds the address.
                actor_label=mask_email(cause.actor_label),
                team_id=cause.team_id,
                target_type="security_event",
                target_id=str(cause.event_id),
                source=cause.source,
                api_key_id=cause.api_key_id,
                ip=cause.ip,
                user_agent=cause.user_agent,
                metadata=metadata,
            )
    except Exception:
        logger.exception("security.alert write failed action=%s", action)
        return
    _page(alert)


def _first_in_window(key: str, seconds: int) -> bool:
    """True the first time `key` is seen in `seconds`. Counts in the
    throttle cache behind its breaker; True with the cache down, so an
    outage records too much rather than nothing."""
    try:
        return bool(throttles.throttle_cache().add(key, 1, seconds))
    except throttles.CACHE_ERRORS as exc:
        if not isinstance(exc, throttles.CacheDown):
            throttles._trip_breaker()
        return True
    except Exception:
        return True


# ── The phone app's session ─────────────────────────────────────────────

# Longer than an access token lives, so one renewal gives one row.
_DROPPED_WINDOW = 24 * 3600


def note_dropped_app_token(user, session_id: str, generation: int) -> None:
    """The access token of a phone renewal that was dropped was used (`app_sessions`)."""
    if _first_in_window(f"secevt:appdropped:{session_id}:{generation}", _DROPPED_WINDOW):
        record_security_event(
            SecurityAction.DROPPED_TOKEN_USED, actor=user, metadata={"app": "phone"}
        )


# ── API-key use ─────────────────────────────────────────────────────────

_KEY_USE_WINDOW = 3600
_NEW_ADDRESS_DAYS = 30
_DAY = 24 * 3600


def _key_label(key) -> str:
    return f"{key.name} ({key.prefix})"


def new_address_alerts_on() -> bool:
    """`SECURITY_NEW_ADDRESS_ALERTS=operator`; anything else is off."""
    return os.environ.get("SECURITY_NEW_ADDRESS_ALERTS", "").strip().lower() == "operator"


def _check_new_address(request, action, credential, user_id, ip, ref: str) -> None:
    """Notice a use from an address not seen for this key or app in 30 days (MIP-2636). Not the
    first use of a credential, which has no earlier address to differ from. Called before the
    use's own row is written. Never raises.

    The shadow log line names the credential, never the address. With the alert on, the operator
    is paged (the address is in the alert, as in every security alert), at most once per
    credential per day.
    """
    shadow = getattr(settings, "SECURITY_NEW_ADDRESS_SHADOW", True)
    alert = new_address_alerts_on()
    if not ip or not (shadow or alert):
        return
    try:
        earlier = SecurityEvent.objects.filter(
            actor_id=user_id,
            action=action,
            target_id=str(credential.id),
            ts_created_at__gte=timezone.now() - timedelta(days=_NEW_ADDRESS_DAYS),
        )
        if not earlier.exists() or earlier.filter(ip=ip).exists():
            return
        if shadow:
            logger.info("security.shadow new_address %s days=%s", ref, _NEW_ADDRESS_DAYS)
        day = int(time.time() // _DAY)
        if alert and _first_in_window(f"secnewaddr:{ref}:{day}", _DAY * 2):
            page_operator_only(ALERT_NEW_ADDRESS, request=request, metadata={}, api_key=credential)
    except Exception:
        logger.exception("security.new address check failed")


def note_api_key_used(request, key) -> None:
    """Record that `key` made a request, once per key, IP and hour.

    A row per request would be the public API's write cost doubled. Once
    an hour per address answers what a leak needs answered: was the key
    used, when, and from where. A new address is recorded by the first
    request that comes from it.

    `request` is the Django request: this runs inside DRF's
    authentication, where reading the DRF request's `.auth` would start
    authentication over again.
    """
    ip = client_ip(request)
    hour = int(time.time() // _KEY_USE_WINDOW)
    if not _first_in_window(f"seckeyuse:{key.id}:{ip}:{hour}", _KEY_USE_WINDOW * 2):
        return
    _check_new_address(
        request, SecurityAction.API_KEY_USED, key, key.user_id, ip, f"key:{key.id}"
    )
    record_security_event(
        SecurityAction.API_KEY_USED,
        request=request,
        actor=key.user,
        api_key=key,
        team_id=key.team_id,
        target_type="api_key",
        target_id=key.id,
        target_label=_key_label(key),
        metadata={"path": request.path, "method": request.method},
    )


def note_api_key_rejected(request, key, reason: str) -> None:
    """Record a refused API key, once per key (or, for a key we don't
    know, per address), reason and hour.

    A known key that was revoked or expired is the interesting case:
    that is a leaked key being tried. An unknown one is recorded too, by
    address only; nothing of the presented value is stored.
    """
    ip = client_ip(request)
    hour = int(time.time() // _KEY_USE_WINDOW)
    who = f"key:{key.id}" if key is not None else f"ip:{ip}"
    if not _first_in_window(f"seckeyrej:{who}:{reason}:{hour}", _KEY_USE_WINDOW * 2):
        return
    record_security_event(
        SecurityAction.API_KEY_REJECTED,
        request=request,
        actor=key.user if key is not None else None,
        api_key=key,
        team_id=key.team_id if key is not None else None,
        target_type="api_key" if key is not None else "",
        target_id=key.id if key is not None else "",
        target_label=_key_label(key) if key is not None else "",
        metadata={"reason": reason, "path": request.path, "method": request.method},
    )


# ── 403 bursts ──────────────────────────────────────────────────────────

_BURST_WINDOW = 60


def forbidden_burst_threshold() -> int:
    return int(getattr(settings, "SECURITY_FORBIDDEN_BURST", 20))


def _caller(request) -> str | None:
    """Whom a refusal counts against: the API key, else the user.
    Anonymous refusals aren't counted; the per-IP auth throttles cover
    those."""
    key = _api_key(request)
    if key is not None:
        return key.audit_ref()
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return f"user:{user.pk}"
    return None


def note_forbidden(request) -> None:
    """Count one 403 for the caller; alert when the count reaches the
    threshold.

    Fixed one-minute windows in the throttle cache. The alert fires on
    the request that reaches the threshold exactly, so a scan of a
    thousand ids is one alert per minute, not a thousand. With the cache
    down nothing is counted, and the request is unaffected.
    """
    who = _caller(request)
    if who is None:
        return
    key = f"secburst:{who}:{int(time.time() // _BURST_WINDOW)}"
    try:
        cache = throttles.throttle_cache()
        count = 1 if cache.add(key, 1, _BURST_WINDOW * 2) else cache.incr(key)
    except throttles.CACHE_ERRORS as exc:
        if not isinstance(exc, throttles.CacheDown):
            throttles._trip_breaker()
        return
    except Exception:
        return
    if count != forbidden_burst_threshold():
        return
    logger.warning(
        "security.alert action=%s %s refused=%s window_seconds=%s path=%s",
        SecurityAction.ALERT_FORBIDDEN_BURST,
        who,
        count,
        _BURST_WINDOW,
        request.path,
    )
    record_security_event(
        SecurityAction.ALERT_FORBIDDEN_BURST,
        request=request,
        metadata={
            "refused": count,
            "window_seconds": _BURST_WINDOW,
            "path": request.path,
            "method": request.method,
        },
    )
    _tell_owner_of_burst(request, count)
    try:
        from origin.services import credential_guard  # noqa: PLC0415

        credential_guard.on_burst(_api_key(request), request, count)
    except Exception:
        logger.exception("security.burst suspension failed")


def _tell_owner_of_burst(request, count: int) -> None:
    """A burst by a KEY or connected app tells its owner (MIP-2063): a leaked credential walking
    other people's ids is the case the alert exists for, and the owner is the one who can revoke
    it. A person's own browser session is not an AI app and is not told. At most one notice per
    credential per hour, so a long scan is one notice, not one a minute. Never raises."""
    try:
        credential = _api_key(request)
        if credential is None:
            return
        hour = int(time.time() // _KEY_USE_WINDOW)
        if not _first_in_window(f"secburstnotice:{credential.audit_ref()}:{hour}", 7200):
            return
        from origin.services import mcp_notice  # noqa: PLC0415

        mcp_notice.notify_credential_event(
            credential=credential,
            notice=mcp_notice.refusal_burst_notice(count, _BURST_WINDOW),
            tool_name="refusal_burst",
        )
    except Exception:
        logger.exception("security.refusal burst notice failed")


def note_refusal() -> None:
    """Count one refusal that never became a 403, for the request in flight.

    The burst alert was blind to the probing it exists for. A refused MCP
    tool call is HTTP 200 with `isError: true`, and a tenant guard answers
    404 on purpose (a 403 would confirm the id names something real). Both
    are an authorization failure, and neither passes through
    `ForbiddenBurstMiddleware`, so a leaked key walking other teams' ids
    never tripped the alert (MIP-744).

    Call this AT THE GUARD, on the branch where the row exists and the
    caller may not have it, not from a status code: a 404 for an id that
    never existed, or a stale link to a deleted row, is a typo and not a
    probe. The response the caller gets is unchanged.

    Takes no request: it reads the one `CurrentUserMiddleware` holds, as
    `record_security_event` does, so a guard deep in a view needs nothing
    threaded through. Counts into the same per-caller window as a real 403,
    so a mix of the two reaches the one threshold. Never raises: a counting
    failure must not turn a refusal into a 500.
    """
    try:
        request = getattr(current_user._state, "request", None)
        if request is None:
            return
        note_forbidden(request)
    except Exception:
        logger.exception("security.refusal count failed")


# ── 401 bursts ──────────────────────────────────────────────────────────

_UNAUTH_WINDOW = 600


def unauthenticated_burst_threshold() -> int:
    """`SECURITY_UNAUTH_BURST_THRESHOLD`: 401s from one address in ten minutes. High on purpose,
    so expired sessions being refreshed never reach it."""
    try:
        return int(os.environ.get("SECURITY_UNAUTH_BURST_THRESHOLD", "").strip() or 300)
    except ValueError:
        return 300


def note_unauthenticated(request) -> None:
    """Count one 401 against the caller's address; page the operator at the threshold.

    One INCR per 401 and nothing on any other answer. The alert fires on the request that
    reaches the threshold exactly. With the cache down nothing is counted. Never raises.
    """
    try:
        ip = client_ip(request)
        if ip is None:
            return
        window = int(time.time() // _UNAUTH_WINDOW)
        key = f"secauth401:{ip_marker(ip)}:{window}"
        cache = throttles.throttle_cache()
        # INCR first: one round trip for every 401 after the first of a window.
        try:
            count = cache.incr(key)
        except ValueError:
            count = 1 if cache.add(key, 1, _UNAUTH_WINDOW * 2) else cache.incr(key)
    except throttles.CACHE_ERRORS as exc:
        if not isinstance(exc, throttles.CacheDown):
            throttles._trip_breaker()
        return
    except Exception:
        return
    if count != unauthenticated_burst_threshold():
        return
    logger.warning(
        "security.alert action=%s client=%s refused=%s window_seconds=%s path=%s",
        ALERT_UNAUTHENTICATED_BURST,
        ip_marker(ip),
        count,
        _UNAUTH_WINDOW,
        request.path,
    )
    page_operator_only(
        ALERT_UNAUTHENTICATED_BURST,
        request=request,
        metadata={
            "refused": count,
            "window_seconds": _UNAUTH_WINDOW,
            "path": request.path,
            "method": request.method,
        },
    )


class ForbiddenBurstMiddleware:
    """Counts every 403 the app answers, wherever it came from, and every 401.

    A middleware, not a DRF exception handler, because most refusals
    here are an inline `Response(status=403)` and MCP's are JSON-RPC
    errors; neither goes through the exception handler. It reads
    `request.user` and `request.auth` after the view, once DRF has
    mirrored the authenticated caller onto the Django request.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code == 403:
            note_forbidden(request)
        elif response.status_code == 401:
            note_unauthenticated(request)
        return response


# ── Connected-app (OAuth) use ───────────────────────────────────────────


def note_mcp_used(request, credential) -> None:
    """Record that a connected app made a call, once per connection, IP and hour: the same
    answer `note_api_key_used` gives for a key (was it used, when, from where)."""
    ip = client_ip(request)
    hour = int(time.time() // _KEY_USE_WINDOW)
    if not _first_in_window(f"secmcpuse:{credential.id}:{ip}:{hour}", _KEY_USE_WINDOW * 2):
        return
    _check_new_address(
        request,
        SecurityAction.MCP_USED,
        credential,
        credential.user.pk,
        ip,
        f"oauth:{credential.id}",
    )
    record_security_event(
        SecurityAction.MCP_USED,
        request=request,
        actor=credential.user,
        api_key=credential,
        team_id=credential.default_team_id,
        target_type="mcp_connection",
        target_id=credential.id,
        target_label=credential.label,
        metadata={"path": request.path, "method": request.method},
    )


def note_mcp_rejected(request, reason: str, connection=None) -> None:
    """Record a refused access token, once per connection (or, for a token we do not know,
    per address), reason and hour. A revoked connection or a deactivated person still holding
    a token is the interesting case. Nothing of the presented value is stored."""
    ip = client_ip(request)
    hour = int(time.time() // _KEY_USE_WINDOW)
    who = f"conn:{connection.id}" if connection is not None else f"ip:{ip}"
    if not _first_in_window(f"secmcprej:{who}:{reason}:{hour}", _KEY_USE_WINDOW * 2):
        return
    app = connection.application if connection is not None else None
    record_security_event(
        SecurityAction.MCP_REJECTED,
        request=request,
        actor=connection.user if connection is not None else None,
        team_id=connection.default_team_id if connection is not None else None,
        target_type="mcp_connection" if connection is not None else "",
        target_id=connection.id if connection is not None else "",
        target_label=(app.name or app.client_id) if app is not None else "",
        metadata={"reason": reason, "path": request.path, "method": request.method},
    )


# ── Destructive MCP calls (MIP-1140) ────────────────────────────────────

# What an event may say about the arguments of a destructive call. Names and ids, never what
# a person wrote: the titles, comment texts, note bodies and addresses that a call can carry
# are the member's content, and a security log that held them would outlive the thing they
# were deleted from. A key is kept only when it names a thing (`*_id`, `*_ids`) or is one of
# the few small switches that say WHAT was done to it.
# `what` is `forget_my_memory`'s (MIP-1088): which of its four lists was deleted.
_DESTRUCTIVE_ARG_KEYS = frozenset({"action", "status", "note_type", "role", "what"})
_DESTRUCTIVE_ARG_STR_MAX = 80
_DESTRUCTIVE_ARG_LIST_MAX = 10
_DROP = object()

DESTRUCTIVE_DONE = "done"
DESTRUCTIVE_FAILED = "failed"
DESTRUCTIVE_REFUSED = "refused"


def _identifier_key(key) -> bool:
    return isinstance(key, str) and (
        key in _DESTRUCTIVE_ARG_KEYS or key.endswith("_id") or key.endswith("_ids")
    )


def _scalar(value):
    """`value` if it is an allowed scalar (str cut short, int, bool), else `_DROP`."""
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return value[:_DESTRUCTIVE_ARG_STR_MAX]
    return _DROP


def destructive_arguments(arguments, declared=None) -> dict:
    """The part of a destructive call's arguments an event may hold.

    `declared` maps each argument the tool's published schema defines to its `enum` (or None).
    Only an allowlisted key (see `_identifier_key`) the tool declares is kept, so an argument a
    caller invented is not, however it is named; and only a scalar, or a list of at most ten
    of them. The five switches (`action`, `status`, `note_type`, `role`, `what`) are kept only when
    the schema lists their values and the one sent is on that list: a free-text value in
    one of them is not a switch. Everything else is dropped: nested objects, longer lists,
    floats, nulls, and every key that is not an identifier.
    """
    kept: dict = {}
    if not isinstance(arguments, dict):
        return kept
    declared = declared or {}
    for key, value in arguments.items():
        if not _identifier_key(key) or key not in declared:
            continue
        if key in _DESTRUCTIVE_ARG_KEYS:
            if not isinstance(value, str) or value not in (declared[key] or ()):
                continue
        if isinstance(value, list):
            if len(value) > _DESTRUCTIVE_ARG_LIST_MAX:
                continue
            items = [_scalar(v) for v in value]
            if any(v is _DROP for v in items):
                continue
            kept[key] = items
            continue
        scalar = _scalar(value)
        if scalar is not _DROP:
            kept[key] = scalar
    return kept


def note_mcp_destructive(
    request,
    credential,
    *,
    team_id,
    tool: str,
    outcome: str,
    arguments=None,
    declared=None,
) -> None:
    """Record one destructive MCP call, so that after the delete has taken its target away
    there is still a trace of which connected app or API key did it.

    `outcome` is `done` (the tool ran and answered without an error), `failed` (it ran and
    answered with one) or `refused` (held back before it ran: no delete opt-in, or a read-only
    scope). Done and failed are never collapsed: each delete is its own act, and the count of
    them is the answer. A refusal is deduplicated per connection or key, tool, outcome and
    hour, as `mcp.rejected` is, so an instruction planted in a document that makes a model try
    the same delete over and over writes one row, not one per attempt.

    The metadata is the tool's name, the outcome, the kind of credential, and `arguments` as
    `destructive_arguments` allows. The call's result is never passed to this function.
    `record_security_event` swallows a failed insert; the caller guards the rest.
    """
    if outcome == DESTRUCTIVE_REFUSED:
        hour = int(time.time() // _KEY_USE_WINDOW)
        key = f"secmcpdestr:{credential.id}:{tool}:{outcome}:{hour}"
        if not _first_in_window(key, _KEY_USE_WINDOW * 2):
            return
    oauth = getattr(credential, "kind", "api_key") != "api_key"
    record_security_event(
        SecurityAction.MCP_DESTRUCTIVE,
        request=request,
        actor=credential.user,
        api_key=credential,
        team_id=team_id,
        target_type="mcp_connection" if oauth else "api_key",
        target_id=credential.id,
        target_label=credential.label,
        metadata={
            "tool": tool,
            "outcome": outcome,
            "credential": "oauth" if oauth else "api_key",
            "arguments": destructive_arguments(arguments, declared),
        },
    )


def _on_mcp(path: str) -> bool:
    """The full MCP endpoint and every surface under it (MIP-1594)."""
    return path == _MCP_PATH or path.startswith(_MCP_PATH + "/")
