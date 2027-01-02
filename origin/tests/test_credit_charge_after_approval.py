"""MIP-4280: the part of a request that runs after an approval is charged too.

One logical request, several legs: each leg's close brings the ledger up to the cost so far,
never past the policy's per-request maximum. This is people's money, so every way the second
settle can be repeated, raced or refused is pinned here, in two layers:

  * the ledger and the recorder, with no HTTP (`_Legs`);
  * the real `/agent/decide/` endpoint, with the model loop stubbed (the fake records its
    spend through the real meter).
"""

from __future__ import annotations

from unittest import mock

from django.conf import settings as dj_settings
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings

from origin.search_engine import credit_ledger, credit_usage, spend_recorder
from origin.search_engine.agent import controller
from origin.search_engine.llm import spend
from origin.search_engine.llm.types import CallUsage
from origin.search_engine.models import AiCreditEntry, AiRequestCost
from origin.tests.test_agent_decide_race import (
    URL,
    DecideRaceBase,
    _HookedAgentRun,
    agent_views,
)
from origin.tests.test_agent_resume_system_extra import ResumeBase

MODEL = "gemini-4-hydrogen"
SHADOW_ON = override_settings(
    SEARCH_ENGINE={**dj_settings.SEARCH_ENGINE, "AI_COST_METER": True, "AI_CREDITS_SHADOW": True}
)
AUTHORITATIVE = override_settings(
    SEARCH_ENGINE={
        **dj_settings.SEARCH_ENGINE,
        "AI_COST_METER": True,
        "AI_CREDITS_SHADOW": True,
        "AI_CREDITS_AUTHORITATIVE": True,
    }
)


def _cap() -> int:
    return dj_settings.CREDIT_POLICY.request_max_credits_milli


def _spend(share_of_cap: float) -> None:
    """One model call, on the bound context, costing about this share of the per-request maximum."""
    probe = CallUsage(provider="gemini", model=MODEL)
    probe.prompt_tokens = 1_000_000
    per_million = spend_recorder.price_llm_usage(probe)[0]
    usage = CallUsage(provider="gemini", model=MODEL)
    usage.prompt_tokens = int(
        dj_settings.CREDIT_POLICY.request_max_usd_micro() * share_of_cap / per_million * 1_000_000
    )
    spend.record_llm_call(usage)


def _rows(request_id):
    return list(
        AiCreditEntry.objects.filter(
            request_id=request_id, entry_type__in=AiCreditEntry.CHARGE_TYPES
        ).order_by("id")
    )


def _charged(request_id) -> int:
    return -sum(row.credits_milli for row in _rows(request_id))


def _cost_row(request_id):
    return AiRequestCost.objects.get(request_id=request_id)


