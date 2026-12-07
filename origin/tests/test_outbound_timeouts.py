"""Explicit timeouts on the Stripe and Anthropic clients (MIP-3003).

The Stripe tests run the real SDK and replace only `requests.Session.request`, the point where the
call would leave the process. Each attempt records the timeout it was given and raises the error a
silent server raises, so one test per call site pins both the value and what the caller does with it.
"""

from datetime import timedelta
from unittest import mock

import anthropic
import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from origin.models.common.user_models import CustomUser
from origin.search_engine.llm import claude_client
from origin.services import stripe_billing, stripe_retention

from .test_base import BaseAPITestCase

STRIPE = {
    "SECRET_KEY": "sk_test_x",
    "WEBHOOK_SECRET": "whsec_x",
    "PRICE_CORE": "price_core_t",
    "PRICE_PRO": "price_pro_t",
    "PRICE_MAX": "price_max_t",
    "AUTOMATIC_TAX": False,
    "DEFAULT_CURRENCY": "jpy",
    "PRICES_BY_CURRENCY": {},
    "CREDIT_PACK_PRICES": {"jpy": {"pack_10": "price_pack_t"}},
}


@override_settings(STRIPE=STRIPE)
class StripeTimeoutTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.attempts: list[dict] = []

        def silent_server(session, method, url, **kwargs):
            self.attempts.append({"method": method.lower(), "url": url, **kwargs})
            raise requests.exceptions.ReadTimeout("no answer")

        for patcher in (
            mock.patch.object(requests.Session, "request", silent_server),
            # The SDK's backoff between attempts.
            mock.patch("stripe._http_client.time.sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user.stripe_customer_id = "cus_t"
        self.user.save(update_fields=["stripe_customer_id"])
        self.team.stripe_customer_id = "cus_team_t"
        self.team.save(update_fields=["stripe_customer_id"])

    def assert_timed_out(self, path: str, *, calls: int = 1):
        """`calls` requests to `path`, each tried twice with the explicit timeout."""
        self.assertEqual(len(self.attempts), 2 * calls, [a["url"] for a in self.attempts])
        for attempt in self.attempts:
            self.assertIn(path, attempt["url"])
            self.assertEqual(attempt["timeout"], 5)

    def assert_billing_error(self, path: str, call):
        with self.assertRaises(stripe_billing.BillingError):
            call()
        self.assert_timed_out(path)

    def test_the_values(self):
        self.assertEqual(stripe_billing.STRIPE_TIMEOUT_SECONDS, 5)
        self.assertEqual(stripe_billing.STRIPE_MAX_NETWORK_RETRIES, 1)

    def test_plan_price_is_left_out(self):
        self.assertIsNone(stripe_billing.price_display("pro"))
        self.assert_timed_out("/v1/prices/price_pro_t")

    def test_credit_pack_price_is_left_out(self):
        self.assertIsNone(stripe_billing.credit_pack_price_display("pack_10"))
        self.assert_timed_out("/v1/prices/price_pack_t")

    def test_customer_check(self):
        self.assert_billing_error(
            "/v1/customers/cus_t", lambda: stripe_billing.ensure_customer(self.user)
        )

    def test_customer_create(self):
        self.user.stripe_customer_id = None
        self.assert_billing_error(
            "/v1/customers", lambda: stripe_billing.ensure_customer(self.user)
        )

    def test_a_retried_write_keeps_its_idempotency_key(self):
        self.user.stripe_customer_id = None
        with self.assertRaises(stripe_billing.BillingError):
            stripe_billing.ensure_customer(self.user)
        first, second = [a["headers"]["Idempotency-Key"] for a in self.attempts]
        self.assertEqual(first, second)

    def test_team_customer_create(self):
        self.team.stripe_customer_id = None
        self.assert_billing_error(
            "/v1/customers", lambda: stripe_billing.ensure_team_customer(self.team)
        )

    def test_checkout(self):
        with mock.patch.object(stripe_billing, "ensure_customer", return_value="cus_t"):
            self.assert_billing_error(
                "/v1/checkout/sessions",
                lambda: stripe_billing.create_checkout_session(self.user, "pro"),
            )

    def test_credit_pack_checkout(self):
        with mock.patch.object(stripe_billing, "ensure_customer", return_value="cus_t"):
            self.assert_billing_error(
                "/v1/checkout/sessions",
                lambda: stripe_billing.create_credit_pack_checkout_session(self.user, "pack_10"),
            )

    def test_team_checkout(self):
        with mock.patch.object(stripe_billing, "ensure_team_customer", return_value="cus_t"):
            self.assert_billing_error(
                "/v1/checkout/sessions",
                lambda: stripe_billing.create_team_checkout_session(self.team, "pro"),
            )

    def test_portal(self):
        self.assert_billing_error(
            "/v1/billing_portal/sessions",
            lambda: stripe_billing.create_portal_session(self.user),
        )

    def test_team_portal(self):
        self.assert_billing_error(
            "/v1/billing_portal/sessions",
            lambda: stripe_billing.create_team_portal_session(self.team),
        )

    def test_subscription_overview(self):
        self.assert_billing_error(
            "/v1/subscriptions", lambda: stripe_billing.subscription_overview(self.user)
        )

    def test_scheduled_change_read_is_left_out(self):
        out = stripe_billing._pending_plan_change(
            stripe_billing._stripe(), {"schedule": "sub_sched_t"}, "pro"
        )
        self.assertEqual(out, (None, None))
        self.assert_timed_out("/v1/subscription_schedules/sub_sched_t")

    def test_schedule_release_does_not_fail_the_webhook(self):
        released = stripe_billing._release_pending_change_on_upgrade(
            {"schedule": "sub_sched_t"}, "core", "pro"
        )
        self.assertFalse(released)
        self.assert_timed_out("/v1/subscription_schedules/sub_sched_t/release")

    def test_reconcile(self):
        self.assert_billing_error(
            "/v1/subscriptions", lambda: stripe_billing.reconcile_from_stripe(self.user)
        )
        self.assertEqual(self.user.tier or "free", "free")

    def test_team_reconcile(self):
        self.assert_billing_error(
            "/v1/subscriptions", lambda: stripe_billing.reconcile_team_from_stripe(self.team)
        )

    def test_credit_pack_reconcile_grants_nothing(self):
        self.assertEqual(stripe_billing.reconcile_credit_packs(self.user), 0)
        self.assert_timed_out("/v1/checkout/sessions")

    def test_seat_sync_does_not_block_member_changes(self):
        out = stripe_billing.sync_team_subscription_quantity(self.team.team_id)
        self.assertEqual(out, "failed (logged)")
        self.assert_timed_out("/v1/subscriptions")

    def test_cancel_on_account_deletion(self):
        self.assert_billing_error(
            "/v1/subscriptions", lambda: stripe_billing.cancel_subscriptions_now("cus_t")
        )

    def test_old_customer_redaction_counts_a_failure_and_keeps_the_row(self):
        CustomUser.objects.filter(pk=self.user.pk).update(
            is_deleted=True, ts_updated_at=timezone.now() - timedelta(days=3000)
        )
        with self.assertLogs(stripe_retention.log, "WARNING"):
            out = stripe_retention.redact(apply=True)
        self.assertEqual((out.failed, out.redacted), (1, 0))
        self.user.refresh_from_db()
        self.assertEqual(self.user.stripe_customer_id, "cus_t")
        self.assert_timed_out("/v1/subscriptions")

    def test_checkout_endpoint_answers_503(self):
        self.authenticate()
        res = self.client.post("/api/v2/billing/checkout/", {"plan": "pro"}, format="json")
        self.assertEqual(res.status_code, 503)
        self.assert_timed_out("/v1/customers/cus_t")


class AnthropicTimeoutTests(SimpleTestCase):
    def test_a_timeout_in_the_stream_is_raised_and_recorded_like_any_failure(self):
        sdk = mock.Mock()
        sdk.messages.stream.side_effect = anthropic.APITimeoutError(request=mock.Mock())
        with (
            mock.patch.object(claude_client, "_get_client", return_value=sdk),
            mock.patch.object(claude_client.spend, "record_llm_call") as record,
            self.assertLogs(claude_client.log, "ERROR"),
            self.assertRaises(anthropic.APITimeoutError),
        ):
            list(claude_client.ClaudeClient().generate_step([], [], "sys"))
        self.assertIn("APITimeoutError", record.call_args.kwargs["error"])
        self.assertEqual(
            sdk.messages.stream.call_args.kwargs["timeout"],
            anthropic.Timeout(connect=5.0, read=60.0, write=30.0, pool=10.0),
        )
