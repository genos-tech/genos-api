"""The Django half of the cost meter: `SpendRecord` -> `AiSpendEvent`.

Registered onto `llm/spend.py` at app-ready (`apps.py`). That module
holds the ContextVar and the neutral record type and imports nothing
from Django; this one owns pricing and persistence. Keeping them apart
is what lets the LLM adapters stay importable and testable with no
database, which is the same reason `llm/types.py` exists at all.

Pricing happens HERE, at write time, not in a report — the ledger's job
is to be reconcilable against a provider invoice months later, and that
is only possible if each row remembers the rate card and FX rate that
produced it.

Everything is best-effort. Accounting must never break generation: a
failure to record loses a row, a raise here would lose the user's
answer.
"""

from __future__ import annotations

import logging

from django.conf import settings

from origin.search_engine import credits
from origin.search_engine.llm import spend

log = logging.getLogger(__name__)

_BASIS_PRICED = "priced"
_BASIS_UNPRICED = "unpriced"
_BASIS_INCOMPLETE = "incomplete"


def _enabled() -> bool:
    return bool(settings.SEARCH_ENGINE.get("AI_COST_METER", False))


def _rate_card():
    catalog = getattr(settings, "LLM_CATALOG", None)
    return getattr(catalog, "rate_card", None) if catalog is not None else None


def price_llm_usage(usage) -> tuple[int, int, str]:
    """`(usd_micro, jpy_milli, basis)` for one LLM call's token usage.

    The four billable buckets, priced from the catalog by exact model
    id. `thought` folds into output (Gemini bills thinking at the output
    rate) and `tool_prompt` folds into input.

    Returns basis `unpriced` — with a cost of 0 — when the model has no
    rate. That 0 is MEANINGLESS and callers must never fold it into a
    total; it is reported as its own line instead. A model can be
    legitimately unpriced when an operator pins a preview id via env.
    """
    catalog = getattr(settings, "LLM_CATALOG", None)
    card = _rate_card()
    if catalog is None or card is None:
        return 0, 0, _BASIS_UNPRICED

    price = catalog.price_for(usage.model)
    if price is None:
        return 0, 0, _BASIS_UNPRICED

    prompt = max(int(usage.prompt_tokens), 0) + max(int(usage.tool_prompt_tokens), 0)
    cached = max(int(usage.cached_tokens), 0)
    cache_write = max(int(usage.cache_write_tokens), 0)
    output = max(int(usage.output_tokens), 0) + max(int(usage.thought_tokens), 0)

    # A tiered model (Claude Haiku 5.5) bills the WHOLE request at its
    # higher card once the prompt passes the threshold, and the prompt
    # counts cache reads and writes — a mostly-cached 150K prompt still
    # pays the long rates. Flat-priced models get `price` back unchanged.
    price = price.for_prompt(prompt + cached + cache_write)

    usd = (
        prompt * price.input
        + cached * price.cached_input
        + cache_write * price.cache_write
        + output * price.output
    ) / 1_000_000.0

    # Integer micros/millis, never float storage — this ledger has to
    # reconcile against an invoice, and float sums drift unboundedly.
    usd_micro = int(round(usd * 1_000_000))
    jpy_milli = int(round(usd * float(card.fx_jpy_per_usd) * 1000))
    basis = _BASIS_PRICED
    if prompt == 0 and cached == 0 and output == 0 and cache_write == 0:
        # The provider never reported usage — the call died mid-stream,
        # or returned nothing. Distinguished from `priced` so the report
        # can show how much spend we know happened but cannot size.
        basis = _BASIS_INCOMPLETE
    return usd_micro, jpy_milli, basis


def price_units(unit_kind: str, provider: str, model: str, units: int) -> tuple[int, int, str]:
    """`(usd_micro, jpy_milli, basis)` for one per-unit-billed call.

    `units` is the PROVIDER'S billable quantity (Tavily credits, Cohere
    search units) — the call sites record it that way, so pricing is a
    straight multiply with no unit conversion hidden here.

    A zero-unit row with a known rate prices to 0 as `priced`, because
    that 0 is TRUE: a failed search is not billed by anyone. That is
    different from `unpriced`, whose 0 is meaningless — and it is what
    stops every ask that merely *used* the web from being flagged
    `has_unpriced` forever, which had made that flag mean nothing.
    """
    catalog = getattr(settings, "LLM_CATALOG", None)
    card = _rate_card()
    if catalog is None or card is None:
        return 0, 0, _BASIS_UNPRICED
    rate = catalog.unit_price_for(unit_kind, provider, model)
    if rate is None:
        return 0, 0, _BASIS_UNPRICED
    usd = max(int(units), 0) * rate
    usd_micro = int(round(usd * 1_000_000))
    jpy_milli = int(round(usd * float(card.fx_jpy_per_usd) * 1000))
    return usd_micro, jpy_milli, _BASIS_PRICED


