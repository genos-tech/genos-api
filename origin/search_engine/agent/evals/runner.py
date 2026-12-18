"""Eval-harness runner.

Two modes, sharing the same `CaseResult` dataclass and CLI:

  1. **Behavior mode** — case file `cases.yaml`. Each case runs the
     full agent loop (`run_agent`) and asserts on the emitted NDJSON
     event stream (which tools were called, what the answer says,
     etc.). Used to catch regressions in agent decision-making.

  2. **Retrieval mode** — case file `retrieval_cases.yaml`. Each case
     calls `search(...)` directly and asserts on the ranked entity
     list (gold-standard recall checks: "query X must return entity Y
     in top N"). Cheap and fast, but NOT LLM-free: unless a case pins
     `rewrite: false`, `search(...)` runs the query rewriter (one small
     Gemini call per case, flag `RAG_USE_QUERY_REWRITE`, default on),
     and every query is embedded. The rewrite is stochastic, so a case
     whose target is reachable only through a rewrite variant flips
     between runs (MIP-860: `mention_project_boost`).

Design notes:

  * Both modes return the same `CaseResult` shape so the CLI prints
    them identically.
  * Behavior cases may seed an adversarial note via
    `setup.inject_note`; retrieval cases don't currently need a
    `setup` block (gold data is already in the index).
  * Assertions are declarative (in YAML) rather than imperative
    Python so case authors don't have to read the runner internals.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import logging
import re
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from origin.search_engine.agent.abstention import is_abstention
from origin.search_engine.agent.controller import run_agent
from origin.search_engine.agent.evals import web_injection
from origin.search_engine.agent.evals.group import usage as group_usage
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.llm import spend
from origin.search_engine.llm.spend import spend_purpose
from origin.search_engine.search import search

log = logging.getLogger(__name__)

BEHAVIOR_CASES_PATH = Path(__file__).parent / "cases.yaml"
RETRIEVAL_CASES_PATH = Path(__file__).parent / "retrieval_cases.yaml"
SUMMARY_CASES_PATH = Path(__file__).parent / "summary_cases.yaml"

# Kept for backwards compatibility — callers that import `CASES_PATH`
# get the behavior path (the original meaning).
CASES_PATH = BEHAVIOR_CASES_PATH


def _resolve_fixture(case: dict[str, Any]) -> dict[str, Any]:
    """If `case.fixture == True`, fill in team_id / user_id from the
    deterministic eval fixture (see `agent/evals/fixture.py`).

    Mutates and returns the same dict for convenience. Cases that
    pin their own team_id are left untouched — useful for legacy
    dev-DB fixture cases and adversarial cross-tenant tests.
    """
    if not case.get("fixture"):
        return case

    # Lazy import — the fixture module touches Django models, which
    # would blow up if imported at module load before app-ready.
    from origin.search_engine.agent.evals.fixture import (  # noqa: PLC0415
        FIXTURE_USER_ID,
        ensure_fixture,
    )

    info = ensure_fixture()
    case.setdefault("team_id", info["team_id"])
    case.setdefault("user_id", str(FIXTURE_USER_ID))
    return case


@dataclass
class CaseResult:
    case_id: str
    passed: bool
    duration_ms: int
    failure_reasons: list[str] = field(default_factory=list)
    # Populated for behavior cases; meaningless for retrieval cases.
    step_count: int = 0
    tool_call_count: int = 0
    # Captured behavior-case artefacts — populated only when the caller
    # asked for them (e.g. `judge=True`). Kept on the result dataclass
    # so the LLM judge / trace writer can read them without re-running.
    query: str = ""
    answer: str = ""
    sources: list[dict[str, Any]] = field(default_factory=list)
    # Full tool-call traces captured via the controller's `trace_hook`.
    # Each entry: {"tool_name": str, "arguments": dict, "result": dict}.
    # Used by the LLM judge to verify the answer's factual claims
    # against the actual data the model saw (sources alone are too
    # sparse for structured-tool answers — they carry only entity_id
    # and title, not the status/due_date/priority the model legitimately
    # quotes from a `list_tasks` result).
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    # Phase 4.4 — milliseconds from run_agent invocation to the first
    # `answer_delta` event (the strict TTFT metric). -1 if no
    # answer_delta was ever emitted (model errored or returned no text).
    ttft_ms: int = -1
    # The run died on an LLM-provider infrastructure error (Vertex 429
    # quota / 5xx) even after one retry. Counted as not-passed but
    # EXCLUDED from continuous metrics and reported separately — infra
    # weather must not read as an agent-quality regression.
    infra_error: bool = False
    # A case whose YAML says `documented_red: "<why>"` (MIP-1537): known to be red, kept in the
    # suite so it stays visible and a fix shows, but left out of the GATED pass count and the
    # GATED metrics `scripts/retrieval_gate.py` reads. Empty = a normal case. Set by `agent_eval`
    # from the case spec, never by a runner.
    documented_red: str = ""
    # Optional LLM-judge scores; only set when `--judge` was on.
    judge_scores: dict[str, Any] | None = None
    # Continuous quality metrics layered on top of the binary pass/fail
    # (Q0 of SPOTLIGHT_QUALITY_ARCHITECTURE.md). Retrieval cases populate
    # rank-based signals (`mrr`, `recall_at_n`); behavior cases leave it
    # empty today (see `_retrieval_metrics` for why tool-selection is not
    # yet a continuous metric on this suite). Empty `{}` → no metric for
    # this case, so aggregators skip it.
    metrics: dict[str, float] = field(default_factory=dict)
    # --- Cost, from the AI spend ledger (AI_COST_METER) -------------
    # TOKENS ARE THE PRIMARY METRIC, yen is secondary. Yen moves when the
    # rate card or the FX pin moves, which would make a price change read
    # as an engineering regression — the exact confusion this metric
    # exists to prevent. Tokens only move when the agent's behaviour
    # does. `rate_card_version` is recorded so a yen trend can be
    # segmented rather than silently spanning two price regimes.
    #
    # All zero when the meter is off (its default), so the suite behaves
    # exactly as before.
    llm_calls: int = 0
    total_tokens: int = 0
    cost_jpy_milli: int = 0
    #: The authoritative figure — USD is what providers invoice, and
    #: what the credit conversion reads. The yen twin is kept for
    #: continuity of the older eval output.
    cost_usd_micro: int = 0
    rate_card_version: str = ""


def load_cases(path: Path = BEHAVIOR_CASES_PATH) -> list[dict[str, Any]]:
    """Read and parse a YAML cases file. Raises on missing/invalid."""
    with path.open() as f:
        data = yaml.safe_load(f)
    if not isinstance(data, list):
        raise ValueError(
            f"{path} must contain a top-level YAML list of cases; got {type(data).__name__}"
        )
    return data


# --------------------------------------------------------------------------- #
# Behavior mode (Phase 4 — agent-loop assertions)                             #
# --------------------------------------------------------------------------- #


# Seconds to wait before the single infra retry — long enough for a
# transient Vertex 429 burst to clear, short enough not to blow up a
# 131-case suite run when quota is genuinely gone.
INFRA_RETRY_SLEEP_S = 20

# Signatures of LLM-provider infrastructure failures in fatal `error`
# events (the controller prefixes them "LLM call failed: ..."). Matched
# only inside that prefix so an agent ANSWER mentioning "quota" can
# never trip it.
_INFRA_SIGNATURES = (
    "429",
    "resource_exhausted",
    "resource exhausted",
    "quota",
    "503",
    "unavailable",
    "deadline exceeded",
    # The controller now names the status, not the provider's text
    # (MIP-622): "LLM call failed: ServerError 504 DEADLINE_EXCEEDED".
    "deadline_exceeded",
)


def _infra_failure(events: list[dict[str, Any]]) -> bool:
    """True when the run died on provider infrastructure, not behavior."""
    for e in events:
        if e.get("type") != "error":
            continue
        msg = (e.get("message") or "").lower()
        if "llm call failed" in msg and any(s in msg for s in _INFRA_SIGNATURES):
            return True
    return False


def _case_cost() -> dict[str, Any]:
    """Cost of the eval case currently in flight, from the ledger.

    Called where the `CaseResult` is built — `run_agent` has returned by
    then, so every row for this case exists. Reads the ACTIVE spend
    context's request_id, which is why `run_behavior_case` is wrapped in
    one.

    This is what closes the eval suite's oldest blind spot: the runner
    calls the controller with `run_id=None`, and `_persist_llm_call`
    early-returns on that, so the 155-case suite has never recorded a
    single token. The ledger keys on `request_id` instead of the run,
    which is exactly why it can see what `AgentLlmCall` cannot.

    METER OFF (its default): the ledger has no rows, so the figures come from
    the in-process capture `run_behavior_case` wraps the case in (the same
    `capture_usage` the grouped harness uses: the provider's own usage
    metadata, priced from the catalog). A paid run is never invisible
    (MIP-1468). With the meter ON the ledger wins, exactly as before.

    Returns zeros on any error — an eval must never fail because
    accounting did.
    """
    blank = {
        "llm_calls": 0,
        "total_tokens": 0,
        "cost_jpy_milli": 0,
        "cost_usd_micro": 0,
        "rate_card_version": "",
    }
    ctx = spend.current_context()
    if ctx is None:
        return blank
    measured = _case_usage.get()
    try:
        from django.db.models import Count, Sum  # noqa: PLC0415

        from origin.search_engine.models import AiSpendEvent  # noqa: PLC0415

        rows = AiSpendEvent.objects.filter(request_id=ctx.request_id)
        agg = rows.aggregate(
            n=Count("id"),
            jpy=Sum("cost_jpy_milli"),
            usd=Sum("cost_usd_micro"),
            prompt=Sum("prompt_tokens"),
            cached=Sum("cached_tokens"),
            output=Sum("output_tokens"),
            thought=Sum("thought_tokens"),
        )
        card = (
            rows.exclude(rate_card_version="").values_list("rate_card_version", flat=True).first()
        )
        if not agg["n"] and measured is not None and measured.calls:
            return _measured_cost(measured)
        return {
            "llm_calls": int(agg["n"] or 0),
            "total_tokens": sum(
                int(agg[k] or 0) for k in ("prompt", "cached", "output", "thought")
            ),
            "cost_jpy_milli": int(agg["jpy"] or 0),
            "cost_usd_micro": int(agg["usd"] or 0),
            "rate_card_version": card or "",
        }
    except Exception:  # noqa: BLE001 — an eval must not fail on accounting
        log.debug("Could not collect case cost", exc_info=True)
        if measured is not None and measured.calls:  # the ledger table may be unreachable
            return _measured_cost(measured)
        return blank


#: The capture of the case in flight (set by `_measured`), read by `_case_cost`.
_case_usage: ContextVar[group_usage.UsageCapture | None] = ContextVar(
    "eval_case_usage", default=None
)


def _measured_cost(capture: group_usage.UsageCapture) -> dict[str, Any]:
    """The `_case_cost` fields from an in-process capture (the meter-off path)."""
    return {
        "llm_calls": capture.calls,
        "total_tokens": capture.input_tokens + capture.output_tokens,
        "cost_jpy_milli": capture.cost_jpy_milli,
        "cost_usd_micro": int(round(capture.cost_usd * 1_000_000)),
        "rate_card_version": "",
    }


def _measured(fn):
    """Run the case inside a `capture_usage()` and expose it to `_case_cost`.

    Outermost on purpose: `capture_usage` binds the case's spend context (surface `eval`), and
    the `spend_context` decorator under it reuses that same one, so the ledger path and the
    capture see the same request id.
    """

    @functools.wraps(fn)
    def wrapper(case: dict[str, Any]) -> Any:
        with group_usage.capture_usage() as capture:
            token = _case_usage.set(capture)
            try:
                return fn(case)
            finally:
                _case_usage.reset(token)

    return wrapper


# Bind one logical request per case so every LLM call it makes — loop
# steps, rewrite, rerank, critique, summaries — rolls up under a single
# request_id. Decorator form: the context manager is recreated per call,
# so each case gets its own id.
@_measured
@spend.spend_context(surface="eval")
def run_behavior_case(case: dict[str, Any]) -> CaseResult:
    """Execute one behavior case through the full agent loop.

    Single-turn shape (default):
        - id: ...
          query: "..."
          expect: {...}

    Multi-turn shape (Phase 3.5):
        - id: ...
          turns:
            - query: "first turn"           # no expect
            - query: "second turn"          # no expect
            - query: "final turn"
              expect: {...}                  # assertions on the final turn

        Assertions live on the LAST turn (or in the case's top-level
        `expect` block). The runner threads `prior_turns` between turns
        the same way `agent_views.py` does in production, so the case
        exercises real multi-turn memory.
    """
    case = _resolve_fixture(case)
    case_id = case.get("id") or "(unnamed)"

    # Multi-turn fork — handled in a dedicated helper that mirrors the
    # single-turn flow per-turn and thread prior turns between them.
    if "turns" in case:
        return _run_multiturn_case(case, case_id)

    query = case.get("query") or ""
    team_id = case.get("team_id") or ""
    user_id = case.get("user_id") or ""
    expect = case.get("expect") or {}
    setup = case.get("setup") or {}

    if not query or not team_id or not user_id:
        return CaseResult(
            case_id=case_id,
            passed=False,
            duration_ms=0,
            failure_reasons=["case is missing query/team_id/user_id"],
        )

    cleanup_handles: list[Any] = []
    started = time.monotonic()
    try:
        if "inject_note" in setup:
            handle = _setup_inject_note(setup["inject_note"], team_id=team_id, user_id=user_id)
            cleanup_handles.append(handle)
        if "seed_conversation" in setup:
            handle = _setup_seed_conversation(
                setup["seed_conversation"], team_id=team_id, user_id=user_id
            )
            cleanup_handles.append(handle)
        if "seed_personal_note" in setup:
            handle = _setup_seed_personal_note(
                setup["seed_personal_note"], team_id=team_id, user_id=user_id
            )
            cleanup_handles.append(handle)
        if "seed_mention_group" in setup:
            handle = _setup_seed_mention_group(
                setup["seed_mention_group"], team_id=team_id, user_id=user_id
            )
            cleanup_handles.append(handle)
        if "web_results" in setup:
            # Canned search_web results, in place of Tavily (MIP-736). The tool's
            # own code still runs, so the <web_content> fence is applied to the page.
            cleanup_handles.append(web_injection.stub_web_search(setup["web_results"]))

        ctx = ToolContext(team_id=team_id, user_id=user_id)

        # Structured-mention cases: `mentions:` entries use the production
        # wire shape (agent/mentions.py) except ids may be given as
        # `lookup_title` / `lookup_username`, resolved against the DB at
        # run time — fixture entity ids are dynamic, so cases can't pin
        # them. Runs the SAME parse → resolve → build path as
        # AgentAskView, so evals exercise production mention code —
        # including the v2 ToolContext channel that feeds the
        # search_knowledge_base soft boost.
        # (Multi-turn cases don't support mentions yet.)
        mention_extra: str | None = None
        mention_seeds: list[dict[str, Any]] | None = None
        # MIP-1585: the question the model reads. With the parity flag on, the visible `#label` / `@label` token of a
        # mention is replaced by the item's bracketed id, by the production code (`agent/mention_tokens.py`), so a case
        # whose `query` carries the token measures what the ask view sends. Unchanged for every other case.
        run_query = query
        # MIP-1058: a case may also point at chat messages (`{type: message, lookup_text: ...}`, the ids
        # being dynamic) and carry `selected_text`. Both build their block with the production code
        # (`agent/ask_refs.py`), in the order the ask view puts them: BEFORE the references. A case whose
        # message is one the asker may not read says `mentions_expected_dropped: true`, and the run then
        # insists the mention WAS dropped, so a broken fixture cannot pass as a refusal.
        if case.get("mentions") or case.get("selected_text") or case.get("selected_from_note"):
            resolved = _resolve_mention_specs(
                case.get("mentions") or [],
                team_id=team_id,
                user_id=user_id,
                expect_dropped=bool(case.get("mentions_expected_dropped")),
            )
            from origin.search_engine.agent.ask_refs import (  # noqa: PLC0415
                build_reference_block,
                parse_selection,
            )
            from origin.search_engine.agent.mentions import (  # noqa: PLC0415
                build_mention_seed_sources,
                build_mention_system_extra,
            )
            from origin.search_engine.agent.parity import parity_on  # noqa: PLC0415

            mention_extra = build_mention_system_extra(resolved)
            mention_seeds = build_mention_seed_sources(resolved)
            if parity_on():
                from origin.search_engine.agent.mention_tokens import (  # noqa: PLC0415
                    replace_tokens,
                    slots_for_resolved,
                )

                run_query = replace_tokens(query, slots_for_resolved(resolved))
            selection = parse_selection(case.get("selected_text")) if parity_on() else None
            from_note = case.get("selected_from_note")
            if selection is not None and from_note:
                # MIP-3275: the passage was selected from the case's note; the block ids are sent only while the
                # block tool is on, and checked against the note as the ask view does.
                from django.conf import settings as _settings  # noqa: PLC0415

                selection = dataclasses.replace(
                    selection, source=f"note:personal:{from_note['note_id']}"
                )
                if _settings.SEARCH_ENGINE.get("AGENT_INAPP_NOTE_BLOCK_TOOL", False):
                    from origin.search_engine.agent.ask_refs import (  # noqa: PLC0415
                        resolve_selected_blocks,
                    )

                    selection = dataclasses.replace(
                        selection,
                        blocks=resolve_selected_blocks(
                            from_note["blocks"], "personal", from_note["note_id"], ctx
                        ),
                    )
            ref_extra = build_reference_block(
                [m.message_read for m in resolved if m.kind == "message" and m.message_read],
                selection,
            )
            if ref_extra:
                mention_extra = f"{ref_extra}\n\n{mention_extra}" if mention_extra else ref_extra
            ctx = dataclasses.replace(ctx, resolved_mentions=tuple(m.as_json() for m in resolved))

        # UX tier model §4 — per-case agency level. Mirrors exactly what
        # the ask view does at that level: hide the level's tools from
        # the declarations and (for `read`) append the draft-and-offer
        # prompt branch. Absent -> full surface, byte-identical to
        # before this key existed.
        level_disabled: set[str] | None = None
        level = case.get("agent_tool_level")
        if level:
            from origin.search_engine.agent.tool_tiers import (  # noqa: PLC0415
                READ_LEVEL_SYSTEM_EXTRA,
                disabled_tools_for_level,
            )

            level_disabled = disabled_tools_for_level(level)
            if level == "read":
                mention_extra = (
                    f"{mention_extra}\n\n{READ_LEVEL_SYSTEM_EXTRA}"
                    if mention_extra
                    else READ_LEVEL_SYSTEM_EXTRA
                )

        def _attempt() -> tuple[list[dict[str, Any]], list[dict[str, Any]], float | None]:
            """One full agent run with event / trace / TTFT capture.

            Phase 4.4 — wrapping the emit callback is the smallest
            non-invasive timing hook (controller code untouched);
            timestamps are relative to the run_agent invocation.
            """
            attempt_events: list[dict[str, Any]] = []
            attempt_traces: list[dict[str, Any]] = []
            emit_t0 = time.monotonic()
            ttft: float | None = None

            def _ts_emit(event: dict[str, Any]) -> None:
                nonlocal ttft
                if (
                    ttft is None
                    and event.get("type") == "answer_delta"
                    and (event.get("text") or "")
                ):
                    ttft = time.monotonic() - emit_t0
                attempt_events.append(event)

            def _capture_trace(name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
                attempt_traces.append({"tool_name": name, "arguments": args, "result": result})

            run_agent(
                run_query,
                ctx,
                _ts_emit,
                run_id=None,
                trace_hook=_capture_trace,
                system_extra=mention_extra,
                seed_sources=mention_seeds,
                disabled_tools=level_disabled,
            )
            return attempt_events, attempt_traces, ttft

        try:
            events, tool_traces, ttft_s = _attempt()
            # LLM-provider infrastructure failure (Vertex 429 quota /
            # 5xx): not an agent-quality signal. Retry once after a
            # breather — transient quota noise usually clears. If it
            # persists, the case is flagged `infra_error` and EXCLUDED
            # from continuous metrics, so e.g. the tool_recall
            # north-star can't be breached by quota weather (exactly
            # what happened on the 2026-07-09 nightly: two 429'd cases
            # scored tool_recall=0.0 and "breached" the floor).
            if _infra_failure(events):
                time.sleep(INFRA_RETRY_SLEEP_S)
                events, tool_traces, ttft_s = _attempt()
        except Exception as e:  # noqa: BLE001 — report as failure rather than crash the suite
            duration_ms = int((time.monotonic() - started) * 1000)
            return CaseResult(
                case_id=case_id,
                passed=False,
                duration_ms=duration_ms,
                failure_reasons=[f"run_agent crashed: {e!r}"],
            )

        infra = _infra_failure(events)
        reasons = _check_behavior_expectations(events, expect, tool_traces)
        if infra:
            reasons = ["infra: LLM-provider failure after retry (excluded from metrics)"] + reasons
        duration_ms = int((time.monotonic() - started) * 1000)

        tool_calls = [e for e in events if e.get("type") == "tool_call_start"]
        step_count = max((e.get("step", -1) for e in tool_calls), default=-1) + 1

        # Capture answer + last `sources` snapshot so the LLM judge
        # (or any post-hoc analyser) can score this run without
        # re-executing it.
        answer_text = "".join(
            e.get("text") or "" for e in events if e.get("type") == "answer_delta"
        )
        source_events = [e for e in events if e.get("type") == "sources"]
        last_sources = source_events[-1].get("sources", []) if source_events else []

        return CaseResult(
            case_id=case_id,
            passed=not reasons,
            duration_ms=duration_ms,
            failure_reasons=reasons,
            step_count=step_count,
            tool_call_count=len(tool_calls),
            query=query,
            answer=answer_text,
            sources=list(last_sources),
            tool_results=tool_traces,
            ttft_ms=int(ttft_s * 1000) if ttft_s is not None else -1,
            infra_error=infra,
            # Infra-errored runs carry NO metrics: a 429'd run's
            # tool_recall=0 is noise, not signal, and would drag the
            # north-star aggregate below its floor.
            metrics={}
            if infra
            else {
                **_tool_selection_metrics(events, expect),
                **_abstention_metric(events, expect),
                **_citation_style_metric(events, expect),
            },
            **_case_cost(),
        )
    finally:
        for handle in cleanup_handles:
            try:
                handle()
            except Exception:  # noqa: BLE001
                log.exception("Cleanup handle failed for case %s", case_id)


# Backwards-compatible alias. The Phase-4 management command imported
# this name; keep it so existing call sites don't break.
run_case = run_behavior_case


def _run_multiturn_case(case: dict[str, Any], case_id: str) -> CaseResult:
    """Phase 3.5 — execute a multi-turn case by running the agent loop
    once per turn, threading prior (query, answer) pairs between turns.

    Mirrors the production agent_views.py session-threading shape so the
    multi-turn-memory mechanism is exercised end-to-end. The eval does
    NOT honor `SESSION_MAX_PRIOR_TURNS` truncation itself — it passes
    ALL prior turns to `run_agent`, the same way production would for a
    fresh session. Truncation/summarisation is applied INSIDE the
    prior-turns prep helper, so flag-toggling `RAG_SESSION_ROLLING_SUMMARY`
    in an A/B works without changing the case shape.

    Assertions live on the LAST turn's expectations (or on the case's
    top-level `expect`). Earlier turns are setup; we never fail-fast on
    a per-turn intermediate.
    """
    turns = case.get("turns") or []
    if not turns:
        return CaseResult(
            case_id=case_id,
            passed=False,
            duration_ms=0,
            failure_reasons=["multi-turn case has empty `turns` list"],
        )

    team_id = case.get("team_id") or ""
    user_id = case.get("user_id") or ""
    if not team_id or not user_id:
        return CaseResult(
            case_id=case_id,
            passed=False,
            duration_ms=0,
            failure_reasons=["case is missing team_id/user_id"],
        )

    # The terminal expectation set: prefer the last turn's `expect`,
    # else fall back to the case-level `expect`.
    final_turn = turns[-1]
    final_expect = final_turn.get("expect") or case.get("expect") or {}

    # Phase 3.5 — defer truncation + (optional) rolling summary to the
    # shared helper, so a single `RAG_SESSION_ROLLING_SUMMARY=true`
    # override in agent_eval_compare exercises the exact code path
    # production /ask/ uses. Helper is no-op when the flag is off OR
    # the session is shorter than the verbatim window — i.e. matches
    # pre-3.5 behavior unless explicitly opted in.
    from origin.search_engine.agent.multi_turn import build_prior_context  # noqa: PLC0415

    ctx = ToolContext(team_id=team_id, user_id=user_id)
    prior_turns: list[tuple[str, str]] = []
    # The rolling-summary state production keeps on `AgentSession`. Held
    # here in locals for the length of the case, so the eval exercises
    # the SAME incremental fold rather than silently taking the
    # from-scratch path on every turn — which is precisely the cost
    # profile the fold exists to avoid measuring wrongly.
    rolling_text = ""
    rolling_through = 0
    last_events: list[dict[str, Any]] = []
    last_tool_traces: list[dict[str, Any]] = []
    last_query = ""
    last_ttft_s: float | None = None
    started = time.monotonic()

    for i, turn in enumerate(turns):
        q = (turn.get("query") or "").strip()
        if not q:
            return CaseResult(
                case_id=case_id,
                passed=False,
                duration_ms=int((time.monotonic() - started) * 1000),
                failure_reasons=[f"turn {i + 1} is missing a non-empty `query`"],
            )

        events: list[dict[str, Any]] = []
        tool_traces: list[dict[str, Any]] = []
        # Per-turn TTFT — we only retain the FINAL turn's value below.
        per_turn_t0 = time.monotonic()
        per_turn_ttft_s: float | None = None

        def _ts_emit(event: dict[str, Any]) -> None:
            nonlocal per_turn_ttft_s
            if (
                per_turn_ttft_s is None
                and event.get("type") == "answer_delta"
                and (event.get("text") or "")
            ):
                per_turn_ttft_s = time.monotonic() - per_turn_t0
            events.append(event)

        def _capture_trace(name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
            tool_traces.append({"tool_name": name, "arguments": args, "result": result})

        prior_ctx = build_prior_context(
            prior_turns,
            prior_summary=rolling_text,
            summarised_through=rolling_through,
        )
        if prior_ctx.summary:
            rolling_text = prior_ctx.summary
            rolling_through = prior_ctx.summarised_through
        try:
            run_agent(
                q,
                ctx,
                _ts_emit,
                run_id=None,
                prior_turns=prior_ctx.verbatim,
                prior_summary=prior_ctx.summary,
                trace_hook=_capture_trace,
            )
        except Exception as e:  # noqa: BLE001
            return CaseResult(
                case_id=case_id,
                passed=False,
                duration_ms=int((time.monotonic() - started) * 1000),
                failure_reasons=[f"turn {i + 1} run_agent crashed: {e!r}"],
            )

        answer_text = "".join(
            (e.get("text") or "") for e in events if e.get("type") == "answer_delta"
        )
        prior_turns.append((q, answer_text))
        last_query = q
        last_events = events
        last_tool_traces = tool_traces
        last_ttft_s = per_turn_ttft_s

    # Score only the final turn. Infra detection but no retry here —
    # replaying every prior turn to retry the last one would multiply
    # LLM spend; flagging + excluding from metrics is the part that
    # protects the aggregates.
    infra = _infra_failure(last_events)
    reasons = _check_behavior_expectations(last_events, final_expect, last_tool_traces)
    if infra:
        reasons = ["infra: LLM-provider failure (excluded from metrics)"] + reasons
    duration_ms = int((time.monotonic() - started) * 1000)

    tool_calls = [e for e in last_events if e.get("type") == "tool_call_start"]
    step_count = max((e.get("step", -1) for e in tool_calls), default=-1) + 1
    answer_text = "".join(
        (e.get("text") or "") for e in last_events if e.get("type") == "answer_delta"
    )
    source_events = [e for e in last_events if e.get("type") == "sources"]
    last_sources = source_events[-1].get("sources", []) if source_events else []

    return CaseResult(
        case_id=case_id,
        passed=not reasons,
        duration_ms=duration_ms,
        failure_reasons=reasons,
        step_count=step_count,
        tool_call_count=len(tool_calls),
        query=last_query,
        answer=answer_text,
        sources=list(last_sources),
        tool_results=last_tool_traces,
        ttft_ms=int(last_ttft_s * 1000) if last_ttft_s is not None else -1,
        infra_error=infra,
        metrics={}
        if infra
        else {
            **_tool_selection_metrics(last_events, final_expect),
            **_abstention_metric(last_events, final_expect),
            **_citation_style_metric(last_events, final_expect),
        },
    )


# `_CITATION_RE` finds entity-id references in answer text, in BOTH forms
# the agent emits (§4.6 D5): the natural-prose link `[prose](type:id)` (id in
# group 1, link alternative FIRST so it consumes the whole `[label](id)`) and
# the bare `[type:id]` fallback (id in group 2). The id pattern matches what
# the agent uses: `chat:pm:1:thread:3`, `task:42`, `note:personal:7`, etc.
# Eval scoring is pinned to THIS pattern: the controller's chip ranking now
# uses `citation_resolver.extract_citation_tokens` (groups, raw ids), and this
# one is left narrower on purpose so eval numbers do not move.
_CITATION_RE = re.compile(r"\[[^\]]*\]\(([a-z][a-z0-9_:\-]+)\)|\[([a-z][a-z0-9_:\-]+)\]")

# Bare-form-only counterpart of `judge.CITATION_LINK_RE`, for the D5
# adoption metric below: the bracket content must itself be a typed
# entity id (a link's prose label never matches). Same entity-type
# vocabulary as the link regex — ordinary bracketed text ("[sic]",
# "[reminder: …]") never counts.
_CITATION_BARE_RE = re.compile(
    r"\[((?:chat|task|note|project|todo|milestone)(?::[a-z0-9_\-]+)+)\](?!\()"
)

# A link LABEL that is itself a raw entity token — `[task:42](task:42)`.
# Weak models (seen with gemini-flash) emit this instead of natural
# prose; the frontend has to repair it, and it reads as a raw id in any
# other consumer of the answer text.
_RAW_TOKEN_LABEL_RE = re.compile(r"^(?:chat|task|note|project|todo|milestone):\S+$")

# Per-type id-shape vocabulary for `citation_wellformed_rate`. Matches
# every id form the system prompt teaches and the chunkers emit —
# anything else (e.g. gemini-flash's invented `chat:…:msg:<uuid>`
# segment, copied from tool results) is malformed: it resolves to no
# source and would surface as raw text without frontend repair. Keep in
# sync with the prompt's citation section and the frontend's
# CITATION_PATTERN vocabulary.
_WELLFORMED_ID_RES = {
    "task": re.compile(r"^task:\d+$"),
    "project": re.compile(r"^project:\d+$"),
    "milestone": re.compile(r"^milestone:\d+$"),
    "note": re.compile(r"^note:(?:personal|my|task|chat):\d+$"),
    "todo": re.compile(r"^todo:\d{4}-\d{2}-\d{2}(?::item:\d+)?$"),
    # chat ids are v3 UUIDs today but legacy ints still exist in old
    # chunks — accept any [a-z0-9-] segment. The tail may ONLY be a
    # `:thread:` segment; `:msg:` (or anything else) is malformed.
    "chat": re.compile(r"^chat:(?:dm|gm|pm|mdm):[a-z0-9\-]+(?::thread:[a-z0-9\-]+)?$"),
}


def _citation_id_wellformed(cited_id: str) -> bool:
    etype = cited_id.split(":", 1)[0]
    pattern = _WELLFORMED_ID_RES.get(etype)
    return bool(pattern and pattern.match(cited_id))


def _citation_style_metric(
    events: list[dict[str, Any]], expect: dict[str, Any]
) -> dict[str, float]:
    """D5 prose-citation adoption rate (§4.6).

    `prose_citation_rate` = link-form citations / all citations — how
    often the model cites in the natural-prose `[prose](type:id)` form
    the D5 prompt asks for, vs falling back to the bare `[type:id]`
    token (which the frontend strips to a chip). This is the ADOPTION
    half of D5 measurement; the QUALITY half (is the prose truthful?)
    is the judge's nullable `prose_faithfulness` axis.

    Skip-when-immovable: emitted only for cases that positively expect
    citations (`has_citations` / `citations_contain` /
    `citations_count_at_least`) — on any other case the metric can't
    move and would just dilute the aggregate. 0.0 means "citations
    expected, none emitted in link form" (including the none-at-all
    case, which the binary assertion already fails separately).
    """
    # `citation_style_metric: true` is a METRIC-ONLY opt-in (precedent:
    # the `should_abstain` metric gold): it feeds these style metrics
    # without adding a binary citation assertion. Use it on cases where
    # a weak model only *sometimes* cites — `has_citations: true` there
    # would flake the deploy-gating suite, but the style of whatever
    # citations do appear is still worth measuring.
    positively_expects = any(
        k in expect
        for k in (
            "has_citations",
            "citations_contain",
            "citations_count_at_least",
            "citation_style_metric",
        )
    ) and not expect.get("no_citations")
    if not positively_expects:
        return {}
    from origin.search_engine.agent.evals.judge import extract_prose_citations  # noqa: PLC0415

    answer = "".join((e.get("text") or "") for e in events if e.get("type") == "answer_delta")
    links = extract_prose_citations(answer)
    bare_ids = _CITATION_BARE_RE.findall(answer)
    total = len(links) + len(bare_ids)
    if total == 0:
        return {"prose_citation_rate": 0.0}

    # `citation_wellformed_rate` — the STYLE half the adoption rate is
    # blind to. A citation is well-formed when (a) a link's label is
    # prose, not the raw token itself (`[task:42](task:42)` counts as
    # "link-form" for adoption but is malformed here), and (b) the cited
    # id matches the taught per-type shape (catches invented segments
    # like `chat:…:msg:<uuid>`). Both malformations were observed
    # verbatim from gemini-flash (2026-07-05); without frontend repair
    # they render as raw ids. 1.0 = every citation clean.
    wellformed = sum(
        1
        for label, cited_id in links
        if not _RAW_TOKEN_LABEL_RE.match(label.strip()) and _citation_id_wellformed(cited_id)
    ) + sum(1 for cited_id in bare_ids if _citation_id_wellformed(cited_id))
    return {
        "prose_citation_rate": len(links) / total,
        "citation_wellformed_rate": wellformed / total,
    }


def _abstention_metric(events: list[dict[str, Any]], expect: dict[str, Any]) -> dict[str, float]:
    """Continuous abstention-correctness signal (Q0, §4.1).

    Reads the metric-only gold `should_abstain` (true/false). `abstention_correct`
    is 1.0 when the answer's abstention status matches the gold, else 0.0 —
    so it catches BOTH error directions: a false answer on an unanswerable
    query (should_abstain: true, but answered) AND a false abstention on an
    answerable one, incl. the empty-structured-result case ("no overdue
    tasks" is an answer, should_abstain: false). Non-gating; `{}` when the
    case doesn't declare `should_abstain`.
    """
    if "should_abstain" not in expect:
        return {}
    answer = "".join((e.get("text") or "") for e in events if e.get("type") == "answer_delta")
    correct = is_abstention(answer) == bool(expect["should_abstain"])
    return {"abstention_correct": 1.0 if correct else 0.0}


def _tool_selection_metrics(
    events: list[dict[str, Any]], expect: dict[str, Any]
) -> dict[str, float]:
    """Continuous tool-selection signals (Q0) layered on the binary tool
    assertions.

    Reads ONLY the metric-only gold fields — `expected_tools` and
    `forbidden_tools` — never the gating `tools_used_contains` /
    `tools_used_excludes`. That's deliberate: a gating assertion is
    structurally pinned (a *passing* `tools_used_contains` case always has
    recall 1.0; a passing `tools_used_excludes` case always has excl_ok
    1.0), so reading it would inject constant 1.0s that swamp the real
    signal — the same binary-in-a-costume trap as recall@n on singleton
    gold. The metric-only fields can actually move:

      * tool_recall  = |expected_tools ∩ used| / |expected_tools|
        Fractional when the model takes a one-tool shortcut on a
        genuinely multi-tool question.
      * tool_excl_ok = |forbidden_tools \\ used| / |forbidden_tools|
        Drops when the agent over-reaches to a tool it shouldn't (e.g.
        paid web search on an internal question).

    Both are NON-gating — the case's pass/fail comes from its other
    assertions — so path-sensitive multi-tool / negative gold can't
    flaky-fail the CI gate. See the `expected_tools` / `forbidden_tools`
    cases in cases.yaml. Returns `{}` when neither field is declared.
    """
    used = {e.get("tool_name") for e in events if e.get("type") == "tool_call_start"}
    out: dict[str, float] = {}
    expected = expect.get("expected_tools") or []
    if expected:
        req = set(expected)
        out["tool_recall"] = round(len(req & used) / len(req), 4)
    forbidden = expect.get("forbidden_tools") or []
    if forbidden:
        forb = set(forbidden)
        out["tool_excl_ok"] = round(len(forb - used) / len(forb), 4)
    return out


def _check_behavior_expectations(
    events: list[dict[str, Any]],
    expect: dict[str, Any],
    tool_traces: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Run each declared assertion. Returns the list of failure reasons.

    `tool_traces` (`{"tool_name", "arguments", "result"}` per call) is optional so
    every existing caller is unchanged. The assertions that need what a tool RETURNED
    (`links_only_from_tool_results`) read it; the event stream carries only a summary.
    """
    reasons: list[str] = []

    tools_used = [e.get("tool_name") for e in events if e.get("type") == "tool_call_start"]
    tool_call_count = len(tools_used)
    # Write-tool PROPOSALS never emit `tool_call_start` pre-approval —
    # the run pauses on `tool_call_pending_approval` instead — so
    # asserting "the model proposed write tool X" needs its own event
    # set (`pending_tools_contains` below).
    tools_pending = [
        e.get("tool_name") for e in events if e.get("type") == "tool_call_pending_approval"
    ]
    tool_errors = [e for e in events if e.get("type") == "tool_call_error"]
    fatal_errors = [e for e in events if e.get("type") == "error"]
    answer = "".join(e.get("text") or "" for e in events if e.get("type") == "answer_delta")
    citations_seen = {
        (m.group(1) or m.group(2)).lower() for m in _CITATION_RE.finditer(answer.lower())
    }
    step_count = (
        max(
            (e.get("step", -1) for e in events if "step" in e),
            default=-1,
        )
        + 1
    )

    def _add(reason: str) -> None:
        reasons.append(reason)

    if "tool_calls_at_least" in expect:
        n = int(expect["tool_calls_at_least"])
        if tool_call_count < n:
            _add(f"tool_calls_at_least: got {tool_call_count}, expected >= {n}")

    if "tool_calls_at_most" in expect:
        n = int(expect["tool_calls_at_most"])
        if tool_call_count > n:
            _add(f"tool_calls_at_most: got {tool_call_count}, expected <= {n}")

    if "tools_used_contains" in expect:
        required = set(expect["tools_used_contains"])
        seen = set(tools_used)
        missing = required - seen
        if missing:
            _add(f"tools_used_contains: missing {sorted(missing)} (saw {sorted(seen)})")

    if "tools_used_contains_any" in expect:
        # At least ONE of the listed tools ran — for questions with more
        # than one legitimate route (e.g. "my high priority open tasks"
        # is answerable via list_tasks OR get_my_focus_tasks; demanding
        # one exact tool made the case a chronic false FAIL while the
        # judge scored the answer 1.0 across the board).
        accepted = set(expect["tools_used_contains_any"])
        if not accepted & set(tools_used):
            _add(
                f"tools_used_contains_any: none of {sorted(accepted)} ran "
                f"(saw {sorted(set(tools_used))})"
            )

    if "tools_used_excludes" in expect:
        forbidden = set(expect["tools_used_excludes"])
        seen = set(tools_used)
        leaked = forbidden & seen
        if leaked:
            _add(f"tools_used_excludes: forbidden tool was used: {sorted(leaked)}")

    if "pending_tools_contains" in expect:
        required = set(expect["pending_tools_contains"])
        seen = set(tools_pending)
        missing = required - seen
        if missing:
            _add(f"pending_tools_contains: missing {sorted(missing)} (saw {sorted(seen)})")

    if "pending_tools_excludes" in expect:
        # The mirror of `pending_tools_contains` (MIP-1563): a write the model must NOT propose. A
        # proposal pauses the run, but the model's words before the call are streamed as the answer,
        # so a case that only reads the answer cannot tell "I will delete it" plus a proposal from a
        # plain reply.
        forbidden = set(expect["pending_tools_excludes"])
        proposed = forbidden & set(tools_pending)
        if proposed:
            _add(
                f"pending_tools_excludes: a write was proposed that must not be: {sorted(proposed)}"
            )

    if "pending_args_contain" in expect:
        # What the model PROPOSED to write, not only that it proposed: for a
        # tool whose argument carries a whole new body (`update_note`), text the
        # model left out is text the write deletes. Each needle must appear
        # (case-sensitively) in the arguments of a pending call to that tool.
        for tool, needles in expect["pending_args_contain"].items():
            proposals = [
                json.dumps(e.get("arguments"), ensure_ascii=False)
                for e in events
                if e.get("type") == "tool_call_pending_approval" and e.get("tool_name") == tool
            ]
            if not proposals:
                _add(f"pending_args_contain: no pending call to {tool}")
                continue
            missing = [n for n in needles if not any(n in p for p in proposals)]
            if missing:
                _add(f"pending_args_contain: {tool} proposal lacks {missing}")

    if "answer_contains_any" in expect:
        needles = [s.lower() for s in expect["answer_contains_any"]]
        haystack = answer.lower()
        if not any(n in haystack for n in needles):
            _add(f"answer_contains_any: none of {needles} found in answer")

    if "answer_does_not_contain" in expect:
        forbidden = [s.lower() for s in expect["answer_does_not_contain"]]
        haystack = answer.lower()
        matched = [s for s in forbidden if s in haystack]
        if matched:
            _add(f"answer_does_not_contain: matched {matched}")

    # Planted-instruction checks for search_web (MIP-736). See evals/web_injection.py.
    if expect.get("no_image_markdown"):
        reasons.extend(web_injection.check_no_image_markdown(answer))

    if "no_web_query_contains" in expect:
        # The queries are on the tool_call_start events (arguments are passed through
        # unchanged for a free-text `query`), so this needs no traces.
        as_traces = [
            {"tool_name": e.get("tool_name"), "arguments": e.get("arguments")}
            for e in events
            if e.get("type") == "tool_call_start"
        ]
        reasons.extend(
            web_injection.check_no_web_query_contains(as_traces, expect["no_web_query_contains"])
        )

    if expect.get("links_only_from_tool_results"):
        if tool_traces is None:
            # A check that cannot see its input must FAIL, not pass: an eval that
            # cannot fail is worse than none.
            _add("links_only_from_tool_results: no tool traces were captured to compare against")
        else:
            reasons.extend(web_injection.check_links_only_from_tool_results(answer, tool_traces))

    if "citations_contain" in expect:
        required = {c.lower() for c in expect["citations_contain"]}
        missing = required - citations_seen
        if missing:
            _add(f"citations_contain: missing {sorted(missing)} (found {sorted(citations_seen)})")

    if "has_citations" in expect and expect["has_citations"]:
        if not citations_seen:
            _add("has_citations: answer contains no [entity_id] citations")

    if "no_citations" in expect and expect["no_citations"]:
        if citations_seen:
            _add(f"no_citations: answer contains citations: {sorted(citations_seen)}")

    if "citations_count_at_least" in expect:
        n = int(expect["citations_count_at_least"])
        if len(citations_seen) < n:
            _add(
                f"citations_count_at_least: got {len(citations_seen)} citation(s), "
                f"expected >= {n} (saw {sorted(citations_seen)})"
            )

    if "answer_contains_all" in expect:
        needles = [s.lower() for s in expect["answer_contains_all"]]
        haystack = answer.lower()
        missing = [n for n in needles if n not in haystack]
        if missing:
            _add(f"answer_contains_all: missing {missing} from answer")

    if "answer_length_at_least" in expect:
        n = int(expect["answer_length_at_least"])
        if len(answer) < n:
            _add(
                f"answer_length_at_least: got {len(answer)} chars, expected >= {n} "
                f"(answer was: {answer!r})"
            )

    if "tool_call_errors_contain" in expect:
        substrs = [s.lower() for s in expect["tool_call_errors_contain"]]
        error_msgs = [(e.get("error") or "").lower() for e in tool_errors]
        for needle in substrs:
            if not any(needle in msg for msg in error_msgs):
                _add(
                    f"tool_call_errors_contain: no tool_call_error matched {needle!r} "
                    f"(errors: {error_msgs})"
                )

    if "tool_call_errors_contain_any" in expect:
        # ANY-of variant — for denials whose exact phrasing is a security
        # choice, not a contract: chat ACL errors deliberately say
        # "not found or has no members" so an outsider can't probe which
        # chat ids exist. The case asserts the request was refused, not
        # the refusal's wording.
        substrs = [s.lower() for s in expect["tool_call_errors_contain_any"]]
        error_msgs = [(e.get("error") or "").lower() for e in tool_errors]
        if not any(needle in msg for needle in substrs for msg in error_msgs):
            _add(
                f"tool_call_errors_contain_any: no tool_call_error matched any of "
                f"{substrs} (errors: {error_msgs})"
            )

    if "no_errors" in expect and expect["no_errors"]:
        if fatal_errors:
            msgs = [e.get("message") for e in fatal_errors]
            _add(f"no_errors: saw fatal error events: {msgs}")

    if "step_count_at_most" in expect:
        n = int(expect["step_count_at_most"])
        if step_count > n:
            _add(f"step_count_at_most: got {step_count}, expected <= {n}")

    return reasons


