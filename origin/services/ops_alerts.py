"""Alerts that reach a person (MIP-772).

Everything that should page Ken becomes an `OpsAlert` row. The
`ops_alert_tick` cron mails the unsent ones through Resend, all of them in
one message, at most once every five minutes. The sources:

- `alert.*` security events (`security_events` calls `raise_security_alert`);
- a Genos Skill held, reported or hidden (`skills/operator_alerts.py`, kind `security`);
- a cron that failed or stopped succeeding (`CronHeartbeat`, written by
  `HeartbeatCommand`; `check_crons` finds the silent ones);
- a burst of server errors (`ServerErrorBurstMiddleware`);
- the OpenSearch certificates nearing expiry (`check_opensearch_certs`);
- OpenSearch running short of disk, heap or room in the index (`check_opensearch_capacity`);
- huddles having used most of the month's minutes of all teams (`huddle_repair`);
- the disk that holds the uploads filling up (`media_disk`, measured by backend-django);
- Stripe rejecting `STRIPE_SECRET_KEY` (`stripe_key`, seen by backend-django).

Uptime, the public certificates and the domain are checked from outside
Railway by genos-frontend's `uptime.yml`, which also watches this pipeline
through `AlertingHealthView`: a stack that is down can't report itself.

**One incident, one message.** A row is keyed by what makes two alerts the
same incident. While it is open, a recurrence updates it instead of adding
one. A cron or certificate that fires again within `REOPEN_WINDOW` of
resolving reopens the same row, already sent, so a flapping cron doesn't
mail on every flap. Nothing mails a resolution, so the last word was
"failing" and stays true. A security alert or error burst after the last
one went quiet, or a Stripe key rejected again, is a new incident, and mails.

**Nothing here raises into its caller.** A request or a cron must not fail
because an alert couldn't be written; a failed write logs a WARNING (not
ERROR, which the cron tripwire treats as a failed run).
"""

from __future__ import annotations

import base64
import binascii
import logging
import socket
import ssl
import time
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import F
from django.utils import timezone

from apis.request_id import describe_exception
from origin.models.common.ops_models import CronHeartbeat, OpsAlert, OpsAlertKind
from origin.services import throttles

logger = logging.getLogger(__name__)

# The service that sends the alerts. It can't alert about itself, so
# `AlertingHealthView` reports its heartbeat to the outside probe instead.
TICK_NAME = "ops-alert-tick"

# The outside probe that watches the tick, watched back by it.
PROBE_NAME = "uptime-probe"

# Crons that run outside Django and report each run to `api/v2/health/cron/<name>/`
# (`ExternalCronHeartbeatView`) with the shared `EXTERNAL_CRON_HEARTBEAT_TOKEN`. Their
# start command passes no `--heartbeat`. Only these names are accepted there.
EXTERNAL_CRONS = frozenset({"collab-orphan-sweep"})

# Crons whose heartbeat backend-django writes itself, so their start command passes no
# `--heartbeat`. `file-purge` (MIP-2281) only asks backend-django, which records the run it does.
# Its Railway service is created by hand at switch-on, so it is watched from its first report and
# is not paged for as "never reported".
SERVER_BEAT_CRONS = frozenset({"file-purge"})