def _credit_policy():
    return getattr(settings, "CREDIT_POLICY", None)


def _shadow_enabled() -> bool:
    """Shadow credits require the meter — no rollup, no charge."""
    return _enabled() and bool(settings.SEARCH_ENGINE.get("AI_CREDITS_SHADOW", False))


def _shadow_decision(ctx: spend.SpendContext) -> dict:
    """The V2 §3.5 quote/reserve flow, as recorded fact (layer 5).

    Returns the rollup fields for what an AUTHORITATIVE credit system
    would have done at this request's start: the quoted max, the
    balance as it stood, and whether the request would have been
    refused. Point-in-time by necessity — the balance moves with every
    request, so none of this is reconstructable later.

    `would_have_blocked` MIRRORS THE REAL GATE and has to keep doing so.
    It used to ask "did the balance cover the quote", which was the gate
    at the time; the gate now refuses only an exhausted balance and
    stops over-spend mid-run instead. Left as it was, this field would
    have counted every user below 5 credits as blocked — inflating the
    one number in `ai_credit_report` that the allowance decision is
    made on, in the direction that argues for raising allowances.

    In shadow there is nothing to actually reserve; recording
    balance-before and the quote IS the reservation, and the posted
    charge at settle is its release. Only billable surfaces read a
    balance (the read materializes the month's grant): quoting the
    search path would add a query to a surface that can never be
    charged.

    Never raises, and the empty dict is the honest default — a shadow
    field that silently defaulted to "would not have blocked" on an
    error would corrupt the one number Phase 1 exists to produce.
    """
    if not _shadow_enabled():
        return {}
    try:
        from origin.search_engine import credit_ledger, credits  # noqa: PLC0415

        policy = _credit_policy()
        if policy is None or ctx.surface not in policy.billable_surfaces:
            return {}
        quote = credits.quote_max_credits_milli(policy)
        balance = credit_ledger.balance_milli(ctx.user_id, ctx.plan)
        return {
            "quoted_max_credits_milli": quote,
            "balance_before_milli": balance,
            "would_have_blocked": balance is not None and balance <= 0,
        }
    except Exception:  # noqa: BLE001 — shadow accounting never breaks a request
        log.debug("shadow decision failed", exc_info=True)
        return {}


def finish_request(ctx: spend.SpendContext, *, result: str) -> None:
    """Close the rollup AND settle its shadow charge — the request
    lifecycle's terminal call.

    This is what entry points call when a logical request truly ends.
    `close_request` alone is the rollup derivation (what `--rebuild`
    replays); the ledger posting rides only on THIS function, so a
    rebuild is structurally incapable of re-posting history.
    """
    close_request(ctx, result=result, settling=True)
    settle_shadow_charge(ctx)


def settle_shadow_charge(ctx: spend.SpendContext) -> None:
    """Post the request's final charge to the credit ledger.

    Reached only through `finish_request` (the request lifecycle's
    terminal call) — and deliberately NOT through `close_request`
    itself. `ai_cost_report --rebuild` re-derives rollups through
    `close_request`; if posting lived there, a rebuild under a newer
    policy would re-post history — the exact failure the append-only
    ledger exists to prevent, and `RebuildGuardTests` fails the moment
    someone moves it.

    Reads the closed rollup row rather than recomputing: the row IS the
    settled statement (result, credits, both policy versions), and the
    charge must match it exactly. The row holds the cost of every leg so
    far and `post_charge` takes only what the ledger is still missing, so
    a retried close is a no-op and a resumed leg pays its difference.
    Failed requests have shadow_credits 0 and post nothing.
    """
    if not _shadow_enabled():
        return
    try:
        from origin.search_engine import credit_ledger  # noqa: PLC0415
        from origin.search_engine.models import AiRequestCost  # noqa: PLC0415

        row = AiRequestCost.objects.filter(request_id=ctx.request_id).first()
        if row is None or row.shadow_credits_milli <= 0:
            return
        credit_ledger.post_charge(
            request_id=str(row.request_id),
            user_id=row.user_id,
            team_id=row.team_id or "",
            credits_milli=int(row.shadow_credits_milli),
            period=credit_ledger.period_for(row.started_at),
            credit_policy_version=row.credit_policy_version,
            plan_entitlement_version=row.plan_entitlement_version,
        )
    except Exception:  # noqa: BLE001
        log.debug("Failed to settle shadow charge", exc_info=True)


