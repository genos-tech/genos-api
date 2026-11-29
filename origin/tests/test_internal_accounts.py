"""Team-internal and test accounts (`CustomUser.is_internal`, MIP-2653).

For each report: one marked and one unmarked account, and only the unmarked one counted (the
money reports keep the marked one's spend, on its own line).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from io import StringIO

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.common.security_event_models import SecurityAction, SecurityEvent
from origin.models.common.trial_models import CoreTrial
from origin.search_engine import cost_dashboard
from origin.search_engine.models import (
    AgentLlmCall,
    AgentRun,
    AgentStep,
    AiCreditEntry,
    AiRequestCost,
    AiSpendEvent,
)
from origin.services import operator_audit
from origin.services.internal_accounts import internal_user_ids
from origin.tests.test_base import BaseAPITestCase


def _run(name, *args) -> str:
    out = StringIO()
    call_command(name, *args, stdout=out)
    return out.getvalue()


class _TwoAccounts(BaseAPITestCase):
    """`self.user` is a member, `self.user2` is marked internal."""

    def setUp(self):
        super().setUp()
        type(self.user2)._default_manager.filter(pk=self.user2.pk).update(is_internal=True)
        self.member = str(self.user.pk)
        self.internal = str(self.user2.pk)
        cache.clear()
        self.addCleanup(cache.clear)


class MarkCommandTests(BaseAPITestCase):
    def mark(self, *args):
        return _run("mark_internal_account", *args)

    def marked(self):
        self.user.refresh_from_db()
        return self.user.is_internal

    def test_new_accounts_are_not_marked(self):
        self.assertFalse(self.user.is_internal)
        self.assertEqual(internal_user_ids(), set())

    def test_dry_run_is_the_default_and_writes_nothing(self):
        text = self.mark(str(self.user.pk), "--reason", "dummy account")
        self.assertIn("[dry-run]", text)
        self.assertFalse(self.marked())
        self.assertFalse(
            SecurityEvent.objects.filter(action=SecurityAction.OPERATOR_INTERNAL_MARK).exists()
        )

    def test_apply_marks_and_audits_and_unmark_takes_it_off(self):
        self.mark(str(self.user.pk), "--reason", "dummy account", "--apply")
        self.assertTrue(self.marked())
        row = SecurityEvent.objects.get(action=SecurityAction.OPERATOR_INTERNAL_MARK)
        self.assertEqual(row.target_id, str(self.user.pk))
        self.assertEqual(row.metadata["reason"], "dummy account")
        self.assertTrue(row.metadata["is_internal"])
        self.assertNotIn("@", str(row.metadata) + row.target_label)

        self.mark(str(self.user.pk), "--reason", "back", "--unmark", "--apply")
        self.assertFalse(self.marked())
        self.assertEqual(
            SecurityEvent.objects.filter(action=SecurityAction.OPERATOR_INTERNAL_MARK).count(), 2
        )

    def test_the_mark_does_not_touch_the_persons_activity_columns(self):
        before = (
            type(self.user)
            ._default_manager.values("ts_updated_at", "last_seen")
            .get(pk=self.user.pk)
        )
        self.mark(str(self.user.pk), "--reason", "x", "--apply")
        after = (
            type(self.user)
            ._default_manager.values("ts_updated_at", "last_seen")
            .get(pk=self.user.pk)
        )
        self.assertEqual(before, after)

    def test_a_second_run_writes_nothing(self):
        self.mark(str(self.user.pk), "--reason", "x", "--apply")
        self.assertIn("nothing to do", self.mark(str(self.user.pk), "--reason", "x", "--apply"))
        self.assertEqual(
            SecurityEvent.objects.filter(action=SecurityAction.OPERATOR_INTERNAL_MARK).count(), 1
        )

    def test_bad_input_is_refused(self):
        for args in (
            ["not-a-uuid", "--reason", "x"],
            [str(uuid.uuid4()), "--reason", "x"],
            [str(self.user.pk), "--reason", "   "],
            [str(self.user.pk), "--reason", "ask a@example.com"],
        ):
            with self.subTest(args=args), self.assertRaises(CommandError):
                self.mark(*args)
        self.assertFalse(self.marked())

    def test_it_is_on_the_operator_allowlist(self):
        self.assertIn("mark_internal_account", operator_audit.ALLOWED_INTERACTIVE)


class ProfilePayloadTests(_TwoAccounts):
    def me(self, user):
        access = str(RefreshToken.for_user(user).access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        return self.client.get("/api/v2/user/me/").data

    def test_the_sign_in_response_carries_the_mark(self):
        type(self.user2)._default_manager.filter(pk=self.user2.pk).update(is_email_verified=True)
        res = self.client.post(
            "/api/v2/user/signin/",
            {"email": "other@example.com", "password": "otherpass123"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertIs(res.json()["is_internal"], True)

    def test_me_carries_the_mark(self):
        self.assertIs(self.me(self.user)["is_internal"], False)
        self.assertIs(self.me(self.user2)["is_internal"], True)

    def test_a_request_can_never_set_it(self):
        access = str(RefreshToken.for_user(self.user).access_token)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        res = self.client.put(
            "/api/v2/user/profile/",
            {"user_id": str(self.user.pk), "is_internal": True},
            format="json",
        )
        self.assertEqual(res.status_code, 400)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_internal)


class AiCostReportTests(_TwoAccounts):
    def setUp(self):
        super().setUp()
        for user, jpy, usd in ((self.member, 1000, 7_000), (self.internal, 3000, 21_000)):
            AiSpendEvent.objects.create(
                request_id=uuid.uuid4(),
                user_id=user,
                surface="ask",
                purpose="loop",
                provider="gemini",
                model="gemini-3.6-flash",
                cost_basis="priced",
                rate_card_version="card-a",
                cost_jpy_milli=jpy,
                cost_usd_micro=usd,
            )

    def test_totals_keep_the_spend_and_name_the_internal_share(self):
        text = _run("ai_cost_report", "--days", "7", "--by-user")
        self.assertIn("spend: ¥4.00", text)
        self.assertIn("of which internal and test accounts: ¥3.00  ($0.0210), 1 paid call(s)", text)
        lines = [ln for ln in text.splitlines() if "calls" in ln and "(internal)" in ln]
        self.assertEqual(len(lines), 1)
        self.assertIn(self.internal, lines[0])

    def test_no_line_without_a_marked_account(self):
        type(self.user2)._default_manager.filter(pk=self.user2.pk).update(is_internal=False)
        self.assertNotIn("internal and test", _run("ai_cost_report", "--days", "7"))

    def test_dashboard_names_the_internal_share(self):
        data = cost_dashboard.collect(days=7)
        self.assertEqual(data["totals"]["jpy_milli"], 4000)
        self.assertEqual(data["internal"], {"calls": 1, "jpy_milli": 3000, "usd_micro": 21_000})
        page = cost_dashboard.render_html(data)
        self.assertIn("Internal and test accounts", page)
        self.assertNotIn(self.internal, page)

    def test_dashboard_has_no_card_without_a_marked_account(self):
        type(self.user2)._default_manager.filter(pk=self.user2.pk).update(is_internal=False)
        page = cost_dashboard.render_html(cost_dashboard.collect(days=7))
        self.assertNotIn("Internal and test accounts", page)


class AiCreditReportTests(_TwoAccounts):
    def setUp(self):
        super().setUp()
        for user, usd, milli in ((self.member, 100_000, 1000), (self.internal, 300_000, 3000)):
            AiRequestCost.objects.create(
                request_id=uuid.uuid4(),
                user_id=user,
                plan="free",
                surface="ask",
                result=AiRequestCost.RESULT_SUCCESS,
                computed_usd_micro=usd,
                eligible_usd_micro=usd,
                shadow_credits_milli=milli,
                quoted_max_credits_milli=5000,
                started_at=timezone.now(),
            )
            AiCreditEntry.objects.create(
                user_id=user,
                plan="free",
                period=timezone.now().strftime("%Y-%m"),
                entry_type=AiCreditEntry.ENTRY_CHARGE,
                credits_milli=-milli,
            )

    def test_only_the_member_is_counted_and_the_internal_cost_has_its_line(self):
        text = _run("ai_credit_report")
        self.assertIn(
            "internal and test accounts (not in the figures below): 1 user(s), 1 request(s), "
            "actual cost $0.30, 3.00cr",
            text,
        )
        self.assertRegex(text, r"free\s+1\s+1\.00cr")
        self.assertIn("(n=1)", text)
        self.assertIn("actual cost $0.10   eligible", text)


    def test_only_internal_data_does_not_blame_the_switch(self):
        AiCreditEntry.objects.filter(user_id=self.member).delete()
        AiRequestCost.objects.filter(user_id=self.member).delete()
        text = _run("ai_credit_report")
        self.assertIn("No member shadow-credit data", text)
        self.assertNotIn("AI_CREDITS_SHADOW", text)


class AgentRunMetricsTests(_TwoAccounts):
    def setUp(self):
        super().setUp()
        for user, tool, model in (
            (self.member, "member_tool", "gemini-3.5-flash-lite"),
            (self.internal, "internal_tool", "gemini-3.5-flash-lite"),
        ):
            run = AgentRun.objects.create(
                team_id="team-1",
                user_id=user,
                query="q",
                status="done",
                finished_at=timezone.now() + timedelta(seconds=1),
            )
            AgentLlmCall.objects.create(
                run=run,
                team_id="team-1",
                step_index=0,
                purpose="loop",
                provider="gemini",
                model=model,
                latency_ms=100,
                prompt_tokens=1_000_000,
                output_tokens=500_000,
                total_tokens=1_500_000,
            )
            AgentStep.objects.create(run=run, step_index=0, tool_name=tool, latency_ms=10)

    def test_the_internal_account_is_left_out_and_its_cost_has_one_line(self):
        text = _run("agent_run_metrics", "--days", "7")
        self.assertIn("Runs (1 completed)", text)
        self.assertIn("member_tool", text)
        self.assertNotIn("internal_tool", text)
        self.assertIn("llm calls: 1", text)
        self.assertIn(
            "internal and test accounts (not in the figures above): 1 llm call(s), ~$1.55", text
        )

    def test_only_internal_activity_still_says_what_it_cost(self):
        AgentRun.objects.filter(user_id=self.member).delete()
        AgentRun.objects.filter(user_id=self.internal).update(finished_at=None)
        text = _run("agent_run_metrics", "--days", "7")
        self.assertIn("No telemetry", text)
        self.assertIn("1 llm call(s)", text)


class FirstMonthTrialStatusTests(_TwoAccounts):
    def test_status_counts_members_only(self):
        now = timezone.now()
        for user in (self.user, self.user2):
            CoreTrial.objects.create(user=user, started_at=now, ends_at=now + timedelta(days=30))
        text = _run("first_month_trial", "status")
        self.assertIn("1 started, 1 running, 0 ended", text)
        self.assertIn("internal and test accounts (not counted): 1 trial(s)", text)