# How long each cron may go without a successful run before it counts as
# missed: its interval, plus enough slack that one skipped or slow run
# doesn't page. Keyed by the Railway service name its start command passes
# as `--heartbeat`; `test_ops_alerts` holds every cron to it (the services in
# `.railway/railway.ts`).
CRON_SCHEDULES: dict[str, timedelta] = {
    # */5
    "email-notify": timedelta(minutes=20),
    "reminder-tick": timedelta(minutes=20),
    "schedule-tick": timedelta(minutes=20),
    "webhook-deliver": timedelta(minutes=20),
    # */10
    "opensearch-reindexer": timedelta(minutes=35),
    # */15
    "reconcile-pr-deliveries": timedelta(minutes=50),
    # hourly
    "agent-judge-sampler": timedelta(hours=3),
    "reap-stale-agent-runs": timedelta(hours=3),
    # daily
    "ai-cost-dashboard-daily": timedelta(hours=26),
    "demo-user-cleanup": timedelta(hours=26),
    "opensearch-maintenance": timedelta(hours=26),
    "security-event-prune": timedelta(hours=26),
    "oauth-client-prune": timedelta(hours=26),
    "schedule-report-prune": timedelta(hours=26),
    "ai-app-notice-prune": timedelta(hours=26),
    "agent-call-prune": timedelta(hours=26),
    "retention-purge": timedelta(hours=26),
    "closed-team-purge": timedelta(hours=26),
    "housekeeping-prune": timedelta(hours=26),
    "api-key-expiry-notice": timedelta(hours=26),
    "tombstone-prune": timedelta(hours=26),
    "member-memory-sweep": timedelta(hours=26),
    # Written by backend-django (SERVER_BEAT_CRONS), MIP-2281.
    "file-purge": timedelta(hours=26),
    # genos-collab's orphan sweep, reporting through ExternalCronHeartbeatView (MIP-1858).
    "collab-orphan-sweep": timedelta(hours=26),
    # weekly, monthly
    "ai-cost-dashboard-weekly": timedelta(days=7, hours=3),
    "ai-cost-dashboard-monthly": timedelta(days=32),
    # Not a Railway cron: genos-frontend's `uptime.yml`, every 10 minutes,
    # beating through `AlertingHealthView`. GitHub runs schedules late under
    # load and disables them after 60 days without a commit.
    PROBE_NAME: timedelta(hours=2),
}

# A cron with no `CronHeartbeat` row at all has never started. It is measured from when the
# alert tick first ran (nothing earlier can be missed), or from the date here when a cron was
# added to the code before its Railway service could be created (MIP-2251: the services are
# applied by hand, so the first page waits until then).
CRON_FIRST_EXPECTED: dict[str, datetime] = {
    "retention-purge": datetime(2026, 12, 1, tzinfo=UTC),
    "housekeeping-prune": datetime(2026, 12, 1, tzinfo=UTC),
    "api-key-expiry-notice": datetime(2026, 12, 15, tzinfo=UTC),
    "tombstone-prune": datetime(2026, 12, 1, tzinfo=UTC),
    "member-memory-sweep": datetime(2026, 12, 1, tzinfo=UTC),
}

# A resolved incident that fires again this soon is the same incident.
REOPEN_WINDOW = timedelta(hours=6)

# Security alerts and error bursts are events, not states: nothing reports
# them over. They resolve after this long without a recurrence.
QUIET_PERIOD = timedelta(hours=1)
_POINT_KINDS = (OpsAlertKind.SECURITY, OpsAlertKind.SERVER_ERRORS, OpsAlertKind.HUDDLE_MINUTES)
# Once resolved these never reopen the same row, so the next one is mailed. A Stripe key doesn't
# flap: rejected again after it worked is a second fault.
_NO_REOPEN_KINDS = (*_POINT_KINDS, OpsAlertKind.STRIPE_KEY)

# Runbook section for each kind, under OPS_RUNBOOK_URL.
RUNBOOK_ANCHORS = {
    OpsAlertKind.SECURITY: "security-alerts",
    OpsAlertKind.CRON_FAILED: "cron-failed-or-missed",
    OpsAlertKind.CRON_MISSED: "cron-failed-or-missed",
    OpsAlertKind.SERVER_ERRORS: "server-errors",
    OpsAlertKind.CERT_EXPIRY: "certificate-expiring",
    OpsAlertKind.OPENSEARCH_CAPACITY: "opensearch-capacity",
    OpsAlertKind.HUDDLE_MINUTES: "huddle-minutes",
    OpsAlertKind.MEDIA_DISK: "uploads-disk",
    OpsAlertKind.STRIPE_KEY: "stripe-key-rejected",
}

_SUMMARY_MAX = 255
_ERROR_MAX = 255


