"""A rejected Stripe key raises an operator alert, and one the next call accepts resolves it
(MIP-1062). The SDK is real; only the socket (`RequestsClient.request`) is a stub."""

import json
from datetime import timedelta
from unittest import mock

import stripe
from django.conf import settings
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from origin.models.common.ops_models import CronHeartbeat, OpsAlert, OpsAlertKind
from origin.services import stripe_billing, stripe_key
from origin.tests.transaction_support import CheapFlushTransactionTestCase

# Not a real key. Its last characters stand for the ones Stripe's message quotes back.
KEY = "sk_" + "test_stubkey0000WXYZ"
MASKED = "sk_" + "test_************WXYZ"


def _answer(status, body):
    return (json.dumps(body).encode(), status, {})


def _rejected(code="api_key_expired"):
    error = {"type": "invalid_request_error", "message": f"Expired API Key provided: {MASKED}"}
    if code:
        error["code"] = code
    return _answer(401, {"error": error})


OK = _answer(200, {"object": "balance", "available": []})


@override_settings(STRIPE={**settings.STRIPE, "SECRET_KEY": KEY})
class StripeKeyCase(CheapFlushTransactionTestCase):
    # Not TestCase: the alert written beside a transaction is on another connection.

    def setUp(self):
        stripe_key._logged = False
        # A client built by an earlier test is rebuilt, and dropped again afterwards.
        patch = mock.patch.object(stripe_billing, "_http_client", None)
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("api_key", "default_http_client", "max_network_retries"):
            self.addCleanup(setattr, stripe, name, getattr(stripe, name))
        sleep = mock.patch("stripe._http_client.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.wire = mock.patch.object(stripe.RequestsClient, "request", return_value=OK).start()
        self.addCleanup(mock.patch.stopall)

    def call(self):
        return stripe_billing._stripe().Balance.retrieve()

    def open_alerts(self):
        return OpsAlert.objects.filter(key=stripe_key.ALERT_KEY, resolved_at__isnull=True)


class TestRejectedKey(StripeKeyCase):
    def test_a_rejected_key_logs_one_error_and_raises_one_alert(self):
        self.wire.return_value = _rejected()
        with self.assertLogs("origin", "ERROR") as logs:
            for _ in range(3):
                with self.assertRaises(stripe.AuthenticationError):
                    self.call()
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            ["Stripe rejected STRIPE_SECRET_KEY: api_key_expired"],
        )
        alert = self.open_alerts().get()
        self.assertEqual(alert.kind, OpsAlertKind.STRIPE_KEY)
        self.assertEqual(alert.summary, "Stripe rejected STRIPE_SECRET_KEY: api_key_expired")
        self.assertEqual(alert.detail, {"error": "api_key_expired"})
        self.assertEqual(alert.occurrences, 3)

    def test_stripes_message_reaches_no_log_alert_or_exception(self):
        self.wire.return_value = _rejected()
        with self.assertLogs("origin", "DEBUG") as logs, self.assertLogs("stripe", "DEBUG") as sdk:
            with self.assertRaises(stripe.AuthenticationError) as raised:
                self.call()
        alert = self.open_alerts().get()
        seen = " ".join(
            [r.getMessage() for r in logs.records + sdk.records]
            + [str(raised.exception), repr(raised.exception.json_body), str(alert.summary)]
            + [json.dumps(alert.detail), raised.exception.http_body]
        )
        for secret in ("WXYZ", KEY, "Expired API Key provided"):
            self.assertNotIn(secret, seen)
        self.assertEqual(raised.exception.json_body["error"]["code"], "api_key_expired")

    def test_a_key_stripe_gives_no_code_for(self):
        self.wire.return_value = _rejected(code=None)
        with self.assertLogs("origin", "ERROR"), self.assertRaises(stripe.AuthenticationError):
            self.call()
        self.assertEqual(self.open_alerts().get().detail, {"error": "authentication_error"})

    def test_a_code_that_is_not_a_plain_word_is_not_passed_on(self):
        self.wire.return_value = _rejected(code=MASKED)
        with self.assertLogs("origin", "ERROR"), self.assertRaises(stripe.AuthenticationError):
            self.call()
        alert = self.open_alerts().get()
        self.assertEqual(alert.summary, "Stripe rejected STRIPE_SECRET_KEY: authentication_error")

    def test_the_next_accepted_call_resolves_it(self):
        self.wire.return_value = _rejected()
        with self.assertLogs("origin", "ERROR"), self.assertRaises(stripe.AuthenticationError):
            self.call()
        self.wire.return_value = OK
        self.call()
        self.assertFalse(self.open_alerts().exists())
        # A new rejection says so again.
        self.wire.return_value = _rejected()
        with self.assertLogs("origin", "ERROR"), self.assertRaises(stripe.AuthenticationError):
            self.call()
        self.assertTrue(self.open_alerts().exists())

    def test_the_alert_survives_the_callers_rollback(self):
        self.wire.return_value = _rejected()
        with self.assertLogs("origin", "ERROR"), self.assertRaises(stripe.AuthenticationError):
            with transaction.atomic():
                self.call()
        self.assertTrue(self.open_alerts().exists())

    def test_rejected_again_after_it_worked_is_a_new_alert_to_send(self):
        self.wire.return_value = _rejected()
        with self.assertLogs("origin", "ERROR"), self.assertRaises(stripe.AuthenticationError):
            self.call()
        self.open_alerts().update(notified_at=timezone.now())
        self.wire.return_value = OK
        self.call()
        self.wire.return_value = _rejected()
        with self.assertLogs("origin", "ERROR"), self.assertRaises(stripe.AuthenticationError):
            self.call()
        self.assertIsNone(self.open_alerts().get().notified_at)

    def test_a_key_quoted_by_another_error_is_masked(self):
        error = {"type": "invalid_request_error", "message": f"The key '{MASKED}' lacks rights."}
        self.wire.return_value = _answer(403, {"error": error})
        with self.assertRaises(stripe.PermissionError) as raised:
            self.call()
        self.assertIn("The key '[key]' lacks rights.", str(raised.exception))
        self.assertNotIn("WXYZ", str(raised.exception) + raised.exception.http_body)

    def test_a_line_break_around_the_key_is_dropped_and_one_inside_is_refused(self):
        with override_settings(STRIPE={**settings.STRIPE, "SECRET_KEY": f" {KEY}\n"}):
            self.call()
            self.assertEqual(stripe.api_key, KEY)
        with override_settings(STRIPE={**settings.STRIPE, "SECRET_KEY": f"{KEY}\nWXYZ"}):
            with self.assertRaises(stripe_billing.BillingError) as raised:
                self.call()
        self.assertNotIn("WXYZ", str(raised.exception))

    def test_a_missing_permission_means_the_key_was_accepted(self):
        OpsAlert.objects.create(
            key=stripe_key.ALERT_KEY, kind=OpsAlertKind.STRIPE_KEY, summary="old"
        )
        self.wire.return_value = _answer(403, {"error": {"type": "invalid_request_error"}})
        with self.assertRaises(stripe.PermissionError):
            self.call()
        self.assertFalse(self.open_alerts().exists())

    def test_an_outage_neither_raises_nor_resolves(self):
        for outcome in (
            stripe.APIConnectionError("no route", should_retry=False),
            _answer(503, {"error": {"type": "api_error"}}),
            _answer(429, {"error": {"type": "rate_limit_error"}}),
            (b"<html>sign in</html>", 401, {}),
        ):
            with self.subTest(outcome=outcome):
                self.wire.side_effect = [outcome, outcome]
                with self.assertRaises(stripe.StripeError):
                    self.call()
                self.assertFalse(OpsAlert.objects.exists())
        OpsAlert.objects.create(
            key=stripe_key.ALERT_KEY, kind=OpsAlertKind.STRIPE_KEY, summary="old"
        )
        self.wire.side_effect = stripe.APIConnectionError("no route", should_retry=False)
        with self.assertRaises(stripe.APIConnectionError):
            self.call()
        self.assertTrue(self.open_alerts().exists())