def record(rec: spend.SpendRecord) -> None:
    """Persist one `SpendRecord`. Never raises."""
    if not _enabled():
        return
    try:
        from origin.search_engine.models import AiSpendEvent  # noqa: PLC0415

        card = _rate_card()
        usage = rec.usage
        if usage is not None:
            # Note a failed call is still priced on whatever usage the
            # provider did report — a stream that died after emitting
            # output was billed for that output.
            usd_micro, jpy_milli, basis = price_llm_usage(usage)
            tokens = {
                "prompt_tokens": max(int(usage.prompt_tokens), 0),
                "cached_tokens": max(int(usage.cached_tokens), 0),
                "cache_write_tokens": max(int(usage.cache_write_tokens), 0),
                "output_tokens": max(int(usage.output_tokens), 0),
                "thought_tokens": max(int(usage.thought_tokens), 0),
                "tool_prompt_tokens": max(int(usage.tool_prompt_tokens), 0),
            }
        else:
            # Non-token spend, priced per unit from the catalog's
            # `unit_prices` table (exact (unit, provider, model) key, or
            # `unpriced`). These rates are published list prices, not
            # estimates — the "no estimates in the ledger" rule was
            # never meant to exclude them, and excluding them made the
            # cost of every ask that searched or reranked a silent
            # lower bound.
            usd_micro, jpy_milli, basis = price_units(
                rec.unit_kind, rec.provider, rec.model, rec.units
            )
            tokens = {}

        ctx = spend.current_context()
        if ctx is not None:
            # Both running totals. USD is what the credit budget is
            # checked against; the yen twin feeds the older
            # `AI_REQUEST_MAX_JPY_MILLI` ceiling, which is a separate,
            # env-driven control.
            ctx.cost_jpy_milli += jpy_milli
            ctx.cost_usd_micro += usd_micro

        if ctx is not None:
            open_if_pending(ctx)

        AiSpendEvent.objects.create(
            request_id=rec.request_id,
            run_id=rec.run_id or None,
            user_id=rec.user_id,
            team_id=rec.team_id or None,
            surface=rec.surface,
            purpose=rec.purpose,
            plan=rec.plan,
            effort=rec.effort,
            provider=rec.provider,
            model=rec.model,
            attempt_no=rec.attempt_no,
            unit_kind=rec.unit_kind,
            units=rec.units,
            billable_units=getattr(rec, "billable_units", 0),
            cost_usd_micro=usd_micro,
            cost_jpy_milli=jpy_milli,
            cost_basis=basis,
            rate_card_version=card.version if card else "",
            fx_jpy_per_usd=float(card.fx_jpy_per_usd) if card else 0.0,
            latency_ms=rec.latency_ms,
            error=(rec.error or "")[:200],
            **tokens,
        )
    except Exception:  # noqa: BLE001 — accounting must never break generation
        log.debug("Failed to record AI spend event", exc_info=True)


def _usd_micro_to_jpy_milli(usd_micro: int) -> int:
    """Derived yen, for the yen report only — never for a decision.

    The pinned rate off the rate card, or 0 when there is no card. A
    zero here loses a *display* figure and nothing else, which is the
    whole point of USD being authoritative: the numbers that matter do
    not pass through this function.
    """
    card = _rate_card()
    if card is None:
        return 0
    return int(round((usd_micro / 1_000_000.0) * float(card.fx_jpy_per_usd) * 1000))