_ACTION_ANCHORS = {
    "alert.read_volume": "unusual-read-volume",
    "alert.ops_command_unlisted": "operator-ran-a-command-outside-the-allowlist",
    "alert.unauthenticated_burst": "burst-of-unauthenticated-requests",
    "alert.new_address": "use-from-a-new-address",
}
# Incidents raised with no `alert.*` action: `daily_totals.spend` and `note_check_skipped`.
_KEY_ANCHORS = (
    ("daily_total:", "a-daily-total-is-used-up"),
    ("turnstile.", "a-check-was-skipped"),
    ("password_breach.", "a-check-was-skipped"),
)


def _security_anchor(key: str, detail: dict) -> str | None:
    """The section for a security incident that has its own; None for the general one."""
    if "skill_id" in detail:
        return "skill-moderation"
    # `raise_security_alert` marks a signed-in session's read incident in its key.
    if key.startswith("security:alert.read_volume.session:"):
        return "a-signed-in-session-reads-very-much"
    for prefix, anchor in _KEY_ANCHORS:
        if key.startswith(prefix):
            return anchor
    return _ACTION_ANCHORS.get(detail.get("action"))


def runbook_url(kind: str, *, key: str = "", detail: dict | None = None) -> str:
    base = getattr(settings, "OPS_RUNBOOK_URL", "")
    anchor = RUNBOOK_ANCHORS.get(kind, "")
    if kind == OpsAlertKind.SECURITY:
        anchor = _security_anchor(key, detail or {}) or anchor
    return f"{base}#{anchor}" if base and anchor else base


# ── Incidents ───────────────────────────────────────────────────────────


def _upsert(kind, key, summary, detail, now, merge=None) -> OpsAlert:
    alert = OpsAlert.objects.select_for_update().filter(key=key, resolved_at__isnull=True).first()
    if merge is not None:
        # Under the row lock above, so a recurrence adds to what the row holds.
        detail = merge((alert.detail if alert else None) or {}, detail)
    if alert is None and kind in _NO_REOPEN_KINDS:
        # A new export or burst after the last one went quiet is news.
        return OpsAlert.objects.create(
            key=key,
            kind=kind,
            summary=summary[:_SUMMARY_MAX],
            detail=detail,
            opened_at=now,
            last_seen_at=now,
        )
    if alert is None:
        alert = (
            OpsAlert.objects.select_for_update()
            .filter(key=key, resolved_at__gte=now - REOPEN_WINDOW)
            .order_by("-resolved_at")
            .first()
        )
        if alert is None:
            return OpsAlert.objects.create(
                key=key,
                kind=kind,
                summary=summary[:_SUMMARY_MAX],
                detail=detail,
                opened_at=now,
                last_seen_at=now,
            )
    # `kind` too: a missed cron that then fails is one incident, now a failure.
    OpsAlert.objects.filter(pk=alert.pk).update(
        resolved_at=None,
        kind=kind,
        summary=summary[:_SUMMARY_MAX],
        detail=detail,
        last_seen_at=now,
        occurrences=F("occurrences") + 1,
    )
    alert.refresh_from_db()
    return alert


def raise_alert(
    kind: str, key: str, summary: str, detail: dict | None = None, *, now=None, merge=None
):
    """Open the incident `key`, or record a recurrence of the open one.
    Returns the row, or None if it couldn't be written. `merge(old_detail, detail)`, if given,
    makes the detail to store from the open incident's and this one's (point kinds only)."""
    now = now or timezone.now()
    for attempt in (1, 2):
        try:
            # A savepoint, so a failed write can't poison the caller's
            # transaction.
            with transaction.atomic():
                return _upsert(kind, key, summary, detail or {}, now, merge)
        except IntegrityError:
            # Two processes opened the same key at once; the second
            # attempt finds the other's row and updates it.
            if attempt == 2:
                logger.warning("ops.alert write lost a race twice key=%s", key)
        except Exception as exc:
            logger.warning("ops.alert write failed key=%s: %s", key, describe_exception(exc))
            return None
    return None


def resolve_alert(key: str, *, now=None) -> int:
    """Close the open incident `key`, if there is one."""
    try:
        return OpsAlert.objects.filter(key=key, resolved_at__isnull=True).update(
            resolved_at=now or timezone.now()
        )
    except Exception as exc:
        logger.warning("ops.alert resolve failed key=%s: %s", key, describe_exception(exc))
        return 0