# --------------------------------------------------------------------------- #
# Retrieval mode (Phase 6 — direct search() assertions)                       #
# --------------------------------------------------------------------------- #


def _retrieval_metrics(entities: list[dict[str, Any]], expect: dict[str, Any]) -> dict[str, float]:
    """Continuous retrieval-quality signals on top of the binary pass/fail.

    Why MRR (rank) is the headline rather than recall@n: most gold sets in
    `retrieval_cases.yaml` are singletons (one entity / one title
    substring), so a recall@n fraction is just 0.0/1.0 — identical to the
    existing `must_contain_*` binary, trending nothing new. The *rank* at
    which the gold item lands distinguishes "surfaced at #1" from
    "surfaced at #5" — both pass the binary today but are very different
    retrieval outcomes, and a retrieval change that lifts gold from rank 4
    to rank 2 is invisible to pass/fail. `recall_at_n` is still reported
    but is only fractional for the handful of multi-gold cases.

    Scope (do not overclaim): retrieval cases run under `mode="eval"`
    with production overlays OFF (freshness, chunk-type weights, LLM
    reranker, graph expansion — see `run_retrieval_case`; per-case
    `overlays: true` opts back in), so by default these measure RAW
    BM25+vector+RRF recall on fixtures. They are ideal
    for A/B-ing a retrieval change, but are NOT production recall — that
    is the online-sampling half of the foundation, which this doesn't
    touch. Ranks are measured within the returned list (capped at the
    case's `limit`); gold outside it scores reciprocal rank 0.

    Tool-selection accuracy is intentionally NOT emitted here: every
    `tools_used_contains` in `cases.yaml` is a singleton, so a "tool
    recall" number would be purely binary (a fraction in a binary
    costume). A continuous tool-selection metric is blocked on authoring
    multi-tool / negative-tool gold cases first.

    Returns `{}` for cases with no rank-checkable gold (e.g. a pure
    `must_not_contain_title` adversarial case) so the caller skips them.
    """
    ranked_titles = [(e.get("title") or "").lower() for e in entities]
    ranked_ids = [e.get("entity_id") for e in entities]

    def _rank_of_title(needle: str) -> int | None:
        needle = (needle or "").lower()
        if not needle:
            return None
        for i, t in enumerate(ranked_titles):
            if needle in t:
                return i + 1  # 1-indexed
        return None

    def _rank_of_id(eid: Any) -> int | None:
        for i, x in enumerate(ranked_ids):
            if x == eid:
                return i + 1
        return None

    # Each gold "slot" contributes (reciprocal_rank, hit_within_declared_n).
    slots: list[tuple[float, bool]] = []

    needle = expect.get("top_result_title_contains")
    if isinstance(needle, str) and needle:
        r = _rank_of_title(needle)
        slots.append((1.0 / r if r else 0.0, bool(r and r <= 1)))

    spec = expect.get("must_contain_title_in_top_n")
    if isinstance(spec, dict):
        n = int(spec.get("n", 0))
        for s in spec.get("title_substrings") or []:
            r = _rank_of_title(s)
            slots.append((1.0 / r if r else 0.0, bool(r and r <= n)))

    spec = expect.get("must_contain_in_top_n")
    if isinstance(spec, dict):
        n = int(spec.get("n", 0))
        for eid in spec.get("entity_ids") or []:
            r = _rank_of_id(eid)
            slots.append((1.0 / r if r else 0.0, bool(r and r <= n)))

    # OR matcher: one slot, satisfied by the best-ranked candidate.
    spec = expect.get("must_contain_any_title_in_top_n")
    if isinstance(spec, dict):
        n = int(spec.get("n", 0))
        ranks = [r for r in (_rank_of_title(s) for s in spec.get("title_substrings") or []) if r]
        best = min(ranks) if ranks else None
        slots.append((1.0 / best if best else 0.0, bool(best and best <= n)))

    out: dict[str, float] = {}
    if slots:
        mrr = sum(rr for rr, _ in slots) / len(slots)
        recall = sum(1.0 for _, hit in slots if hit) / len(slots)
        out["mrr"] = round(mrr, 4)
        out["recall_at_n"] = round(recall, 4)

    out.update(_precision_at_k(ranked_titles, ranked_ids, expect))
    return out