def open_request(
    ctx: spend.SpendContext,
    *,
    quoted_max_usd_micro: int = 0,
    quoted_max_jpy_milli: int | None = None,
    started_at=None,
) -> None:
    """Write the request's rollup row at START, with its quote.

    The quote has to be written now: it is what we promised not to
    exceed, and after the fact there is no way to prove what it was.

    `quoted_max_jpy_milli` is derived from the USD quote when not given,
    so the yen column stays populated for the existing reporting without
    any caller having to think about currency.
    """
    if not _enabled():
        return
    try:
        from django.utils import timezone  # noqa: PLC0415

        from origin.search_engine.models import AiRequestCost  # noqa: PLC0415

        card = _rate_card()
        policy = _credit_policy()
        AiRequestCost.objects.update_or_create(
            request_id=ctx.request_id,
            defaults={
                "user_id": ctx.user_id,
                "team_id": ctx.team_id or None,
                "surface": ctx.surface,
                "plan": ctx.plan,
                "effort": ctx.effort,
                "quoted_max_usd_micro": quoted_max_usd_micro,
                "quoted_max_jpy_milli": (
                    quoted_max_jpy_milli
                    if quoted_max_jpy_milli is not None
                    else _usd_micro_to_jpy_milli(quoted_max_usd_micro)
                ),
                "credit_policy_version": policy.version if policy else "",
                "plan_entitlement_version": policy.entitlement_version if policy else "",
                "rate_card_version": card.version if card else "",
                "started_at": started_at or timezone.now(),
                # The shadow decision is part of the OPEN, not the
                # close: quote and balance are what stood BEFORE any
                # spend, unprovable after the fact — the same argument
                # as quoted_max_jpy_milli.
                **_shadow_decision(ctx),
            },
        )
    except Exception:  # noqa: BLE001
        log.debug("Failed to open AiRequestCost", exc_info=True)


def close_request(ctx: spend.SpendContext, *, result: str, settling: bool = False) -> None:
    """Roll this request's events up onto its row.

    Derived from the EVENTS, not from the in-memory running total, so
    the rollup and the ledger cannot disagree. `charged` is 0 unless the
    provider actually performed the work, and is capped at the quote —
    the two customer-protection rules that have to be structural rather
    than remembered. "Performed the work" rather than "succeeded"
    because a run the credit balance cut short really did spend the
    tokens (`RESULTS_WORK_PERFORMED`).

    Two layers land here, deliberately distinct:

      * `charged`/`absorbed` — the COST meter's view, against the yen
        quote (`AI_REQUEST_MAX_JPY_MILLI`). On a billable surface it is
        also held to what the credit ledger charges
        (`_chargeable_usd_micro`), so the two agree.
      * `eligible`/`shadow_credits` — the COMMERCIAL view (V2 layers
        3–4): what a customer could be asked to carry, derived by the
        pure functions in `credits.py` under `settings.CREDIT_POLICY`,
        whose two version ids are stamped alongside.

    This rollup is DERIVED and re-derivable (`--rebuild` recomputes it
    under the CURRENT policy). A posted credit charge is neither — it
    lives in its own append-only ledger, not here.
    """
    if not _enabled():
        return
    try:
        from django.db.models import Count, Sum  # noqa: PLC0415
        from django.utils import timezone  # noqa: PLC0415

        from origin.search_engine.models import AiRequestCost, AiSpendEvent  # noqa: PLC0415

        events = AiSpendEvent.objects.filter(request_id=ctx.request_id)
        agg = events.aggregate(n=Count("id"), jpy=Sum("cost_jpy_milli"), usd=Sum("cost_usd_micro"))
        computed_jpy = int(agg["jpy"] or 0)
        computed_usd = int(agg["usd"] or 0)
        has_unpriced = events.filter(cost_basis__in=("unpriced", "incomplete")).exists()

        row = AiRequestCost.objects.filter(request_id=ctx.request_id).first()
        quote_usd = int(row.quoted_max_usd_micro) if row else 0
        quote_jpy = int(row.quoted_max_jpy_milli) if row else 0

        # USD is the authoritative currency here; the yen figures below
        # are derived at the pinned rate purely so the pre-existing yen
        # reporting keeps working. Nothing decides anything from them.
        if result in AiRequestCost.RESULTS_WORK_PERFORMED:
            charged_usd = min(computed_usd, quote_usd) if quote_usd > 0 else computed_usd
            charged_jpy = min(computed_jpy, quote_jpy) if quote_jpy > 0 else computed_jpy
        else:
            charged_usd = charged_jpy = 0  # a failed request is never charged

        policy = _credit_policy()
        if policy is not None:
            eligible_usd = credits.eligible_usd_micro(
                result=result,
                surface=ctx.surface,
                computed_usd_micro=computed_usd,
                policy=policy,
            )
            shadow = credits.credits_milli(eligible_usd, policy)
            # Same slice expressed in yen, for the yen report only.
            eligible_jpy = _usd_micro_to_jpy_milli(eligible_usd)
        else:
            eligible_usd, eligible_jpy, shadow = 0, 0, 0

        # The quote above exists only where an env ceiling is set. The
        # per-request maximum of the credit rules holds either way, and
        # the record must not say more was charged than the ledger takes.
        limit_usd = _chargeable_usd_micro(
            ctx, result=result, eligible_usd=eligible_usd, settling=settling
        )
        if limit_usd is not None and charged_usd > limit_usd:
            charged_usd = limit_usd
            limit_jpy = _usd_micro_to_jpy_milli(limit_usd)
            if limit_jpy > 0:  # 0 = no rate card to derive yen from
                charged_jpy = min(charged_jpy, limit_jpy)

        # A later leg that is never billed does not undo what an earlier one was charged.
        if policy is not None and result not in policy.billable_results:
            paid_milli = _charged_milli(ctx)
            if paid_milli:
                charged_usd = min(computed_usd, _milli_to_usd_micro(paid_milli, policy))
                charged_jpy = min(computed_jpy, _usd_micro_to_jpy_milli(charged_usd))
                # The credit reports add up these two: they keep what was charged.
                shadow, eligible_usd = paid_milli, charged_usd
                eligible_jpy = _usd_micro_to_jpy_milli(charged_usd)

        AiRequestCost.objects.update_or_create(
            request_id=ctx.request_id,
            defaults={
                "run_id": ctx.run_id or None,
                "user_id": ctx.user_id,
                "team_id": ctx.team_id or None,
                "surface": ctx.surface,
                "plan": ctx.plan,
                "effort": ctx.effort,
                "result": result,
                "quoted_max_jpy_milli": quote_jpy,
                "quoted_max_usd_micro": quote_usd,
                "computed_jpy_milli": computed_jpy,
                "computed_usd_micro": computed_usd,
                "charged_jpy_milli": charged_jpy,
                "charged_usd_micro": charged_usd,
                "absorbed_jpy_milli": max(computed_jpy - charged_jpy, 0),
                "absorbed_usd_micro": max(computed_usd - charged_usd, 0),
                "eligible_jpy_milli": eligible_jpy,
                "eligible_usd_micro": eligible_usd,
                "shadow_credits_milli": shadow,
                "credit_policy_version": policy.version if policy else "",
                "plan_entitlement_version": policy.entitlement_version if policy else "",
                "call_count": int(agg["n"] or 0),
                "has_unpriced": has_unpriced,
                "started_at": (row.started_at if row else timezone.now()),
                "finished_at": timezone.now(),
            },
        )
    except Exception:  # noqa: BLE001
        log.debug("Failed to close AiRequestCost", exc_info=True)