def resolve_quiet(*, now=None) -> int:
    """Close the event-like incidents that have gone quiet. Only once
    they've been sent: an alert must not resolve before anyone heard of it."""
    now = now or timezone.now()
    return OpsAlert.objects.filter(
        kind__in=_POINT_KINDS,
        resolved_at__isnull=True,
        notified_at__isnull=False,
        last_seen_at__lt=now - QUIET_PERIOD,
    ).update(resolved_at=now)


# ── Security alerts ─────────────────────────────────────────────────────

# The read alerts under the plan limits (MIP-2636) are incidents of their own: sharing the older
# per-minute alert's key would make that one a recurrence, and it would not be mailed.
PLAN_READ_KEY_PREFIX = "security:alert.read_volume.plan:"
PLAN_READ_COUNTS = "counts"
_PLAN_READ_REASONS = ("daily_limit", "minute_limit")


def _plan_read_check(meta: dict) -> str:
    """Which under-the-limit check wrote this, as `check` or `check:tier`; "" for any other."""
    check = meta.get("window") or meta.get("reason")
    if not (meta.get("window") or check in _PLAN_READ_REASONS):
        return ""
    return f"{check}:{meta['tier']}" if meta.get("tier") else str(check)


def _add_count(check: str, now):
    """A `merge` for `raise_alert`: counts per UTC day and check, which `read_alert_counts`
    reads. Counts only."""

    def merge(old: dict, new: dict) -> dict:
        counts = {day: dict(row) for day, row in (old.get(PLAN_READ_COUNTS) or {}).items()}
        row = counts.setdefault(f"{now.astimezone(UTC):%Y-%m-%d}", {})
        row[check] = row.get(check, 0) + 1
        return {**new, PLAN_READ_COUNTS: counts}

    return merge


_SECURITY_SUMMARIES = {
    "alert.export": "Account data exported",
    "alert.forbidden_burst": "Burst of refused requests",
    "alert.signin_spray": "Password spray: failed sign-ins across many accounts",
    "alert.write_volume": "One key or connected app rewrote many items",
    "alert.ops_command_unlisted": "Operator ran a command outside the allowlist",
    "alert.read_volume": "Unusual read volume",
    "alert.unauthenticated_burst": "Burst of unauthenticated requests",
    "alert.new_address": "A key or connected app was used from a new address",
}


def note_check_skipped(key: str, summary: str) -> None:
    """Open or add to the incident `key` when an outside check could not be made and the request
    was let through. Repeats merge into one open incident with a count per UTC day. Never
    raises: the caller's request goes on either way."""
    try:
        now = timezone.now()
        raise_alert(OpsAlertKind.SECURITY, key, summary, now=now, merge=_add_count("skipped", now))
    except Exception as exc:
        logger.warning("ops.alert write failed key=%s: %s", key, describe_exception(exc))