class _Legs(TestCase):
    """One logical request of the ask surface, run leg by leg."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.ctx = spend.SpendContext(
            request_id="6f1c2a3e-0000-4000-8000-000000000001",
            surface="ask",
            user_id="u1",
            team_id="t1",
            plan="free",
        )
        self.rid = self.ctx.request_id

    def _leg(self, share, result=AiRequestCost.RESULT_SUCCESS):
        token = spend._context.set(self.ctx)
        try:
            if share:
                _spend(share)
        finally:
            spend._context.reset(token)
        spend_recorder.finish_request(self.ctx, result=result)


@SHADOW_ON
class ChargedPerLegTests(_Legs):
    def setUp(self):
        super().setUp()
        spend_recorder.open_request(self.ctx)

    def _assert_charged_the_cost_so_far(self):
        row = _cost_row(self.rid)
        self.assertEqual(_charged(self.rid), row.shadow_credits_milli)
        self.assertEqual(row.charged_usd_micro, row.eligible_usd_micro)

    def test_each_part_is_charged_once(self):
        self._leg(0.2)
        first = _charged(self.rid)
        self._leg(0.3)
        rows = _rows(self.rid)
        self.assertEqual([r.entry_type for r in rows], ["charge", "charge_topup"])
        self.assertEqual(rows[1].ref_id, rows[0].id)
        self.assertEqual(-rows[0].credits_milli, first)
        self.assertAlmostEqual(_charged(self.rid), _cap() // 2, delta=2)
        self._assert_charged_the_cost_so_far()

    def test_three_parts_make_one_chain(self):
        for share in (0.1, 0.2, 0.3):
            self._leg(share)
        rows = _rows(self.rid)
        self.assertEqual([r.entry_type for r in rows], ["charge", "charge_topup", "charge_topup"])
        self.assertEqual([r.ref_id for r in rows], [None, rows[0].id, rows[1].id])
        self._assert_charged_the_cost_so_far()

    def test_both_parts_together_never_pass_the_cap(self):
        self._leg(0.6)
        self._leg(3)
        self.assertEqual(_charged(self.rid), _cap())
        self._leg(3)
        self.assertEqual(len(_rows(self.rid)), 2, "nothing more once the cap is reached")
        row = _cost_row(self.rid)
        self.assertEqual(row.absorbed_usd_micro, row.computed_usd_micro - row.charged_usd_micro)

    def test_a_first_part_over_the_cap_leaves_nothing_for_the_second(self):
        self._leg(2)
        self._leg(1)
        self.assertEqual([r.entry_type for r in _rows(self.rid)], ["charge"])
        self.assertEqual(_charged(self.rid), _cap())

    def test_a_retried_close_charges_nothing_more(self):
        self._leg(0.2)
        self._leg(0.2)
        before = _charged(self.rid)
        self._leg(0)
        spend_recorder.settle_shadow_charge(self.ctx)
        self.assertEqual((len(_rows(self.rid)), _charged(self.rid)), (2, before))

    def test_a_second_part_that_fails_or_is_refused_is_not_charged(self):
        self._leg(0.2)
        first = _charged(self.rid)
        for result in (
            AiRequestCost.RESULT_PROVIDER_FAILURE,
            AiRequestCost.RESULT_APPLICATION_FAILURE,
            AiRequestCost.RESULT_SAFETY_REFUSAL,
            AiRequestCost.RESULT_USER_CANCELLATION,
        ):
            with self.subTest(result):
                self._leg(0.2, result=result)
                self.assertEqual((len(_rows(self.rid)), _charged(self.rid)), (1, first))
                # The record still says what the ledger holds for the first part.
                row = _cost_row(self.rid)
                self.assertEqual(row.shadow_credits_milli, first)
                self.assertEqual(row.eligible_usd_micro, row.charged_usd_micro)
                self.assertAlmostEqual(
                    row.charged_usd_micro,
                    first * dj_settings.CREDIT_POLICY.credit_usd * 1_000,
                    delta=1,
                )

    def test_a_second_part_cut_short_by_the_balance_is_charged(self):
        self._leg(0.2)
        self._leg(0.2, result=AiRequestCost.RESULT_CREDITS_EXHAUSTED)
        self.assertEqual(len(_rows(self.rid)), 2)
        self._assert_charged_the_cost_so_far()

    def test_a_first_part_that_cost_nothing_is_one_ordinary_charge_later(self):
        self._leg(0)
        self.assertEqual(_rows(self.rid), [])
        self._leg(0.3)
        self.assertEqual([r.entry_type for r in _rows(self.rid)], ["charge"])

    def test_a_refunded_part_is_not_billed_again(self):
        self._leg(0.3)
        credit_ledger.reverse_entry(_rows(self.rid)[0].id, reason="test", actor="test")
        self._leg(0)
        self.assertEqual(len(_rows(self.rid)), 1)
        self._leg(0.2)
        self.assertAlmostEqual(_charged(self.rid), _cap() // 2, delta=2)

    def test_an_exhausted_balance_is_still_one_request_up_to_the_cap(self):
        credit_ledger.post_charge(
            request_id="6f1c2a3e-0000-4000-8000-000000000009",
            user_id="u1",
            credits_milli=_cap(),
        )
        for _ in range(3):
            credit_ledger.post_manual(
                user_id="u1", credits_milli=-100_000, reason="drain", actor="test"
            )
        self.assertEqual(credit_ledger.balance_milli("u1", "free"), 0)
        self._leg(0.8)
        self._leg(0.8)
        self.assertEqual(_charged(self.rid), _cap())
        self.assertEqual(credit_ledger.balance_milli("u1", "free"), 0)

    def test_two_settles_at_once_post_the_difference_once(self):
        self._leg(0.2)
        cost = _cap() // 2
        real_atomic = credit_ledger.transaction.atomic
        raced = []

        def other_settle_wins_first(*args, **kwargs):
            if not raced:
                raced.append(None)
                raced.append(
                    credit_ledger.post_charge(request_id=self.rid, user_id="u1", credits_milli=cost)
                )
            return real_atomic(*args, **kwargs)

        with mock.patch.object(
            credit_ledger.transaction, "atomic", side_effect=other_settle_wins_first
        ):
            posted = credit_ledger.post_charge(
                request_id=self.rid, user_id="u1", credits_milli=cost
            )
        self.assertEqual((raced[1], posted), (True, False))
        self.assertEqual((len(_rows(self.rid)), _charged(self.rid)), (2, cost))

    def test_the_loser_of_a_race_still_posts_what_is_missing(self):
        real_atomic = credit_ledger.transaction.atomic
        raced = []

        def smaller_settle_wins_first(*args, **kwargs):
            if not raced:
                raced.append(None)
                credit_ledger.post_charge(request_id=self.rid, user_id="u1", credits_milli=1000)
            return real_atomic(*args, **kwargs)

        with mock.patch.object(
            credit_ledger.transaction, "atomic", side_effect=smaller_settle_wins_first
        ):
            credit_ledger.post_charge(request_id=self.rid, user_id="u1", credits_milli=3000)
        self.assertEqual((len(_rows(self.rid)), _charged(self.rid)), (2, 3000))

    def test_plan_and_usage_shows_one_line_for_the_request(self):
        self._leg(0.2)
        before = credit_ledger.balance_breakdown("u1", "free")
        self._leg(0.3)
        after = credit_ledger.balance_breakdown("u1", "free")
        self.assertEqual(after.monthly_allowance_milli, before.monthly_allowance_milli)
        total = round(_charged(self.rid) / 1000, 2)
        user = mock.Mock(pk="u1")
        usage = credit_usage.usage_for(user, tier="free")
        self.assertEqual(usage["by_job"], [{"job": "ask", "count": 1, "credits": total}])
        self.assertEqual([c["credits"] for c in usage["recent"]], [total])
        self.assertEqual(credit_ledger.spent_on_surface_milli("u1", "ask"), _charged(self.rid))
        credit_ledger.reverse_entry(_rows(self.rid)[1].id, reason="test", actor="test")
        recent = credit_usage.recent_for(user)[0]
        self.assertTrue(recent[0]["reversed"])
        self.assertEqual(recent[0]["credits"], round(-_rows(self.rid)[0].credits_milli / 1000, 2))

    def test_rebuild_never_charges_and_never_overstates(self):
        self._leg(0.2)
        first = _charged(self.rid)
        # Events of a second part whose charge was never posted (a request from before MIP-4280).
        token = spend._context.set(self.ctx)
        try:
            _spend(0.3)
        finally:
            spend._context.reset(token)
        call_command("ai_cost_report", "--rebuild", "--days", "7", stdout=mock.Mock())
        self.assertEqual(_charged(self.rid), first)
        row = _cost_row(self.rid)
        self.assertAlmostEqual(
            row.charged_usd_micro, first * dj_settings.CREDIT_POLICY.credit_usd * 1_000, delta=1
        )


@SHADOW_ON
class DecideChargeTests(DecideRaceBase):
    """The endpoint: ask leg recorded as it is at a pause, then approve or reject."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.share = 0.3
        self.fails = False
        self.pauses_again = False
        self.budgets = []

        def loop(*, emit, **kwargs):
            self.budgets.append(spend.current_context().credit_budget_usd_micro)
            _spend(self.share)
            if self.fails:
                emit({"type": "error", "message": "the provider broke"})
                return None
            emit({"type": "answer_delta", "text": "all done"})
            emit({"type": "done"})
            return None

        patcher = mock.patch.object(controller, "_drive_loop", side_effect=loop)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _paused(self, share=0.2, *, row_has_run_id=True):
        """A run paused for approval, with its first leg metered and charged."""
        run, token, step = self._paused_run()
        ctx = spend.SpendContext(
            request_id=str(run.run_id),  # any id of its own
            surface="ask",
            user_id=str(self.user.id),
            team_id=str(self.team.pk),
            plan="free",
            run_id=str(run.run_id),
        )
        spend_recorder.open_request(ctx)
        bound = spend._context.set(ctx)
        try:
            _spend(share)
        finally:
            spend._context.reset(bound)
        if row_has_run_id:
            spend_recorder.finish_request(ctx, result=AiRequestCost.RESULT_SUCCESS)
        return run, token, ctx.request_id

    def _decide(self, run, token, decision="approve"):
        resp = self.client.post(
            URL,
            {"run_id": str(run.run_id), "approval_token": str(token), "decision": decision},
            format="json",
        )
        if resp.status_code == 200:
            b"".join(resp.streaming_content)
        return resp.status_code

    def test_approve_charges_the_second_part_once(self):
        run, token, rid = self._paused()
        first = _charged(rid)
        self.assertEqual(self._decide(run, token), 200)
        self.assertEqual(len(_rows(rid)), 2)
        self.assertGreater(_charged(rid), first)
        self.assertAlmostEqual(_charged(rid), _cap() // 2, delta=2)
        self.assertEqual(AiRequestCost.objects.count(), 1, "one logical request")

    def test_a_repeated_approval_charges_nothing_more(self):
        run, token, rid = self._paused()
        self._decide(run, token)
        before = _charged(rid)
        self.assertEqual(self._decide(run, token), 409)
        self.assertEqual(self._decide(run, token, "reject"), 409)
        self.assertEqual((len(_rows(rid)), _charged(rid)), (2, before))

    def test_two_tabs_charge_once(self):
        run, token, rid = self._paused()

        statuses = []
        real_agent_run = agent_views.AgentRun

        def other_tab_decides_first():
            hooked = agent_views.AgentRun
            agent_views.AgentRun = real_agent_run
            try:
                statuses.append(self._decide(run, token))
            finally:
                agent_views.AgentRun = hooked

        with mock.patch.object(agent_views, "AgentRun", _HookedAgentRun(other_tab_decides_first)):
            statuses.append(self._decide(run, token))
        self.assertEqual(statuses, [200, 409])
        self.assertEqual((len(_rows(rid)), self.tool.calls), (2, 1))
        self.assertAlmostEqual(_charged(rid), _cap() // 2, delta=2)

    def test_a_reject_charges_the_reply_to_it(self):
        run, token, rid = self._paused()
        self.assertEqual(self._decide(run, token, "reject"), 200)
        self.assertEqual((len(_rows(rid)), self.tool.calls), (2, 0))

    def test_a_second_part_that_fails_charges_nothing_more(self):
        run, token, rid = self._paused()
        first = _charged(rid)
        self.fails = True
        self.assertEqual(self._decide(run, token), 200)
        self.assertEqual((len(_rows(rid)), _charged(rid)), (1, first))

    def test_the_cap_holds_across_the_approval(self):
        run, token, rid = self._paused(0.7)
        self.share = 0.7
        self._decide(run, token)
        self.assertEqual(_charged(rid), _cap())

    def test_an_approval_before_the_first_leg_closed_is_still_the_same_request(self):
        run, token, rid = self._paused(0.7, row_has_run_id=False)
        self.share = 0.7
        self._decide(run, token)
        self.assertEqual(AiRequestCost.objects.count(), 1)
        self.assertEqual(_charged(rid), _cap())

    @AUTHORITATIVE
    def test_the_second_part_stops_at_what_is_left_of_the_balance(self):
        run, token, _rid = self._paused()
        left = credit_ledger.balance_milli(str(self.user.id), "free")
        self._decide(run, token)
        self.assertEqual(
            self.budgets, [int(round(left * dj_settings.CREDIT_POLICY.credit_usd * 1_000))]
        )

    @AUTHORITATIVE
    def test_an_empty_balance_still_runs_the_approved_action_and_is_capped(self):
        run, token, rid = self._paused(0.7)
        credit_ledger.post_manual(
            user_id=str(self.user.id), credits_milli=-1_000_000, reason="drain", actor="test"
        )
        self.share = 0.7
        self.assertEqual(self._decide(run, token), 200)
        self.assertEqual((self.tool.calls, self.budgets), (1, [1]))
        self.assertEqual(_charged(rid), _cap())

    def test_credits_off_sets_no_budget(self):
        run, token, _rid = self._paused()
        self._decide(run, token)
        self.assertEqual(self.budgets, [0])


@SHADOW_ON
class RealStreamChargeTests(ResumeBase):
    """The real `/ask/` and `/decide/` streams and the real agent loop: only the model is scripted."""

    script = ("write", "answer")

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        play = self.model.generate_step

        def metered_step(*args, **kwargs):
            _spend(0.2)
            yield from play(*args, **kwargs)

        self.model.generate_step = metered_step

    def _request_id(self):
        return str(AiRequestCost.objects.get(surface="ask").request_id)

    def test_the_pause_is_charged_and_the_approval_adds_the_difference(self):
        run_id, token = self.ask()
        rid = self._request_id()
        self.assertEqual(_cost_row(rid).result, AiRequestCost.RESULT_SUCCESS)
        self.assertAlmostEqual(_charged(rid), _cap() // 5, delta=2)
        self.decide_to_the_end(run_id, token)
        self.assertEqual([r.entry_type for r in _rows(rid)], ["charge", "charge_topup"])
        self.assertAlmostEqual(_charged(rid), 2 * _cap() // 5, delta=2)

    def test_a_second_pause_is_charged_too(self):
        self.model.script = ["write", "write", "answer"]
        run_id, token = self.ask()
        rid = self._request_id()
        events = self.decide_to_the_end(run_id, token)
        again = [e for e in events if e["type"] == "tool_call_pending_approval"][0]
        self.assertAlmostEqual(_charged(rid), 2 * _cap() // 5, delta=2)
        self.decide_to_the_end(run_id, again["approval_token"])
        self.assertEqual(len(_rows(rid)), 3)
        self.assertAlmostEqual(_charged(rid), 3 * _cap() // 5, delta=2)