class TestDailyCheck(StripeKeyCase):
    def test_once_a_day_while_the_key_works(self):
        now = timezone.now()
        stripe_key.check(now=now)
        stripe_key.check(now=now + timedelta(hours=23))
        self.assertEqual(self.wire.call_count, 1)
        self.assertEqual(self.wire.call_args.args[0], "get")
        self.assertTrue(self.wire.call_args.args[1].endswith("/v1/balance"))
        stripe_key.check(now=now + timedelta(days=1))
        self.assertEqual(self.wire.call_count, 2)

    def test_a_dead_key_is_found_and_asked_about_hourly_until_it_works(self):
        now = timezone.now()
        self.wire.return_value = _rejected()
        with self.assertLogs("origin", "ERROR"):
            stripe_key.check(now=now)
        self.assertTrue(self.open_alerts().exists())
        stripe_key.check(now=now + timedelta(minutes=50))
        self.assertEqual(self.wire.call_count, 1)
        self.wire.return_value = OK
        stripe_key.check(now=now + timedelta(hours=1))
        self.assertFalse(self.open_alerts().exists())
        stripe_key.check(now=now + timedelta(hours=3))
        self.assertEqual(self.wire.call_count, 2)

    def test_a_key_a_customer_call_found_dead_is_asked_about_within_the_hour(self):
        now = timezone.now()
        stripe_key.check(now=now)
        self.wire.return_value = _rejected()
        with self.assertLogs("origin", "ERROR"), self.assertRaises(stripe.AuthenticationError):
            self.call()
        self.wire.return_value = OK
        stripe_key.check(now=now + timedelta(hours=1))
        self.assertFalse(self.open_alerts().exists())

    def test_stripe_down_raises_nothing_and_is_asked_again_in_an_hour(self):
        now = timezone.now()
        self.wire.side_effect = stripe.APIConnectionError("no route", should_retry=False)
        with self.assertLogs("origin", "WARNING") as logs:
            stripe_key.check(now=now)
        self.assertNotIn("ERROR", [r.levelname for r in logs.records])
        self.assertFalse(OpsAlert.objects.exists())
        self.wire.side_effect = None
        stripe_key.check(now=now + timedelta(hours=1))
        self.assertEqual(self.wire.call_count, 2)
        # It answered, so the next ask is a day later.
        stripe_key.check(now=now + timedelta(hours=3))
        self.assertEqual(self.wire.call_count, 2)

    def test_no_key_or_a_publishable_one_calls_and_writes_nothing(self):
        for secret in ("", "pk_" + "test_x"):
            with self.subTest(secret=secret[:3]):
                with override_settings(STRIPE={**settings.STRIPE, "SECRET_KEY": secret}):
                    stripe_key.check()
        self.wire.assert_not_called()
        self.assertFalse(CronHeartbeat.objects.filter(name=stripe_key.CHECK_ROW).exists())

    def test_never_raises(self):
        with mock.patch.object(stripe_key, "_claim", side_effect=RuntimeError("db")):
            with self.assertLogs("origin", "WARNING"):
                stripe_key.check()

    @override_settings(OPS_HEALTH_TOKEN="probe-token")
    def test_the_outside_probe_runs_it(self):
        self.client.get("/api/v2/health/alerting/", HTTP_AUTHORIZATION="Bearer wrong")
        self.wire.assert_not_called()
        self.client.get("/api/v2/health/alerting/", HTTP_AUTHORIZATION="Bearer probe-token")
        self.assertEqual(self.wire.call_count, 1)