def raise_security_alert(event) -> None:
    """Page on an `alert.*` SecurityEvent. One incident per alert type
    and caller, so a scan that trips the burst alert every minute for an
    hour is one message."""
    who = (
        f"key:{event.api_key_id}"
        if event.api_key_id
        else f"user:{event.actor_id}"
        if event.actor_id
        else f"ip:{event.ip or '-'}"
    )
    if event.action == "alert.signin_spray":
        who = "signin"  # one incident per hour for the whole service, not one per address
    meta = event.metadata or {}
    summary = _SECURITY_SUMMARIES.get(event.action, event.action)
    if "refused" in meta:
        summary = f"{summary}: {meta['refused']} in {meta.get('window_seconds', '?')} s"
    if "accounts" in meta:
        summary = f"{summary}: {meta['accounts']} accounts in {meta.get('window_seconds', '?')} s"
    if meta.get("reason") == "daily_limit":
        summary = f"{summary}: hit the daily plan limit"
    if "limit_refusals" in meta and meta.get("reason") == "minute_limit":
        summary = f"{summary}: refused {meta['limit_refusals']} times at the plan limit in an hour"
    if "window" in meta:
        summary = f"{summary}: {meta.get('calls', '?')} calls in the last {meta['window']}"
    if "rows" in meta:
        summary = f"{summary}: {meta['rows']} items in {meta.get('window_seconds', '?')} s"
    if meta.get("command"):
        summary = f"{summary}: {meta['command']}"
    session = event.action == "alert.read_volume" and meta.get("session")
    if session:
        summary = f"{summary}, {meta.get('mb', '?')} MB, by a signed-in session"
    check = _plan_read_check(meta) if event.action == "alert.read_volume" and not session else ""
    now = timezone.now()
    key = (
        f"security:{event.action}:{who}:{meta['command']}"
        if meta.get("command")
        else f"security:{event.action}{'.session' if session else ''}:{who}"
    )
    raise_alert(
        OpsAlertKind.SECURITY,
        (f"{PLAN_READ_KEY_PREFIX}{who}" if check else key)[:128],
        f"{summary} ({who})",
        {
            "action": event.action,
            # None when no security event was written (`page_operator_only`).
            "security_event_id": event.event_id,
            "caller": who,
            "source": event.source,
            "ip": event.ip or "",
            **{k: meta[k] for k in ("path", "method", "command") if k in meta},
        },
        now=now,
        merge=_add_count(check, now) if check else None,
    )


# ── Cron heartbeats ─────────────────────────────────────────────────────


def _beat(name: str, now, **fields) -> None:
    # The run may have just held its connection idle for minutes.
    close_old_connections()
    try:
        if not CronHeartbeat.objects.filter(name=name).update(**fields):
            CronHeartbeat.objects.create(name=name, first_seen_at=now, **fields)
    except Exception as exc:
        # Most likely the cron deployed before backend-django migrated.
        logger.warning("cron.heartbeat write failed name=%s: %s", name, describe_exception(exc))


def cron_started(name: str):
    """Record the start and return it, so a run can later mark its success at its start."""
    now = timezone.now()
    _beat(name, now, last_started_at=now)
    return now


def cron_succeeded(name: str, *, mark_at=None) -> None:
    """Record a success. `last_succeeded_at` is when the run finished unless `mark_at` is given
    (a run's start, MIP-1913): a catch-up window must start from when the run READ its source,
    not from when it finished."""
    now = timezone.now()
    _beat(name, now, last_succeeded_at=mark_at or now)
    resolve_alert(f"cron:{name}", now=now)


def cron_failed(name: str, error: str) -> None:
    now = timezone.now()
    error = (error or "")[:_ERROR_MAX]
    _beat(name, now, last_failed_at=now, last_error=error)
    raise_alert(
        OpsAlertKind.CRON_FAILED,
        f"cron:{name}",
        f"Cron {name} failed",
        {"service": name, "error": error},
        now=now,
    )


def probe_seen(*, now=None) -> None:
    """The outside probe asked: its heartbeat, start and success at once."""
    now = now or timezone.now()
    try:
        if not CronHeartbeat.objects.filter(name=PROBE_NAME).update(
            last_started_at=now, last_succeeded_at=now
        ):
            CronHeartbeat.objects.create(
                name=PROBE_NAME, first_seen_at=now, last_started_at=now, last_succeeded_at=now
            )
    except Exception as exc:
        logger.warning("ops.probe heartbeat write failed: %s", describe_exception(exc))
        return
    resolve_alert(f"cron:{PROBE_NAME}", now=now)