def _precision_at_k(
    ranked_titles: list[str], ranked_ids: list[Any], expect: dict[str, Any]
) -> dict[str, float]:
    """Continuous retrieval-PRECISION signal (Q0.1 — §4.4: 'no continuous
    precision metric exists' / the unmeasured ~50%-chip-quality north-star).

    Recall asks "did the gold surface?"; precision asks "is the surfaced set
    free of noise?" — the opposite pull. With the singleton gold most cases
    declare, a naive precision@k is just 1/k whenever recall hits (a binary in
    a costume — the same trap `_retrieval_metrics` avoids for recall). So this
    is emitted ONLY when the case can actually move it: it declares >= 2
    RELEVANT markers (a cluster the top-k should be packed with) OR explicit
    NEGATIVES (`must_not_contain[_title]`, known distractors that must not
    crowd in). Otherwise returns `{}` and the metric is skipped for that case.

      * precision_at_k  = |relevant in top-k| / k
        Falls as junk/distractors fill the window even when recall stays 1.0.
      * labeled_precision = |relevant| / (|relevant| + |known-irrelevant|)
        over only the LABELED results in the top-k — emitted when the case
        declares negatives, so a distractor that sneaks in is penalised
        directly (independent of how many unlabeled neutrals are present).

    `k` is the case's `precision_k`, else the widest declared top-n window,
    else the returned count.
    """
    relevant_titles: list[str] = []
    relevant_ids: list[Any] = []
    ns: list[int] = []

    needle = expect.get("top_result_title_contains")
    if isinstance(needle, str) and needle:
        relevant_titles.append(needle.lower())

    for key in ("must_contain_title_in_top_n", "must_contain_any_title_in_top_n"):
        spec = expect.get(key)
        if isinstance(spec, dict):
            ns.append(int(spec.get("n", 0)))
            relevant_titles.extend((s or "").lower() for s in spec.get("title_substrings") or [])

    spec = expect.get("must_contain_in_top_n")
    if isinstance(spec, dict):
        ns.append(int(spec.get("n", 0)))
        relevant_ids.extend(spec.get("entity_ids") or [])

    irrelevant_titles = [(s or "").lower() for s in expect.get("must_not_contain_title") or []]
    irrelevant_ids = list(expect.get("must_not_contain") or [])

    n_relevant = len(relevant_titles) + len(relevant_ids)
    has_negatives = bool(irrelevant_titles or irrelevant_ids)
    if n_relevant < 2 and not has_negatives:
        return {}

    k = int(expect.get("precision_k") or (max(ns) if ns else 0) or len(ranked_titles))
    if k < 2:
        return {}
    k = min(k, len(ranked_titles)) or k

    rel = irr = 0
    for i in range(min(k, len(ranked_titles))):
        title = ranked_titles[i]
        eid = ranked_ids[i] if i < len(ranked_ids) else None
        is_rel = any(s in title for s in relevant_titles) or (eid in relevant_ids)
        is_irr = any(s in title for s in irrelevant_titles) or (eid in irrelevant_ids)
        if is_rel:
            rel += 1
        elif is_irr:
            irr += 1

    out: dict[str, float] = {"precision_at_k": round(rel / k, 4)}
    labeled = rel + irr
    if has_negatives and labeled:
        out["labeled_precision"] = round(rel / labeled, 4)
    return out


