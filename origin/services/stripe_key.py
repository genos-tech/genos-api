"""A rejected Stripe key reaches a person the day it happens (MIP-1062).

Stripe answers 401 to a key that is expired, revoked or wrong. Every billing call then fails, and
all that showed was a WARNING per request. Here: one ERROR line per process and an operator alert
(`ops_alerts`), resolved by the next call Stripe accepts.

Two ways in:

* every call the app makes, through the HTTP client `stripe_billing` gives the SDK
  (`watching_client`);
* `check()`, once a day, so that a dead key shows before a customer hits it. `AlertingHealthView`
  runs it when the outside probe calls (every 10 minutes): the web service holds the key, and a
  cron would need a copy of it.

Stripe's message can quote the key (masked, with its last characters). The body of a 401 is
replaced before the SDK reads it, and a key quoted in any other error is masked, so no log line,
alert or traceback carries one. A network error or a Stripe outage is not a rejected key and raises
nothing.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from datetime import timedelta

from django.db import connection
from django.utils import timezone

from apis.request_id import describe_exception
from origin.models.common.ops_models import CronHeartbeat, OpsAlert, OpsAlertKind
from origin.services import ops_alerts

log = logging.getLogger(__name__)

ALERT_KEY = "stripe:secret_key"
# A `CronHeartbeat` row that only remembers when `check()` last asked. Not in `CRON_SCHEDULES`,
# so nothing reads it as a cron.
CHECK_ROW = "stripe-key-check"
CHECK_EVERY = timedelta(days=1)
# While the alert is open, or Stripe couldn't be asked.
RETRY_AFTER = timedelta(hours=1)
# The longest a billing request waits for the alert to be written beside its transaction.
_WRITE_WAIT_SECONDS = 5

# Stripe's error codes are lower-case words. Anything else is not passed on.
_CODE = re.compile(r"[a-z_]{1,64}")
# A secret or restricted key, whole or as Stripe masks it.
_KEY = re.compile(rb"\b(?:sk|rk)_[A-Za-z0-9_*]{4,}")

_logged = False


def watching_client(stripe, **options):
    """`stripe.RequestsClient` that reports whether Stripe accepted the key."""

    class _Client(stripe.RequestsClient):
        def request_with_retries(self, *args, **kwargs):
            body, status, headers = super().request_with_retries(*args, **kwargs)
            return note_response(body, status), status, headers

    return _Client(**options)


def _error_code(body) -> str | None:
    """The code word of Stripe's error body, "" if it has none worth passing on, None if this is
    not Stripe's error body."""
    try:
        code = json.loads(body)["error"].get("code")
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    return code if isinstance(code, str) and _CODE.fullmatch(code) else ""


def note_response(body, status: int):
    """Take one answer from Stripe and return the body the SDK should read."""
    if status == 401:
        code = _error_code(body)
        if code is None:
            return body
        sentence = f"Stripe rejected STRIPE_SECRET_KEY: {code or 'authentication_error'}"
        _rejected(code, sentence)
        return json.dumps({"error": {"code": code or None, "message": sentence}}).encode()
    # 403: the key is good and lacks a permission (a restricted key).
    if 200 <= status < 300 or status == 403:
        _accepted()
    if status >= 400:
        raw = body.encode() if isinstance(body, str) else body
        return _KEY.sub(b"[key]", raw)
    return body


def _rejected(code: str, sentence: str) -> None:
    global _logged
    if not _logged:
        _logged = True
        log.error(sentence)
    detail = {"error": code or "authentication_error"}
    _beside_the_transaction(
        lambda: ops_alerts.raise_alert(OpsAlertKind.STRIPE_KEY, ALERT_KEY, sentence, detail)
    )


def _beside_the_transaction(write) -> None:
    """Run `write` so that the caller's rollback can't take it back. A team's seat sync and the
    last member leaving call Stripe inside a transaction that rolls back when Stripe refuses, so
    there the write goes on a thread, which has its own database connection."""
    if not connection.in_atomic_block:
        write()
        return

    def run():
        try:
            write()
        finally:
            connection.close()

    thread = threading.Thread(target=run, name="stripe-key-alert", daemon=True)
    thread.start()
    # Bounded: the write could wait on a row this very transaction holds.
    thread.join(_WRITE_WAIT_SECONDS)


def _accepted() -> None:
    global _logged
    _logged = False
    ops_alerts.resolve_alert(ALERT_KEY)


def check(*, now=None) -> None:
    """One cheap read call, once a day (once an hour while the alert is open or Stripe can't be
    asked). With no usable key set it calls nothing. Never raises."""
    from origin.services import stripe_billing  # noqa: PLC0415 - it imports this module

    try:
        try:
            stripe = stripe_billing._stripe()
        except stripe_billing.BillingError:
            return
        now = now or timezone.now()
        if not _claim(now):
            return
        try:
            stripe.Balance.retrieve()
        except stripe.PermissionError:
            pass
        except Exception as exc:  # noqa: BLE001 - a rejection is already reported by the client
            log.warning("stripe key check failed: %s", describe_exception(exc))
            CronHeartbeat.objects.filter(name=CHECK_ROW).update(last_failed_at=now)
    except Exception as exc:  # noqa: BLE001 - the caller's request goes on
        log.warning("stripe key check could not run: %s", describe_exception(exc))


def _claim(now) -> bool:
    """True if the check is due, and marks it taken, so two requests don't both ask."""
    row, created = CronHeartbeat.objects.get_or_create(
        name=CHECK_ROW, defaults={"first_seen_at": now, "last_started_at": now}
    )
    if created:
        return True
    unanswered = row.last_failed_at is not None and row.last_failed_at >= row.last_started_at
    broken = unanswered or OpsAlert.objects.filter(key=ALERT_KEY, resolved_at__isnull=True).exists()
    every = RETRY_AFTER if broken else CHECK_EVERY
    due = CronHeartbeat.objects.filter(name=CHECK_ROW, last_started_at__lte=now - every)
    return bool(due.update(last_started_at=now))