def check_crons(*, now=None) -> list[str]:
    """Open a `cron:<name>` incident for each cron that has gone longer
    than its schedule allows without succeeding. Returns their names.

    A cron that has never succeeded is measured from its first start. One
    that has never started has no row: `_never_started` reports it.
    """
    now = now or timezone.now()
    overdue = []
    for beat in CronHeartbeat.objects.filter(name__in=CRON_SCHEDULES):
        since = beat.last_succeeded_at or beat.first_seen_at
        if now - since <= CRON_SCHEDULES[beat.name]:
            continue
        overdue.append(beat.name)
        never = beat.last_succeeded_at is None
        if beat.name == PROBE_NAME:
            summary = f"The outside uptime probe hasn't checked in for {_age(now - since)}"
        elif never:
            summary = f"Cron {beat.name} has never succeeded"
        else:
            summary = f"Cron {beat.name} hasn't succeeded for {_age(now - since)}"
        raise_alert(
            OpsAlertKind.CRON_MISSED,
            f"cron:{beat.name}",
            summary,
            {
                "service": beat.name,
                "last_succeeded_at": since.isoformat() if not never else "",
                "last_started_at": beat.last_started_at.isoformat() if beat.last_started_at else "",
                "last_error": beat.last_error,
            },
            now=now,
        )
    overdue += _never_started(now)
    return overdue


def _never_started(now) -> list[str]:
    """Open `cron:<name>` for a watched cron that has no heartbeat row at all (MIP-2251): a
    service that was never created, or never got `--heartbeat`, used to page nobody. Needs the
    tick's own row for its anchor, so a database where the tick never ran stays quiet."""
    tick = CronHeartbeat.objects.filter(name=TICK_NAME).values_list("first_seen_at", flat=True)
    tick_since = next(iter(tick), None)
    if tick_since is None:
        return []
    seen = set(CronHeartbeat.objects.filter(name__in=CRON_SCHEDULES).values_list("name", flat=True))
    out = []
    for name, allowed in CRON_SCHEDULES.items():
        if name in seen or name in SERVER_BEAT_CRONS:
            continue
        since = max(tick_since, CRON_FIRST_EXPECTED.get(name, tick_since))
        if now - since <= allowed:
            continue
        out.append(name)
        raise_alert(
            OpsAlertKind.CRON_MISSED,
            f"cron:{name}",
            f"Cron {name} has never reported ({_age(now - since)} since it was expected)",
            {"service": name, "last_succeeded_at": "", "last_started_at": "", "last_error": ""},
            now=now,
        )
    return out