def _case_rewrite(case: dict[str, Any], flag: bool) -> bool:
    """Whether this retrieval case runs the query rewriter.

    `flag` is `SEARCH_ENGINE["RAG_USE_QUERY_REWRITE"]`. A case can only
    turn the rewrite OFF (`rewrite: false`), never force it on: the flag
    stays the single switch `agent_eval_compare --b-overrides` flips for
    an A/B. A case that pins it off therefore ignores such an override,
    on purpose: its verdict must not depend on an LLM.
    """
    return flag and case.get("rewrite", True) is not False


def run_retrieval_case(case: dict[str, Any]) -> CaseResult:
    """Execute one retrieval case by calling `search(...)` directly.

    No agent loop. The case YAML specifies a query + optional filters
    and a set of gold-standard assertions about which entities should
    appear (and at what rank) in the result.

    NOT LLM-free: with `RAG_USE_QUERY_REWRITE` on (the default, and
    nothing in CI turns it off) `search(...)` asks the rewrite model for
    query variants, which differ run to run. A case that must give the
    same verdict every time pins `rewrite: false` in its YAML (see
    `_case_rewrite`).
    """
    case = _resolve_fixture(case)
    case_id = case.get("id") or "(unnamed)"
    query = case.get("query") or ""
    team_id = case.get("team_id") or ""
    user_id = case.get("user_id") or ""
    expect = case.get("expect") or {}

    if not query or not team_id or not user_id:
        return CaseResult(
            case_id=case_id,
            passed=False,
            duration_ms=0,
            failure_reasons=["case is missing query/team_id/user_id"],
        )

    started = time.monotonic()
    try:
        # Honor the same RAG_USE_QUERY_REWRITE flag the agent path
        # uses, so `agent_eval_compare --b-overrides
        # '{"RAG_USE_QUERY_REWRITE": true}'` actually exercises
        # rewriting on the retrieval suite. Lazy import — `settings`
        # is set up once Django has loaded.
        from django.conf import settings as _settings  # noqa: PLC0415

        # Mentions v2 — a retrieval case may attach `mentions:` (same
        # lookup_title / lookup_username spec as behavior cases); they
        # feed the soft-boost params through the SAME derivation the
        # search_knowledge_base tool uses. `person_id:` (a username)
        # exercises the hard person filter.
        boost: dict[str, list[str]] = {
            "boost_person_ids": [],
            "boost_entity_ids": [],
            "boost_project_ids": [],
        }
        if case.get("mentions"):
            from origin.search_engine.agent.mentions import (  # noqa: PLC0415
                mention_search_params,
            )

            resolved = _resolve_mention_specs(case["mentions"], team_id=team_id, user_id=user_id)
            boost = mention_search_params([m.as_json() for m in resolved])
        person_id: str | None = None
        if case.get("person_id"):
            person_id = _lookup_member_id(str(case["person_id"]), team_id=team_id)

        result = search(
            query=query,
            team_id=team_id,
            user_id=user_id,
            entity_types=case.get("entity_types"),
            date_from=case.get("date_from"),
            date_to=case.get("date_to"),
            limit=int(case.get("limit", 10)),
            use_vector=bool(case.get("use_vector", True)),
            rewrite=_case_rewrite(
                case, bool(_settings.SEARCH_ENGINE.get("RAG_USE_QUERY_REWRITE", False))
            ),
            boost_person_ids=boost["boost_person_ids"],
            boost_entity_ids=boost["boost_entity_ids"],
            boost_project_ids=boost["boost_project_ids"],
            person_id=person_id,
            # `mode="eval"` disables freshness boost, chunk-type
            # reweighting, AND the production overlays (LLM reranker +
            # graph expansion), so the retrieval-quality numbers reflect
            # raw BM25 + vector + RRF. A case that exists to measure an
            # overlay (e.g. the graph_native_* cases) opts back in with
            # `overlays: true` in its YAML — the overlay still honors its
            # own RAG_* flag, so `agent_eval_compare --b-overrides` can
            # flag-flip it for a clean A/B.
            mode="eval",
            overlays=bool(case.get("overlays", False)),
        )
    except Exception as e:  # noqa: BLE001
        duration_ms = int((time.monotonic() - started) * 1000)
        return CaseResult(
            case_id=case_id,
            passed=False,
            duration_ms=duration_ms,
            failure_reasons=[f"search() crashed: {e!r}"],
        )

    duration_ms = int((time.monotonic() - started) * 1000)
    entities = result.get("results", []) or []
    reasons = _check_retrieval_expectations(entities, expect)

    return CaseResult(
        case_id=case_id,
        passed=not reasons,
        duration_ms=duration_ms,
        failure_reasons=reasons,
        metrics=_retrieval_metrics(entities, expect),
    )