def _charged_milli(ctx: spend.SpendContext) -> int | None:
    """What the ledger already holds for this request; None = no charge, or never billed."""
    policy = _credit_policy()
    if policy is None or ctx.surface not in policy.billable_surfaces:
        return None
    from origin.search_engine import credit_ledger  # noqa: PLC0415

    return credit_ledger.charged_milli(ctx.request_id)


def _milli_to_usd_micro(milli: int, policy) -> int:
    return int(round(milli * policy.credit_usd * 1_000))


def _chargeable_usd_micro(
    ctx: spend.SpendContext, *, result: str, eligible_usd: int, settling: bool
) -> int | None:
    """The most the credit rules let this request's row call "charged"; None = they set no limit.

    None for a surface or result that is never billed: the cost meter's `charged` then means what
    it did before. Otherwise the capped `eligible_usd`. When no charge follows this close
    (`--rebuild`, credits off), also no more than the ledger already holds for the request.
    """
    policy = _credit_policy()
    if policy is None or ctx.surface not in policy.billable_surfaces:
        return None
    if result not in policy.billable_results:
        return None
    if settling and _shadow_enabled():
        return eligible_usd  # the ledger is brought up to it right after

    posted = _charged_milli(ctx)
    # A milli-credit is coarser than a micro-USD: only a real difference lowers the figure.
    if posted is None or credits.credits_milli(eligible_usd, policy) <= posted:
        return eligible_usd
    return _milli_to_usd_micro(posted, policy)


#: `SpendContext.extra` key of a rollup row that is written only if something is spent.
PENDING_OPEN = "pending_open"


def open_if_pending(ctx: spend.SpendContext) -> None:
    """Write a deferred rollup row, once, before the request's first spend event.

    The lock is for a request whose worker threads share the context.
    """
    pending = ctx.extra.get(PENDING_OPEN)
    if pending is None:
        return
    lock, open_row = pending
    with lock:
        if PENDING_OPEN in ctx.extra:
            open_row()
            del ctx.extra[PENDING_OPEN]


def may_open_late(surface: str) -> bool:
    """A billable surface records its quote against the balance at the start, so it never waits."""
    policy = _credit_policy()
    return policy is not None and surface not in policy.billable_surfaces


def install() -> None:
    """Wire this recorder into the neutral seam. Called from apps.ready()."""
    spend.set_recorder(record)