def _age(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 120:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 48 else f"{hours // 24} days"


# ── 5xx bursts ──────────────────────────────────────────────────────────

_5XX_WINDOW = 60

# Answered on purpose and already logged: 501, and 503, which this app
# sends when a dependency is missing or down (no GIF key, the AI
# provider, the health check's database). A dead database is the uptime
# probe's to report.
_DELIBERATE_5XX = {501, 503}


def server_error_burst_threshold() -> int:
    return int(getattr(settings, "OPS_5XX_BURST", 10))


def note_server_error(request, status: int) -> None:
    """Count one 5xx answer; open the `server_errors` incident when a
    minute's count reaches the threshold. Counted in the shared throttle
    cache, so it adds up across workers; with the cache down it counts
    nothing and the request is unaffected."""
    key = f"ops5xx:{int(time.time() // _5XX_WINDOW)}"
    try:
        cache = throttles.throttle_cache()
        count = 1 if cache.add(key, 1, _5XX_WINDOW * 2) else cache.incr(key)
    except throttles.CACHE_ERRORS as exc:
        if not isinstance(exc, throttles.CacheDown):
            throttles._trip_breaker()
        return
    except Exception:
        return
    if count != server_error_burst_threshold():
        return
    logger.warning(
        "ops.alert server_errors count=%s window_seconds=%s status=%s path=%s",
        count,
        _5XX_WINDOW,
        status,
        request.path,
    )
    raise_alert(
        OpsAlertKind.SERVER_ERRORS,
        "server_errors",
        f"{count}+ server errors in {_5XX_WINDOW} s",
        {
            "threshold": count,
            "window_seconds": _5XX_WINDOW,
            "status": status,
            "path": request.path,
            "method": request.method,
        },
    )


class ServerErrorBurstMiddleware:
    """Counts every 5xx the app answers. Near the top of MIDDLEWARE so it
    sees an unhandled exception after Django has turned it into a 500."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        status = response.status_code
        if status >= 500 and status not in _DELIBERATE_5XX:
            note_server_error(request, status)
        return response


# ── OpenSearch certificates ─────────────────────────────────────────────


def cert_warn_days() -> int:
    return int(getattr(settings, "OPS_CERT_WARN_DAYS", 30))


def _ca_not_after(ca_b64: str) -> datetime | None:
    from cryptography import x509  # noqa: PLC0415

    try:
        pem = base64.b64decode(ca_b64, validate=True)
        return x509.load_pem_x509_certificate(pem).not_valid_after_utc
    except (binascii.Error, ValueError):
        return None


def _node_not_after(cfg) -> datetime:
    """The node certificate's expiry, read off a verified handshake.
    Raises `ssl.SSLCertVerificationError` when it no longer verifies."""
    from origin.search_engine.opensearch_client import _ssl_context  # noqa: PLC0415

    host, port = cfg["OPENSEARCH_HOST"], int(cfg["OPENSEARCH_PORT"])
    context = _ssl_context(cfg.get("OPENSEARCH_CA_CERT", ""))
    with socket.create_connection((host, port), timeout=5) as sock:
        with context.wrap_socket(sock, server_hostname=host) as tls:
            cert = tls.getpeercert()
    return datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), tz=UTC)


def _check_expiry(key: str, label: str, not_after: datetime, now) -> None:
    days = (not_after - now).days
    if days > cert_warn_days():
        resolve_alert(key, now=now)
        return
    raise_alert(
        OpsAlertKind.CERT_EXPIRY,
        key,
        (
            f"{label} expired on {not_after:%Y-%m-%d}"
            if days < 0
            else f"{label} expires in {days} days ({not_after:%Y-%m-%d})"
        ),
        {"certificate": label, "not_after": not_after.isoformat(), "days_left": days},
        now=now,
    )


def check_opensearch_certs(*, now=None) -> list[str]:
    """Alert `OPS_CERT_WARN_DAYS` before the OpenSearch CA or node
    certificate expires (`make-certs.sh` makes both, for five years).

    Returns what it couldn't check, for the run's output. An unreachable
    node isn't an alert here: the reindexer's failures already say so.
    """
    now = now or timezone.now()
    cfg = settings.SEARCH_ENGINE
    if not cfg.get("OPENSEARCH_USE_SSL"):
        return ["OpenSearch certificates: OPENSEARCH_USE_SSL is off on this service"]
    skipped = []
    ca_b64 = cfg.get("OPENSEARCH_CA_CERT", "")
    if ca_b64:
        ca_expiry = _ca_not_after(ca_b64)
        if ca_expiry is None:
            skipped.append("OpenSearch CA: OPENSEARCH_CA_CERT is not a base64 PEM certificate")
        else:
            _check_expiry("cert:opensearch-ca", "OpenSearch CA certificate", ca_expiry, now)
    try:
        node_expiry = _node_not_after(cfg)
    except ssl.SSLCertVerificationError as exc:
        raise_alert(
            OpsAlertKind.CERT_EXPIRY,
            "cert:opensearch-node",
            "OpenSearch node certificate no longer verifies",
            {
                "certificate": "OpenSearch node certificate",
                "error": getattr(exc, "verify_message", "") or "",
            },
            now=now,
        )
    except Exception as exc:
        skipped.append(f"OpenSearch node certificate: {describe_exception(exc)}")
    else:
        _check_expiry("cert:opensearch-node", "OpenSearch node certificate", node_expiry, now)
    return skipped


# ── OpenSearch capacity (MIP-2385) ──────────────────────────────────────
#
# 1536-dimension float vectors take about 6 KB each, so the index grows with the
# corpus. The fix when this fires (fp16 quantization, or a bigger node) needs a
# reindex and an eval, so it wants lead time: the alert is the lead time.


def _setting(name: str, default: int) -> int:
    return int(getattr(settings, name, default))


HEAP_STREAK_ROW = "opensearch-heap-streak"


def _heap_streak(over: bool) -> int:
    """Consecutive ticks the heap has been over its limit (0 when it isn't).

    Kept in the database, not a cache: every tick is a fresh process, and `ops-alert-tick`
    has no `REDIS_URL`. The count lives in `last_error` of a `CronHeartbeat` row of its own
    (not in `CRON_SCHEDULES`, so nothing reads it as a cron). Raises when it can't be counted;
    the caller reports that as "Not checked".
    """
    with transaction.atomic():
        row, _ = CronHeartbeat.objects.select_for_update().get_or_create(name=HEAP_STREAK_ROW)
        try:
            before = int(row.last_error or 0)
        except ValueError:
            before = 0
        streak = before + 1 if over else 0
        if streak != before:
            row.last_error = str(streak) if streak else ""
            row.save(update_fields=["last_error"])
    return streak


def _capacity_alert(key: str, summary: str, detail: dict, now) -> None:
    raise_alert(
        OpsAlertKind.OPENSEARCH_CAPACITY,
        key,
        summary,
        {"resource": key.split(":", 1)[1], **detail},
        now=now,
    )


def check_opensearch_capacity(*, now=None) -> list[str]:
    """Alert when OpenSearch's disk is over `OPS_OPENSEARCH_DISK_PERCENT`, its JVM heap has
    stayed over `OPS_OPENSEARCH_HEAP_PERCENT` for `OPS_OPENSEARCH_HEAP_TICKS` ticks in a row,
    or the index holds more than `OPS_OPENSEARCH_DOC_LIMIT` documents. Quiet when healthy; a
    reading back under its limit resolves the alert.

    Returns what it couldn't check, for the run's output. An unreachable node isn't an
    alert here: the reindexer's failures already say so.
    """
    from origin.search_engine.opensearch_client import (  # noqa: PLC0415
        get_client,
        get_index_alias,
    )

    now = now or timezone.now()
    disk_limit = _setting("OPS_OPENSEARCH_DISK_PERCENT", 70)
    heap_limit = _setting("OPS_OPENSEARCH_HEAP_PERCENT", 80)
    heap_ticks = max(1, _setting("OPS_OPENSEARCH_HEAP_TICKS", 3))
    doc_limit = _setting("OPS_OPENSEARCH_DOC_LIMIT", 150_000)
    skipped = []
    try:
        client = get_client()
        node = next(iter(client.nodes.stats(metric="jvm,fs")["nodes"].values()))
    except Exception as exc:
        return [f"OpenSearch capacity: {describe_exception(exc)}"]

    total = (node.get("fs") or {}).get("total") or {}
    size, free = total.get("total_in_bytes") or 0, total.get("available_in_bytes")
    if size and free is not None:
        used = round(100 * (size - free) / size)
        if used > disk_limit:
            _capacity_alert(
                "capacity:disk",
                f"OpenSearch disk is {used}% full (limit {disk_limit}%)",
                {"percent": used, "threshold": disk_limit, "free_mb": free // 2**20},
                now,
            )
        else:
            resolve_alert("capacity:disk", now=now)
    else:
        skipped.append("OpenSearch disk: the node reported no filesystem size")

    heap = ((node.get("jvm") or {}).get("mem") or {}).get("heap_used_percent")
    if heap is not None:
        try:
            streak = _heap_streak(heap > heap_limit)
        except Exception as exc:
            streak = None
            skipped.append(
                f"OpenSearch heap: the streak could not be counted ({describe_exception(exc)})"
            )
        if streak is None:
            pass
        elif streak >= heap_ticks:
            _capacity_alert(
                "capacity:heap",
                f"OpenSearch heap has been over {heap_limit}% for {streak} checks (now {heap}%)",
                {"percent": heap, "threshold": heap_limit, "checks": streak},
                now,
            )
        elif heap <= heap_limit:
            resolve_alert("capacity:heap", now=now)
    else:
        skipped.append("OpenSearch heap: the node reported no JVM memory")

    try:
        docs = int(client.count(index=get_index_alias())["count"])
    except Exception as exc:
        skipped.append(f"OpenSearch documents: {describe_exception(exc)}")
    else:
        if docs > doc_limit:
            _capacity_alert(
                "capacity:docs",
                f"OpenSearch index holds {docs:,} documents (limit {doc_limit:,})",
                {"documents": docs, "threshold": doc_limit},
                now,
            )
        else:
            resolve_alert("capacity:docs", now=now)
    return skipped