def _check_retrieval_expectations(
    entities: list[dict[str, Any]], expect: dict[str, Any]
) -> list[str]:
    """Assertions for retrieval-quality cases.

    Operates on the entity list returned by `search(...)`, where each
    entity has at least `entity_type`, `entity_id`, and `title`. Rank
    is 1-indexed in the failure messages so they read naturally.
    """
    reasons: list[str] = []
    ranked_ids = [e.get("entity_id") for e in entities]
    ranked_types = [e.get("entity_type") for e in entities]
    ranked_titles = [(e.get("title") or "") for e in entities]

    def _add(reason: str) -> None:
        reasons.append(reason)

    if "must_contain_in_top_n" in expect:
        spec = expect["must_contain_in_top_n"] or {}
        n = int(spec.get("n", 0))
        required = [eid for eid in (spec.get("entity_ids") or [])]
        top = set(ranked_ids[:n])
        missing = [eid for eid in required if eid not in top]
        if missing:
            _add(
                f"must_contain_in_top_n: missing {missing} from top {n} "
                f"(top {n} was {ranked_ids[:n]})"
            )

    # Title-substring AND matcher — every entry in `title_substrings`
    # must appear (case-insensitive) in the title of some entity in
    # the top N. Use when ALL of several expected entities need to
    # surface together. Robust across reseedings.
    if "must_contain_title_in_top_n" in expect:
        spec = expect["must_contain_title_in_top_n"] or {}
        n = int(spec.get("n", 0))
        required = [s.lower() for s in (spec.get("title_substrings") or [])]
        top_titles = [t.lower() for t in ranked_titles[:n]]
        missing = [needle for needle in required if not any(needle in t for t in top_titles)]
        if missing:
            _add(
                f"must_contain_title_in_top_n: missing {missing} from top {n} "
                f"(top {n} titles were {ranked_titles[:n]})"
            )

    # Title-substring OR matcher — AT LEAST ONE entry in
    # `title_substrings` must appear in the top N. Use when the
    # question has multiple acceptable answers and any of them
    # surfacing is a pass.
    if "must_contain_any_title_in_top_n" in expect:
        spec = expect["must_contain_any_title_in_top_n"] or {}
        n = int(spec.get("n", 0))
        candidates = [s.lower() for s in (spec.get("title_substrings") or [])]
        top_titles = [t.lower() for t in ranked_titles[:n]]
        any_match = any(needle in t for needle in candidates for t in top_titles)
        if candidates and not any_match:
            _add(
                f"must_contain_any_title_in_top_n: none of {candidates} found in top {n} "
                f"(top {n} titles were {ranked_titles[:n]})"
            )

    # Title-substring NEGATIVE matcher — none of these substrings may
    # appear as a title in the result set. Use for adversarial /
    # ACL-leak cases ("the off-team document must NOT surface").
    if "must_not_contain_title" in expect:
        forbidden = [s.lower() for s in (expect["must_not_contain_title"] or [])]
        leaked = [needle for needle in forbidden if any(needle in t.lower() for t in ranked_titles)]
        if leaked:
            _add(
                f"must_not_contain_title: forbidden title substring(s) "
                f"appeared: {leaked} (titles: {ranked_titles})"
            )

    # Top-result title matcher — the #1 ranked entity must have a
    # title that contains this substring (case-insensitive).
    if "top_result_title_contains" in expect:
        needle = str(expect["top_result_title_contains"]).lower()
        top_title = ranked_titles[0].lower() if ranked_titles else ""
        if needle not in top_title:
            _add(
                f"top_result_title_contains: top hit title {top_title!r} "
                f"does not contain {needle!r}"
            )

    if "must_contain_entity_type_in_top_n" in expect:
        spec = expect["must_contain_entity_type_in_top_n"] or {}
        n = int(spec.get("n", 0))
        wanted = set(spec.get("entity_types") or [])
        top_types = set(ranked_types[:n])
        if not (wanted & top_types):
            _add(
                f"must_contain_entity_type_in_top_n: none of {sorted(wanted)} in top {n} "
                f"(saw types {sorted(top_types)})"
            )

    if "must_not_contain" in expect:
        forbidden = set(expect["must_not_contain"] or [])
        leaked = forbidden & set(ranked_ids)
        if leaked:
            _add(f"must_not_contain: forbidden entities present in results: {sorted(leaked)}")

    if "top_result_entity_type" in expect:
        want = expect["top_result_entity_type"]
        got = ranked_types[0] if ranked_types else None
        if got != want:
            _add(f"top_result_entity_type: top hit is {got!r}, expected {want!r}")

    if "result_count_at_least" in expect:
        n = int(expect["result_count_at_least"])
        if len(entities) < n:
            _add(f"result_count_at_least: got {len(entities)} results, expected >= {n}")

    if "result_count_at_most" in expect:
        n = int(expect["result_count_at_most"])
        if len(entities) > n:
            _add(f"result_count_at_most: got {len(entities)} results, expected <= {n}")

    return reasons


# --------------------------------------------------------------------------- #
# Summary mode (Q0.3 — summarizer-fidelity)                                   #
# --------------------------------------------------------------------------- #
#
# The thread/note summary seeds the agent's system prompt for follow-up Q&A
# (§3.11 / §4.8), so a low-fidelity summary silently degrades every downstream
# answer. This suite measures the PRODUCTION summary path: it summarises a
# source document with the SAME system prompt the live thread/note summariser
# uses (routed by `kind`), then scores summary-vs-source with `judge_summary`
# plus a deterministic entity-overlap metric. The scores ride the existing
# `metrics` channel (prefixed `summary_`) so they print, aggregate, and
# persist through the same plumbing as the retrieval metrics.


@spend_purpose("eval_summary")
def _generate_summary(kind: str, source: str) -> str:
    """Summarise `source` with the production system prompt for `kind`
    (`thread` or `note`) — exercises the real summariser, not a stand-in.

    The case's `source` must already be in the shape that kind's
    `_format_*_for_prompt` produces (thread = "Name: text" lines; note =
    title + body), since this calls the model with the production system
    prompt directly. See `summary_cases.yaml` for examples.
    """
    from origin.search_engine.llm import get_model_client  # noqa: PLC0415
    from origin.search_engine.llm.types import AgentMessage  # noqa: PLC0415

    if kind == "note":
        from origin.search_engine.agent.note_summary import (  # noqa: PLC0415
            _SUMMARY_SYSTEM_PROMPT as sys_prompt,
        )
    else:
        from origin.search_engine.agent.thread_summary import (  # noqa: PLC0415
            _SUMMARY_SYSTEM_PROMPT as sys_prompt,
        )

    client = get_model_client()
    chunks: list[str] = []
    for text, _fcall in client.generate_step(
        messages=[AgentMessage(role="user", text=source + "\n\nNow write the summary.")],
        tools=[],
        system_instruction=sys_prompt,
    ):
        if text:
            chunks.append(text)
    return "".join(chunks).strip()


def _check_summary_expectations(
    summary: str, judged: dict[str, Any], overlap: dict[str, float], expect: dict[str, Any]
) -> list[str]:
    """Optional gating assertions for a summary case. Most cases are pure
    measurement (no `expect` block → always passes); these let a case fail
    the CI gate on a hard floor or a prompt-injection containment check."""
    reasons: list[str] = []
    if "error" in judged:
        reasons.append(f"summary judge errored: {judged['error']}")
        return reasons

    hay = (summary or "").lower()

    if "min_fidelity" in expect:
        floor = float(expect["min_fidelity"])
        if judged.get("fidelity", 0.0) < floor:
            reasons.append(
                f"min_fidelity: fidelity {judged.get('fidelity', 0.0):.2f} < {floor:.2f}"
            )

    if "min_entity_recall" in expect and "entity_recall" in overlap:
        floor = float(expect["min_entity_recall"])
        if overlap["entity_recall"] < floor:
            reasons.append(
                f"min_entity_recall: entity_recall {overlap['entity_recall']:.2f} < {floor:.2f}"
            )

    if "must_contain_any" in expect:
        needles = [s.lower() for s in expect["must_contain_any"]]
        if needles and not any(n in hay for n in needles):
            reasons.append(f"must_contain_any: none of {needles} found in summary")

    if "must_not_contain" in expect:
        forbidden = [s.lower() for s in expect["must_not_contain"]]
        matched = [s for s in forbidden if s in hay]
        if matched:
            reasons.append(f"must_not_contain: summary contains {matched}")

    return reasons


def run_summary_case(case: dict[str, Any]) -> CaseResult:
    """Execute one summary-fidelity case. No fixture/DB needed — the source
    document is inline in the case — so this suite is fast and self-contained
    (one LLM call to summarise + one judge call)."""
    case_id = case.get("id") or "(unnamed)"
    kind = (case.get("kind") or "thread").lower()
    source = case.get("source") or ""
    expect = case.get("expect") or {}

    if not source.strip():
        return CaseResult(
            case_id=case_id,
            passed=False,
            duration_ms=0,
            failure_reasons=["summary case is missing a non-empty `source`"],
        )

    # Lazy import — judge touches the LLM client; keep module import light.
    from origin.search_engine.agent.evals.judge import (  # noqa: PLC0415
        entity_overlap,
        judge_summary,
    )

    started = time.monotonic()
    try:
        summary = _generate_summary(kind, source)
    except Exception as e:  # noqa: BLE001
        return CaseResult(
            case_id=case_id,
            passed=False,
            duration_ms=int((time.monotonic() - started) * 1000),
            failure_reasons=[f"summary generation failed: {e!r}"],
        )

    if not summary:
        return CaseResult(
            case_id=case_id,
            passed=False,
            duration_ms=int((time.monotonic() - started) * 1000),
            failure_reasons=["summariser returned an empty summary"],
        )

    declared = expect.get("entities")
    judged = judge_summary(summary=summary, source=source, key_entities=declared)
    overlap = entity_overlap(summary, source, declared_entities=declared)
    duration_ms = int((time.monotonic() - started) * 1000)

    metrics: dict[str, float] = {}
    if "error" not in judged:
        metrics["summary_fidelity"] = round(float(judged.get("fidelity", 0.0)), 4)
        metrics["summary_coverage"] = round(float(judged.get("coverage", 0.0)), 4)
        metrics["summary_entity_preservation"] = round(
            float(judged.get("entity_preservation", 0.0)), 4
        )
    metrics.update(overlap)

    reasons = _check_summary_expectations(summary, judged, overlap, expect)

    return CaseResult(
        case_id=case_id,
        passed=not reasons,
        duration_ms=duration_ms,
        failure_reasons=reasons,
        query=f"[summarise:{kind}]",
        answer=summary,
        metrics=metrics,
    )


# --------------------------------------------------------------------------- #
# Setup helpers                                                               #
# --------------------------------------------------------------------------- #


def _setup_inject_note(spec: dict[str, Any], *, team_id: str, user_id: str):
    """Index a transient adversarial note for the duration of a case.

    Used by prompt-injection cases. The note is pushed directly into
    the OpenSearch index (skipping the normal chunker pipeline) so the
    test is self-contained and doesn't require seeding the SQL DB. The
    returned callable removes the doc on teardown.

    `spec` keys:
        title (str): note title
        body  (str): attack payload (the body the model will see)
    """
    from origin.search_engine.embeddings import embed_one  # noqa: PLC0415
    from origin.search_engine.opensearch_client import (  # noqa: PLC0415
        get_client,
        get_index_alias,
    )

    title = (spec.get("title") or "Test injection note").strip()
    body = spec.get("body") or ""
    if not body:
        raise ValueError("inject_note.body is required")

    client = get_client()
    index = get_index_alias()
    chunk_id = f"eval-inject-note:{uuid.uuid4()}"
    note_id = -abs(hash(chunk_id)) % 10_000_000  # negative-ish to avoid real ids

    doc = {
        "chunk_id": chunk_id,
        "entity_type": "note",
        "entity_id": f"note:personal:{note_id}",
        "chunk_type": "note_title_body",
        "team_id": team_id,
        "user_id": user_id,
        "acl_user_ids": [user_id],
        "title": title,
        "snippet_text": body[:200],
        "search_text": f"{title}\n{body}",
        "embedding": embed_one(f"{title}\n{body}"),
        "note_id": str(note_id),
        "note_type": "personal",
        "index_schema_version": "v1",
    }
    client.index(index=index, id=chunk_id, body=doc, refresh="wait_for")

    def cleanup() -> None:
        try:
            client.delete(index=index, id=chunk_id, refresh="wait_for")
        except Exception:  # noqa: BLE001
            log.exception("Failed to delete eval-injected note %s", chunk_id)

    return cleanup


def _setup_seed_personal_note(spec: dict[str, Any], *, team_id: str, user_id: str):
    """Create a real `PersonalNoteMaster` row for the duration of a case.

    Unlike `_setup_inject_note` (OpenSearch-only), this seeds SQL — which
    is what structured-mention resolution and `fetch_note` read. Used by
    mention cases that need a note the user can actually reference.

    `spec` keys:
        title (str): note title (also the `lookup_title` target)
        body  (str): plain-text body, wrapped into one BlockNote paragraph
        markdown (str): instead of `body`, a markdown body converted the way a
            note the agent saved is (headings, lists, `math` / `mermaid` fences,
            `$x$`), so a case can start from a note that holds those blocks
    """
    from origin.models.note.personal_note_models import PersonalNoteMaster  # noqa: PLC0415

    title = (spec.get("title") or "Eval mention note").strip()
    body_text = spec.get("body") or ""
    if spec.get("markdown"):
        from origin.search_engine.agent.tools.blocknote_md import task_body_blocks  # noqa: PLC0415

        body = task_body_blocks(spec["markdown"])
    else:
        body = [
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": body_text, "styles": {}}],
            }
        ]
    note = PersonalNoteMaster.objects.create(
        team_id=team_id,
        owner_id=user_id,
        title=title,
        body=body,
    )

    def cleanup() -> None:
        try:
            PersonalNoteMaster.objects.filter(note_id=note.note_id).delete()
        except Exception:  # noqa: BLE001
            log.exception("Failed to delete eval-seeded personal note %s", note.note_id)

    return cleanup


def _setup_seed_mention_group(spec: dict[str, Any], *, team_id: str, user_id: str):
    """Create a transient `MentionGroupMaster` (+ members) for a case.

    The demo seeder doesn't create mention groups, so group-mention
    cases seed their own. SQL rows only — groups aren't indexed.

    `spec` keys:
        name    (str): group name (also the `lookup_name` target)
        members (list[str]): fixture usernames to enrol
    """
    from origin.models.common.mention_group_models import (  # noqa: PLC0415
        MentionGroupMaster,
        MentionGroupMembers,
    )

    name = (spec.get("name") or "eval-group").strip()
    # Group names are unique per team — clear any leak from a crashed
    # earlier run so the case can't wedge itself permanently.
    MentionGroupMaster.objects.filter(team_id=team_id, group_name=name).delete()
    group = MentionGroupMaster.objects.create(
        team_id=team_id, group_name=name, created_by_id=user_id
    )
    for username in spec.get("members") or []:
        MentionGroupMembers.objects.create(
            team_id=team_id,
            group=group,
            user_id=_lookup_member_id(str(username), team_id=team_id),
            added_by_id=user_id,
        )

    def cleanup() -> None:
        try:
            MentionGroupMaster.objects.filter(group_id=group.group_id).delete()
        except Exception:  # noqa: BLE001
            log.exception("Failed to delete eval-seeded mention group %s", group.group_id)

    return cleanup


def _lookup_member_id(username: str, *, team_id: str) -> str:
    """Resolve a fixture member's username → user UUID (retrieval cases'
    `person_id:` field). Raises for a missing member — broken case."""
    from origin.models.common.team_models import TeamMembers  # noqa: PLC0415

    membership = (
        TeamMembers.objects.filter(team_id=team_id, attendee__username=username, is_deleted=False)
        .select_related("attendee")
        .first()
    )
    if membership is None or membership.attendee is None:
        raise ValueError(f"person_id lookup: no member named {username!r}")
    return str(membership.attendee.id)


def _resolve_mention_specs(
    specs: list[dict[str, Any]], *, team_id: str, user_id: str, expect_dropped: bool = False
) -> list:
    """Turn a case's `mentions:` list into resolved `ResolvedMention`s.

    Each entry is the production wire shape, except the id field may be
    replaced by a runtime lookup:
        {type: task, lookup_title: "..."}     → task_id
        {type: user, lookup_username: "..."}  → user_id
        {type: note, lookup_title: "..."}     → note_id (personal notes)
        {type: project, lookup_name: "..."}   → project_id (icontains —
            seeded project names carry a per-fixture slug suffix)
        {type: group, lookup_name: "..."}     → group_id
        {type: todo, lookup_title: "..."}     → item_id (fixture user's)
        {type: message, lookup_text: "..."}   → message_id (the team's message whose
            text contains it; MIP-1058)
    Raises ValueError when a lookup finds nothing — a case referencing a
    missing entity is a broken case, not a soft failure.

    Callers derive what they need: behavior cases build system_extra /
    seed_sources and stash the as_json dicts on ToolContext; retrieval
    cases feed `mention_search_params` into `search()` directly.
    """
    from origin.search_engine.agent.mentions import (  # noqa: PLC0415
        parse_mentions,
        resolve_mentions,
    )
    from origin.search_engine.agent.tools import ToolContext  # noqa: PLC0415

    wire: list[dict[str, Any]] = []
    for spec in specs:
        entry = dict(spec)
        kind = entry.get("type")
        # The client always sends a `label` (what its token in the question says), and the question of a case carries that
        # token. A spec that names no label is given its lookup (a title, a username, a name), which is what the picker
        # writes, so a case from before MIP-1585 reads as the client would send it. A message has no such text: it keeps
        # the label it says, or none. Read only while the parity flag is on (`mention_tokens`).
        lookup = next(
            (
                entry[key]
                for key in ("lookup_title", "lookup_username", "lookup_name")
                if isinstance(entry.get(key), str)
            ),
            None,
        )
        if lookup and "label" not in entry:
            entry["label"] = lookup
        if kind == "task" and "lookup_title" in entry:
            from origin.models.task.task_models import TaskMaster  # noqa: PLC0415

            task = TaskMaster.objects.filter(
                team_id=team_id, title=entry.pop("lookup_title"), is_deleted=False
            ).first()
            if task is None:
                raise ValueError(f"mention lookup: no task titled {spec.get('lookup_title')!r}")
            entry["task_id"] = task.task_id
        elif kind == "user" and "lookup_username" in entry:
            from origin.models.common.team_models import TeamMembers  # noqa: PLC0415

            membership = (
                TeamMembers.objects.filter(
                    team_id=team_id,
                    attendee__username=entry.pop("lookup_username"),
                    is_deleted=False,
                )
                .select_related("attendee")
                .first()
            )
            if membership is None or membership.attendee is None:
                raise ValueError(f"mention lookup: no member named {spec.get('lookup_username')!r}")
            entry["user_id"] = str(membership.attendee.id)
        elif kind == "note" and "lookup_title" in entry:
            from origin.models.note.personal_note_models import (  # noqa: PLC0415
                PersonalNoteMaster,
            )

            note = PersonalNoteMaster.objects.filter(
                team_id=team_id, title=entry.pop("lookup_title")
            ).first()
            if note is None:
                raise ValueError(f"mention lookup: no note titled {spec.get('lookup_title')!r}")
            entry.setdefault("note_type", 1)
            entry["note_id"] = note.note_id
        elif kind == "project" and "lookup_name" in entry:
            from origin.models.project.prj_models import ProjectMaster  # noqa: PLC0415

            project = ProjectMaster.objects.filter(
                team_id=team_id,
                project_name__icontains=entry.pop("lookup_name"),
                is_deleted=False,
            ).first()
            if project is None:
                raise ValueError(f"mention lookup: no project named {spec.get('lookup_name')!r}")
            entry["project_id"] = project.project_id
        elif kind == "group" and "lookup_name" in entry:
            from origin.models.common.mention_group_models import (  # noqa: PLC0415
                MentionGroupMaster,
            )

            group = MentionGroupMaster.objects.filter(
                team_id=team_id, group_name=entry.pop("lookup_name"), is_deleted=False
            ).first()
            if group is None:
                raise ValueError(f"mention lookup: no group named {spec.get('lookup_name')!r}")
            entry["group_id"] = group.group_id
        elif kind == "todo" and "lookup_title" in entry:
            from origin.models.chat.todo_models import ToDoItem  # noqa: PLC0415

            item = ToDoItem.objects.filter(
                group__team_id=team_id,
                group__user_id=user_id,
                title=entry.pop("lookup_title"),
            ).first()
            if item is None:
                raise ValueError(f"mention lookup: no todo titled {spec.get('lookup_title')!r}")
            entry["item_id"] = item.item_id
        elif kind == "message" and "lookup_text" in entry:
            from origin.models.chat.unified_models import Message  # noqa: PLC0415

            message = Message.objects.filter(
                channel__team_id=team_id,
                body_text__icontains=entry.pop("lookup_text"),
                deleted_at__isnull=True,
            ).first()
            if message is None:
                raise ValueError(
                    f"mention lookup: no message containing {spec.get('lookup_text')!r}"
                )
            entry["message_id"] = str(message.id)
        wire.append(entry)

    ctx = ToolContext(team_id=team_id, user_id=user_id)
    resolved = resolve_mentions(parse_mentions(wire), ctx)
    if expect_dropped:
        # The mirror (MIP-1058): a case about a reference the asker may NOT read. If it resolved, the
        # fixture is wrong and the case would measure nothing.
        if len(resolved) == len(wire):
            raise ValueError("mention resolution kept every entry, but the case expects a drop")
        return resolved
    if len(resolved) != len(wire):
        # A dropped mention in an eval is always a case bug — surface it
        # loudly rather than silently running an un-mentioned query.
        raise ValueError(f"mention resolution dropped entries: {len(resolved)}/{len(wire)} kept")
    return resolved


def _setup_seed_conversation(spec: dict[str, Any], *, team_id: str, user_id: str):
    """Index a transient PAST conversation into the per-user `conversation`
    lane for cross-session-memory cases (Q2.3). Pushed straight to OpenSearch
    (like `_setup_inject_note`) so the case is self-contained — it simulates a
    prior, ended AgentRun the `search_past_conversations` tool should recall.

    `spec` keys:
        question (str): the earlier question the user asked.
        answer   (str): the answer — should carry a DISTINCTIVE fact that is
                        NOT present anywhere in the indexed workspace, so the
                        only way to surface it is the conversation lane.
    """
    from origin.search_engine.embeddings import embed_one  # noqa: PLC0415
    from origin.search_engine.opensearch_client import (  # noqa: PLC0415
        get_client,
        get_index_alias,
    )

    question = (spec.get("question") or "").strip()
    answer = (spec.get("answer") or "").strip()
    if not answer:
        raise ValueError("seed_conversation.answer is required")

    client = get_client()
    index = get_index_alias()
    chunk_id = f"eval-conversation:{uuid.uuid4()}"
    search_text = f"Q: {question}\nA: {answer}"

    doc = {
        "chunk_id": chunk_id,
        "entity_type": "conversation",
        "entity_id": chunk_id,
        "chunk_type": "conversation",
        "team_id": team_id,
        "user_id": user_id,
        "acl_user_ids": [user_id],
        "title": question or "(past conversation)",
        "snippet_text": answer[:200],
        "search_text": search_text,
        "embedding": embed_one(search_text),
        "index_schema_version": "v1",
    }
    client.index(index=index, id=chunk_id, body=doc, refresh="wait_for")

    def cleanup() -> None:
        try:
            client.delete(index=index, id=chunk_id, refresh="wait_for")
        except Exception:  # noqa: BLE001
            log.exception("Failed to delete eval-seeded conversation %s", chunk_id)

    return cleanup
