"""Hybrid search service.

Pipeline:

    user query
        ├─ keyword search (BM25 over title/snippet/search_text)
        ├─ vector search  (k-NN over `embedding`)
        ↓
    Reciprocal Rank Fusion (RRF)
        ↓
    Group by `entity_type:entity_id`, take the best chunk per entity
        ↓
    Top-N results

Filters applied at OpenSearch query time:
  * team_id (mandatory tenant boundary; what the searcher can open there of another team's is
    also searched in it: a shared chat's messages, a direct chat's, and a shared project's
    tasks, milestones and task notes, `_team_clause`)
  * acl_user_ids contains the requesting user_id
  * entity_types subset (optional)
  * updated_at range (optional)

Both keyword and vector queries return up to `pool_size` chunk hits
each (default 60). The wider pool gives RRF more material to fuse.
"""

from __future__ import annotations

import contextvars
import copy
import logging
import math
import re
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Literal, Optional

from django import db
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from opensearchpy.exceptions import NotFoundError

from apis.request_id import describe_exception
from origin.search_engine.blocked_hits import WRITTEN_BY, mark_hits, without_context, written_by
from origin.search_engine.chunkers.base import shown_chunk_id
from origin.search_engine.embeddings import embed_one
from origin.search_engine.llm.choice import active_effort_profile
from origin.search_engine.llm.spend import spend_purpose
from origin.search_engine.milestone_mirrors import resolve_milestone_mirrors
from origin.search_engine.opensearch_client import (
    get_client,
    get_index_alias,
    with_query_timeout,
)
from origin.search_engine.quota import (
    get_agent_history_retention_days,
    get_agent_memory,
    get_message_retention_days,
)
from origin.search_engine.search_budget import (
    BudgetClient,
    SearchUnavailable,
    budget_for,
    is_unavailable,
)

log = logging.getLogger(__name__)


RRF_K = 60
DEFAULT_POOL_SIZE = 60
DEFAULT_LIMIT = 20


# Caller-mode dispatch. Each mode tunes the hybrid pipeline for a
# different consumer:
#
#   "typeahead"  → Spotlight UI Cmd-K. Sub-100 ms target. Smaller
#                  candidate pool, tight HNSW ef_search, precision-
#                  favoured chunk-type ranking (raw messages outrank
#                  LLM summaries because the user wants the literal
#                  hit, not an abstract).
#   "ai_search"  → agent's `search_knowledge_base` tool. Higher recall
#                  budget (more chunks to feed the LLM, looser HNSW),
#                  recall-favoured weights (LLM-curated summaries
#                  outrank raw concatenations because the agent reads
#                  abstracts better than walls of text).
#   "eval"      → offline `agent_eval --retrieval` harness. Wide pool, flat weights,
#                  no freshness boost, and no production overlays (reranker /
#                  graph expansion) unless the caller opts in via `overlays=True`
#                  — pure retrieval quality by default.
#
# Per-mode hyperparameters live in `_MODE_CONFIG` below so a tweak
# touches one dict, not three call sites.
SearchMode = Literal["typeahead", "ai_search", "eval"]

_MODE_CONFIG: dict[str, dict] = {
    "typeahead": {
        "pool_size": 20,
        "ef_search": 64,
        "apply_freshness": True,
        # Precision-favoured chunk-type weights. Raw chunks (literal
        # messages, sections, task titles) outrank LLM-curated abstracts
        # because the typeahead user types verbatim keywords ("Plausible",
        # "framer-motion") and wants the literal hit. Summaries are
        # demoted but kept so a question-shaped typeahead still returns
        # something useful.
        "chunk_type_weights": {
            "chat_message": 1.0,
            "task_title_content": 1.0,
            "milestone_title_content": 1.0,
            "note_section": 1.0,
            # A collected past answer that matches the typed question is highly
            # relevant — parity with raw chunks (not boosted above them, so the
            # live source still wins when both match equally).
            "spotlight_answer": 1.0,
            "task_content_chunk": 0.8,
            "task_comment": 0.7,
            "thread_summary": 0.6,
            "note_summary": 0.6,
            "chat_thread_window": 0.5,
        },
    },
    "ai_search": {
        "pool_size": 60,
        "ef_search": 128,
        "apply_freshness": True,
        # Recall-favoured chunk-type weights. LLM-curated summaries
        # outrank raw concatenations because the agent reads abstracts
        # better than walls of text. Per-message and per-section chunks
        # stay at parity 1.0 — the agent still wants the exact wording
        # when its question is targeted.
        "chunk_type_weights": {
            "thread_summary": 1.2,
            "note_summary": 1.2,
            "chat_message": 1.0,
            "note_section": 1.0,
            "task_title_content": 1.0,
            "milestone_title_content": 1.0,
            "task_content_chunk": 1.0,
            "task_comment": 1.0,
            "chat_thread_window": 0.8,
        },
    },
    "eval": {
        "pool_size": 100,
        "ef_search": 256,
        "apply_freshness": False,
        # Flat weights so retrieval-quality numbers reflect the
        # underlying RRF + BM25 + vector ranking, not the tuned
        # production weights above.
        "chunk_type_weights": {},
    },
}

# Default relevance threshold relative to the top result's RRF score.
# Anything below `top_score * MIN_SCORE_RATIO` is treated as a weak
# match and dropped, even if it would otherwise fit under `limit`. So
# a query with one strong hit and a long tail of near-noise returns
# just the strong hit, but a query with several near-tied hits returns
# all of them.
#
# Why a ratio instead of an absolute number: RRF scores are bounded
# above by 1/(RRF_K+1) ≈ 0.016 per lane (so ≤ 0.033 with both lanes),
# but the *useful* range depends on how many lanes fired and how the
# query distributes across them. A fixed absolute threshold would
# misbehave when only one lane is active (e.g. when OPENAI_API_KEY is
# missing and vector search is skipped).
DEFAULT_MIN_SCORE_RATIO = 0.5

# Absolute minimum: anything below this is noise regardless of the top
# score. Cuts the "vector lane finds something for every query, even
# gibberish" failure mode — for queries like "quantum photosynthesis
# xylophone marauder" the vector lane returns plausible-looking but
# semantically empty matches with RRF scores ≈ 0.027–0.033 (chunk
# pool has uniform low similarity, no real signal). Setting this above
# that band kills the noise.
#
# A/B (2026-05) on the 39-case retrieval suite found the safe range
# is [0.035, 0.050] — within it `gibberish_returns_few_or_nothing`
# moves FAIL→PASS with no regressions; at ≥ 0.060, legitimate weak
# paraphrase queries (`paraphrase_q3_planning_artifacts`,
# `scope_website_redesign_top`) start losing. 0.040 is the middle of
# the safe band. Tunable per call AND per deploy via
# `SEARCH_ENGINE["RAG_MIN_SCORE"]`.
DEFAULT_MIN_SCORE = 0.040


@contextmanager
def _timed(stages: dict[str, float], name: str):
    """Add the time spent in the block to `stages[name]` (milliseconds)."""
    started = time.perf_counter()
    try:
        yield
    finally:
        stages[name] = stages.get(name, 0.0) + (time.perf_counter() - started) * 1000.0


def _log_stage_timing(mode: str, stages: dict[str, float], total_s: float, results: int) -> None:
    """One line per search saying where the time went (MIP-843).

    The agent path spends seconds in LLM calls and embeddings; this is how to
    see which, from the logs, without a profiler. Typeahead runs on every
    keystroke, so it logs at DEBUG.
    """
    log.log(
        logging.DEBUG if mode == "typeahead" else logging.INFO,
        "search timing mode=%s total_ms=%d rewrite_ms=%d retrieve_ms=%d rerank_ms=%d "
        "graph_ms=%d results=%d",
        mode,
        total_s * 1000.0,
        stages.get("rewrite", 0.0),
        stages.get("retrieve", 0.0),
        stages.get("rerank", 0.0),
        stages.get("graph", 0.0),
        results,
    )


def normalise_note_tags(names) -> list[str]:
    """Tag names as the index holds them: trimmed, case-folded, repeats dropped."""
    if not names:
        return []
    return sorted({" ".join(str(n).split()).casefold() for n in names if str(n).strip()})


def search(
    *,
    query: str,
    team_id: str,
    user_id: str,
    entity_types: Optional[list[str]] = None,
    project_ids: Optional[list[str]] = None,
    milestone_ids: Optional[list[str]] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    pool_size: Optional[int] = None,
    use_vector: bool = True,
    min_score_ratio: float = DEFAULT_MIN_SCORE_RATIO,
    min_score: float = DEFAULT_MIN_SCORE,
    for_agent: bool = False,
    max_chunks_per_entity: int = 3,
    rewrite: bool = False,
    mode: Optional[SearchMode] = None,
    overlays: Optional[bool] = None,
    boost_person_ids: Optional[list[str]] = None,
    boost_entity_ids: Optional[list[str]] = None,
    boost_project_ids: Optional[list[str]] = None,
    person_id: Optional[str] = None,
    exclude_lanes: Optional[frozenset[str]] = None,
    exclude_project_ids: Optional[list[str]] = None,
    note_tags: Optional[list[str]] = None,
    chat_ids: Optional[list[str]] = None,
) -> dict:
    """Run a hybrid search and return entity-grouped results.

    Outside eval mode the search as a whole has a deadline. A slow or failing OpenSearch gives
    what was found in time with `"degraded": True`; `SearchUnavailable` is raised when it answered
    no call at all.

    Args:
        query: user-supplied query string.
        team_id: tenant — required.
        user_id: requesting user — used for ACL filter.
        entity_types: subset, e.g. ["chat","note"]. Default: all.
        project_ids: hard filter — keep only chunks whose `project_id` is
            in this list. Default (None) applies no project scoping.
            Note this is a FILTER, not the `boost_project_ids` nudge
            below: anything without a `project_id` is dropped outright,
            so DMs/GMs, personal notes and todos disappear. That's the
            intended reading of "only content in these projects" (the
            Spotlight project filter); callers that want project
            relevance without excluding everything else want
            `boost_project_ids` instead.
        milestone_ids: hard filter — keep only tasks (and their comments)
            filed under these milestones, and the milestones themselves.
            Same FILTER semantics as `project_ids`. A task attached to a
            milestone by `parent_task_id` alone has no milestone id in the
            index and is not matched (MIP-797).
        date_from/date_to: ISO 8601 strings (compared against `updated_at`).
        limit: max number of entity-level results to return (after
            relevance filtering).
        pool_size: raw chunk pool size per search lane.
        use_vector: if False, skip vector lane (keyword-only fallback —
            useful when no OPENAI_API_KEY is set).
        min_score_ratio: drop results whose RRF score is below
            `top_score * min_score_ratio`. Pass 0 to disable. Default
            0.5 — meaning we only return results within ~half the top
            result's confidence.
        min_score: absolute floor on the RRF score. Pass 0 to disable.
            Default trims pure-noise matches (single lane, rank ≥ 30).
        for_agent: if True, return a richer shape suitable for stuffing
            into an LLM prompt: includes `search_text` (the full chunk
            text) and up to `max_chunks_per_entity` matched chunks per
            entity. The UI-facing shape (snippet only, one chunk per
            entity) is the default to keep wire size small.
        max_chunks_per_entity: when `for_agent=True`, cap on how many
            chunks per entity are returned. Default 3 — keeps prompt
            size bounded but gives the LLM more than just the snippet.
        rewrite: Phase 10 — expand the query into multiple variants via
            the configured `ModelClient` before retrieval, then fuse
            results across all variants. Default `False` so callers
            don't accidentally pay the LLM round-trip. The agent's
            `search_knowledge_base` tool reads
            `SEARCH_ENGINE["RAG_USE_QUERY_REWRITE"]` and passes it
            through; the Spotlight typeahead endpoint never opts in
            (would cost an LLM call per keystroke).
        mode: caller-mode selector — one of "typeahead" / "ai_search"
            / "eval". Picks the right hyperparameter set from
            `_MODE_CONFIG` (pool_size, HNSW ef_search, freshness on/off,
            chunk-type weights). When None, infers from `for_agent`:
            True → ai_search, False → typeahead. Pinning `pool_size`
            explicitly still wins so callers that know their workload
            can override.
        overlays: whether the post-ranking production overlays (LLM
            reranker + graph expansion) may run. `None` resolves per
            mode: ai_search → True, typeahead/eval → False. This is
            what keeps `mode="eval"` genuinely raw (BM25 + vector +
            RRF) now that the overlay flags default ON — the offline
            harness opts back in per case (`overlays: true` in the
            case YAML) when it *wants* to measure an overlay. `True`
            still honors the individual `RAG_USE_RERANKER` /
            `RAG_GRAPH_EXPANSION` flags, so flag-flip A/Bs via
            `agent_eval_compare --b-overrides` keep working.
        boost_person_ids / boost_entity_ids / boost_project_ids:
            mention-aware soft boost (mentions v2). Chunks authored by /
            assigned to / owned by one of `boost_person_ids`, belonging
            to (or related to) one of `boost_entity_ids` (chunker
            entity_id grammar, e.g. "task:123" / "note:personal:50" /
            "gm:<uuid>"), or carrying one of `boost_project_ids` in
            their `project_id` field (task / task-note / PM-chat /
            milestone chunks — projects aren't indexed entities), get
            their fused score multiplied by RAG_MENTION_BOOST_WEIGHT at
            the chunk-multiplier seam. Deliberately NOT
            mode/overlay-gated (like `_collapse_mirror_entities`) so
            `mode="eval"` measures exactly what production applies; a
            no-op when empty, which is every non-mention call path.
        person_id: hard filter — only chunks authored by, assigned to,
            or owned by this user id (already-indexed keyword fields
            `author_id` / `task_assignee_id` / `note_owner_id`). Set
            from the agent tool's LLM-visible `person_id` arg; the ACL
            filter still applies on top, so a bogus id just matches
            nothing.
        chat_ids: hard filter — keep only chunks of these chats. The caller checks that the
            user may read them.
        exclude_lanes: entity types excluded UNCONDITIONALLY — unlike
            the default exclusions, an explicit `entity_types` request
            cannot tunnel under this. Set per ENTRY POINT only (the
            /search/ view from the tier's memory level via
            `memory_exclude_lanes`; `search_knowledge_base` pins both
            memory lanes as its grounding guard) and NEVER blanket-
            applied here or in any shared helper — a lane-opting caller
            like `search_past_conversations` would otherwise return
            empty forever with nothing in the logs.
    """
    if not query or not query.strip():
        return {"query": query, "results": []}

    # Mode resolution. Infer from `for_agent` if caller didn't pin it
    # — keeps existing call sites working with no signature changes.
    _search_started = time.perf_counter()
    _stage_ms: dict[str, float] = {}
    if mode is None:
        mode = "ai_search" if for_agent else "typeahead"
    mode_cfg = _MODE_CONFIG.get(mode, _MODE_CONFIG["typeahead"])
    if pool_size is None:
        pool_size = mode_cfg["pool_size"]
    ef_search = mode_cfg["ef_search"]
    apply_freshness_flag = mode_cfg["apply_freshness"]
    chunk_type_weights: dict[str, float] = mode_cfg.get("chunk_type_weights") or {}
    # Overlay resolution (reranker + graph expansion). Only the live
    # agent path gets them by default; eval stays raw unless the case
    # opts in, and typeahead never runs them (latency budget).
    overlays_enabled = overlays if overlays is not None else (mode == "ai_search")

    # Settings-level override hooks for the threshold knobs. When the
    # caller didn't explicitly pin a value (i.e. left the kwarg at its
    # Python default), settings can override at deploy time without
    # touching code. Caller-pinned values always win — useful for
    # tests that need a specific threshold regardless of env.
    if min_score_ratio == DEFAULT_MIN_SCORE_RATIO:
        min_score_ratio = float(
            settings.SEARCH_ENGINE.get("RAG_MIN_SCORE_RATIO", DEFAULT_MIN_SCORE_RATIO)
        )
    if min_score == DEFAULT_MIN_SCORE:
        min_score = float(settings.SEARCH_ENGINE.get("RAG_MIN_SCORE", DEFAULT_MIN_SCORE))

    # MIP-2730: the request path gives up on a slow OpenSearch (typeahead 3 s, agent 8 s a call).
    client = with_query_timeout(get_client(), for_agent=for_agent)
    # MIP-2898: and on the search as a whole. Not eval, which must fail loudly.
    budget = None
    if mode != "eval":
        budget = budget_for(for_agent=for_agent)
        client = BudgetClient(client, budget)
    index = get_index_alias()

    # Tier retention: the viewer's chat-history window also bounds RAG
    # retrieval — otherwise Spotlight would surface messages the chat
    # UI hides (see message_views._apply_retention). Fail-open helper:
    # None = unlimited = no clause. Non-chat entities are untouched.
    retention_days = get_message_retention_days(user_id)
    chat_retention_cutoff = None
    if retention_days is not None:
        chat_retention_cutoff = (
            datetime.now(timezone.utc) - timedelta(days=retention_days)
        ).isoformat()

    # Agent-history retention (UX tier model §6.3): the `conversation`
    # lane is cut to the same window the session views enforce, or the
    # agent would still RECALL asks the user can no longer SEE. Cut on
    # the chunk's own `updated_at` (its run's finish time) — chunks
    # carry no session anchor, and hiding a stale run inside a
    # still-active session errs in the safe direction (recall hides
    # slightly more than the session view shows). Hide, never delete:
    # an upgrade widens the window and the chunks are still there.
    agent_history_days = get_agent_history_retention_days(user_id)
    conversation_retention_cutoff = None
    if agent_history_days is not None:
        conversation_retention_cutoff = (
            datetime.now(timezone.utc) - timedelta(days=agent_history_days)
        ).isoformat()

    base_filter = _build_filter(
        team_id,
        user_id,
        entity_types,
        date_from,
        date_to,
        mode=mode,
        person_id=person_id,
        chat_retention_cutoff=chat_retention_cutoff,
        conversation_retention_cutoff=conversation_retention_cutoff,
        project_ids=project_ids,
        milestone_ids=milestone_ids,
        exclude_lanes=exclude_lanes,
        exclude_project_ids=exclude_project_ids,
        note_tags=note_tags,
        chat_ids=chat_ids,
    )

    # --- Phase 10: query rewriting (optional) ---
    # `variants` always starts with the original query; the rewriter
    # adds N alternative phrasings. With rewriting off we get a one-
    # element list and the loop below collapses to the pre-Phase-10
    # behavior exactly.
    # Effort profile (AGENT_EFFORT_LEVELS): variants come from the
    # request's profile when one is active; the env value otherwise.
    # rewrite_variants == 0 must skip the rewrite LLM CALL entirely,
    # not call the rewriter for zero variants — the whole point of a
    # 0-variant profile is saving that round trip.
    _profile = active_effort_profile()
    if rewrite:
        num_variants = (
            _profile.rewrite_variants
            if _profile is not None
            else int(settings.SEARCH_ENGINE.get("RAG_REWRITE_NUM_VARIANTS", 3))
        )
    else:
        num_variants = 0
    tiered = mode == "typeahead"
    # Container names (MIP-839): matched for the people who may see them. Not
    # in eval, which stays raw BM25 + vector + RRF. Resolved here, on this
    # thread, because it reads the database.
    context_terms = None if mode == "eval" else _viewer_acl_terms(team_id, user_id)
    lane_args = dict(
        client=client,
        index=index,
        base_filter=base_filter,
        pool_size=pool_size,
        use_vector=use_vector,
        for_agent=for_agent,
        ef_search=ef_search,
        tiered=tiered,
        context_terms=context_terms,
    )
    first_lane_pool: Optional[ThreadPoolExecutor] = None
    first_lane: Optional[Future] = None
    if num_variants > 0:
        from origin.search_engine.query_rewriter import rewrite_query  # noqa: PLC0415

        # The rewrite is an LLM call (seconds), and the original query's own
        # lanes don't depend on it, so start them now and let them run under
        # it (MIP-843). `rewrite_query` always returns the original first.
        first_lane_pool = ThreadPoolExecutor(max_workers=1)
        first_lane = first_lane_pool.submit(
            contextvars.copy_context().run, _variant_runner(**lane_args), query
        )
        try:
            with _timed(_stage_ms, "rewrite"):
                variants = rewrite_query(query, num_variants=num_variants)
        except BaseException:
            first_lane_pool.shutdown(wait=False)
            raise
    else:
        variants = [query]

    # --- Run keyword + vector for each variant, then merge ---
    # We RRF-fuse each variant independently (so two-lane scoring stays
    # well-calibrated per variant) and SUM the per-variant scores at
    # the chunk level. Chunks that surface for multiple variants get
    # extra weight, which is exactly the boost rewriting should give.
    # Lexical tiers are a Spotlight (typeahead) ordering. The agent and
    # eval modes keep plain RRF, so the agent's grounding and the
    # retrieval suite's numbers don't move with it.
    with _timed(_stage_ms, "retrieve"):
        try:
            fused = _multi_variant_fuse(
                variants=variants,
                first_result=first_lane if variants and variants[0] == query else None,
                **lane_args,
            )
        finally:
            if first_lane_pool is not None:
                first_lane_pool.shutdown(wait=False)
    if budget is not None and budget.unavailable:
        raise SearchUnavailable()

    # --- v2: chunk-type-aware reweighting ---
    # Multiply each chunk's RRF score by its chunk_type's weight
    # (see `_MODE_CONFIG[mode].chunk_type_weights`). Lets the
    # typeahead mode favour raw chunks (literal-keyword hits) and the
    # ai_search mode favour LLM-curated summaries without changing the
    # underlying schema or requiring a reindex.
    if chunk_type_weights:
        for hit in fused:
            ct = (hit.get("source") or {}).get("chunk_type")
            weight = chunk_type_weights.get(ct, 1.0) if ct else 1.0
            if weight != 1.0:
                hit["score"] *= weight

    # --- Mentions v2: soft boost for mention-matched chunks ---
    # Applied at the same chunk-level seam as the reweights above so it
    # composes with (rather than overrides) the reranker downstream.
    # Inactive whenever the boost lists are empty — i.e. on every
    # non-mention call path — so existing behavior is byte-identical.
    if (boost_person_ids or boost_entity_ids or boost_project_ids) and settings.SEARCH_ENGINE.get(
        "RAG_MENTION_BOOST", True
    ):
        fused = _apply_mention_boost(
            fused,
            person_ids=boost_person_ids or [],
            entity_ids=boost_entity_ids or [],
            project_ids=boost_project_ids or [],
            weight=float(settings.SEARCH_ENGINE.get("RAG_MENTION_BOOST_WEIGHT", 1.5)),
        )

    # --- Phase 6: freshness multiplier + text-hash dedup ---
    # Both are no-ops when their settings are at the disable values
    # (half_life=0, dedup_by_hash=false), so the default path matches
    # the pre-Phase-6 behavior exactly. `apply_freshness_flag` is the
    # per-mode kill switch — `mode="eval"` disables it to keep the
    # offline retrieval-quality harness deterministic.
    half_life = float(settings.SEARCH_ENGINE.get("RAG_FRESHNESS_HALF_LIFE_DAYS", 0) or 0)
    if apply_freshness_flag and half_life > 0:
        fused = _apply_freshness(fused, half_life_days=half_life)
    if settings.SEARCH_ENGINE.get("RAG_DEDUP_BY_HASH"):
        fused = _dedup_by_text_hash(fused)
    # Freshness can re-order; re-sort once before grouping so the
    # "first occurrence wins" rule in `_group_by_entity` still picks
    # the best chunk per entity by the new score.
    fused.sort(key=lambda x: x["score"], reverse=True)

    # --- Group by entity ---
    grouped = _group_by_entity(
        fused, for_agent=for_agent, max_chunks_per_entity=max_chunks_per_entity
    )

    # --- Sort, apply relevance threshold, truncate to limit. ---
    grouped.sort(key=lambda x: x["score"], reverse=True)

    # --- Milestone backing-task mirror (always on) ---
    # A milestone is a MilestoneMaster row PLUS a backing TaskMaster row
    # with `is_milestone=True`, and `task_chunker` indexes that backing
    # row as an ordinary `task`. So a milestone could surface with the
    # "Task" subtitle and assignment icon instead of "Milestone" and the
    # flag. Resolved here, before the threshold and the `[:limit]` cut,
    # so dropping a mirror frees a slot for a real result. Runs ahead of
    # the title-based collapse below because `MilestoneMaster.task_id`
    # is an exact link — that should win over a title heuristic — and
    # unconditionally, because this is an internal artifact leaking into
    # the UI rather than a ranking-quality experiment.
    grouped = resolve_milestone_mirrors(grouped)

    # --- Mirror-entity collapse (quality round 2, flag-gated) ---
    # The workspace mints several entities that MIRROR one another with
    # the same display title: a project's PM channel is named after the
    # project, a thread inherits its channel's title, a milestone's
    # backing task shares its title, a DM is titled after the other
    # person. On content queries these mirrors crowd the top-N with
    # rows that all read identically (observed: "Q2 Roadmap · …" THREE
    # times in one top-5 — project + channel + thread — pushing the
    # actual gold below the cut). Collapse keeps the highest-ranked
    # representative per (normalized title) ACROSS entity types;
    # same-type rows with equal titles survive, since two tasks
    # legitimately named alike are distinct results. This is entity
    # ASSEMBLY (like _group_by_entity), not a relevance overlay, so it
    # applies in eval mode too — the retrieval suite measures it.
    if settings.SEARCH_ENGINE.get("RAG_COLLAPSE_MIRROR_RESULTS"):
        grouped = _collapse_mirror_entities(grouped)

    pre_threshold = grouped  # keep the un-cut ranking for the floor restore
    grouped = _apply_relevance_threshold(grouped, min_score_ratio, min_score)

    # --- Phase 1.2: per-entity-type representation floor (flag-gated) ---
    # Off by default. When on, ensures the result set contains the
    # top-ranked entity of each type that existed in the pre-threshold
    # ranking. Counteracts the "task crowds out a strong chat" failure
    # where threshold ratio cuts a legitimate #2/#3 hit just because
    # the #1 hit is a different type with much higher score.
    if settings.SEARCH_ENGINE.get("RAG_REPRESENTATION_FLOOR") and pre_threshold:
        grouped = _apply_representation_floor(grouped, pre_threshold)

    if tiered:
        grouped = _apply_lexical_tiers(grouped, pre_threshold, short=_is_short_query(query))

    # --- Phase 6: optional rerank stage (LLM judge or Cohere, flag-gated) ---
    # Off by default. When on, dispatched via RAG_RERANKER_PROVIDER
    # to either the LLM judge or Cohere v2 Rerank. Reranker module
    # falls back to pre-rerank order on any error.
    #
    # `RAG_RERANK_LOCK_TOP_N` (default 0 = disabled) lets us protect
    # the top-N RRF hits from being reshuffled by the semantic
    # reranker. A/B on this suite showed that any semantic reranker
    # applied to the *whole* result set wins on paraphrase queries but
    # regresses on exact-phrase queries (RRF's already-confident top
    # hits get displaced by semantically-richer-but-less-precise
    # candidates). Locking the top-N from RRF preserves those wins
    # while still letting the reranker fix the noisy tail.
    # Overlay guard: NEVER rerank in typeahead mode (the reranker makes an
    # LLM call — seconds — incompatible with the sub-100 ms Cmd-K budget),
    # and only when `overlays_enabled` (ai_search by default; eval mode is
    # raw unless the case opts in via `overlays: true`, so the offline
    # retrieval numbers measure BM25 + vector + RRF, not the production
    # overlay stack). Flipping RAG_USE_RERANKER on by default (Q2.1, backed
    # by measured +0.118 recall on the agent path) therefore taxes neither
    # the as-you-type surface nor the eval baseline.
    # Effort gate rides ON TOP of the env flag: the profile can turn
    # the reranker off for a leaner effort, but never on where
    # RAG_USE_RERANKER is globally off (None profile = env behavior).
    _rerank_profile = active_effort_profile()
    if (
        settings.SEARCH_ENGINE.get("RAG_USE_RERANKER")
        and (_rerank_profile is None or _rerank_profile.use_reranker)
        and grouped
        and mode != "typeahead"
        and overlays_enabled
    ):
        from origin.search_engine.reranker import rerank  # noqa: PLC0415

        input_k = int(settings.SEARCH_ENGINE.get("RAG_RERANK_INPUT_K", 20))
        output_k = int(settings.SEARCH_ENGINE.get("RAG_RERANK_OUTPUT_K", 10))
        lock_top_n = int(settings.SEARCH_ENGINE.get("RAG_RERANK_LOCK_TOP_N", 0))
        lock_top_n = max(0, min(lock_top_n, len(grouped)))

        # Score fusion (D2) is the SOFT form of the hard top-N lock —
        # it blends RRF + reranker relevance across the whole candidate
        # set rather than freezing a head. When fusion is on, bypass the
        # lock and fuse the whole set (the reranker module does the blend
        # internally; see RAG_RERANK_FUSION).
        fusion_on = settings.SEARCH_ENGINE.get("RAG_RERANK_FUSION", False)

        if lock_top_n > 0 and not fusion_on and len(grouped) > lock_top_n:
            # Lock the top-N RRF hits; rerank only the tail. Final
            # output = locked head + reranked tail (deduped, capped
            # at output_k).
            head = grouped[:lock_top_n]
            tail = grouped[lock_top_n:]
            # Effective input_k for the tail-only rerank — the locked
            # head doesn't count toward the model's input budget.
            tail_input_k = max(0, input_k - lock_top_n)
            tail_output_k = max(0, min(output_k, limit) - lock_top_n)
            with _timed(_stage_ms, "rerank"):
                reranked_tail = (
                    rerank(
                        query=query,
                        entities=tail,
                        input_k=tail_input_k,
                        output_k=tail_output_k,
                    )
                    if tail_output_k > 0 and tail_input_k > 0
                    else []
                )
            grouped = head + reranked_tail
        else:
            with _timed(_stage_ms, "rerank"):
                grouped = rerank(
                    query=query,
                    entities=grouped,
                    input_k=input_k,
                    output_k=min(output_k, limit),
                )

    # --- GraphRAG: fuse the relationship graph into ranking (Q2.4 / A1). ---
    # After hybrid retrieval, pull in one-hop TaskDependency neighbors of the
    # top task hits and inject them with a decayed score, so a relational
    # query ("what's blocked by the framer-motion spike?") surfaces the
    # graph-related task even when it shares no text with the query. Skipped
    # on typeahead (its sub-100 ms budget can't afford the extra DB+OS round
    # trip) and when overlays are disabled (eval mode stays raw unless the
    # case opts in); flag-gated. ACL is automatic — neighbors are fetched
    # through the same acl_user_ids filter as everything else.
    if (
        settings.SEARCH_ENGINE.get("RAG_GRAPH_EXPANSION")
        and mode != "typeahead"
        and overlays_enabled
        and grouped
    ):
        with _timed(_stage_ms, "graph"):
            grouped = _graph_expand(
                grouped,
                team_id=team_id,
                user_id=user_id,
                for_agent=for_agent,
                client=client,
                index=index,
                exclude_project_ids=exclude_project_ids,
            )

    # --- Display-id lookup (MIP-739): "MIP-739" pins that task first. ---
    # A task's id isn't in its text, so the lanes above can't find it (the
    # standard analyzer splits it into "mip" + "739"). Not in eval mode,
    # which stays raw BM25 + vector + RRF.
    if mode != "eval":
        grouped = _pin_display_id_matches(
            grouped,
            query,
            client=client,
            index=index,
            base_filter=base_filter,
            for_agent=for_agent,
            team_id=team_id,
            user_id=user_id,
        )

    # --- Note containers (MIP-839): the path, for those who may see it. ---
    # Before the cut: every row, pinned or not, drops the private fields.
    _finalize_context(grouped, _viewer_acl_terms(team_id, user_id), user_id)

    # --- Result text (MIP-836): the matched part of the chunk. ---
    # After the rerank, which reads `snippet`; the agent shape keeps its own.
    _apply_match_snippets(grouped)

    # --- Final pass: friendly chat titles. ---
    # OpenSearch stores a viewer-agnostic placeholder for chats ("DM 9")
    # because a DM's name depends on who's looking. Resolve here so
    # every search consumer (typeahead, agent) sees the same friendly
    # name (partner / group / project name).
    from origin.search_engine.friendly_titles import apply_friendly_titles  # noqa: PLC0415

    final = grouped[:limit]
    apply_friendly_titles(final, user_id)
    mark_hits(final, user_id)

    _log_stage_timing(mode, _stage_ms, time.perf_counter() - _search_started, len(final))
    response = {"query": query, "results": final}
    if budget is not None and budget.degraded:
        response["degraded"] = True
    return response


def _variant_runner(
    *,
    client,
    index: str,
    base_filter: list[dict],
    pool_size: int,
    use_vector: bool,
    for_agent: bool,
    ef_search: int,
    tiered: bool,
    context_terms: Optional[list[str]],
):
    """The lanes of ONE query variant, as a function that is safe to run on a
    worker thread: keyword search and query embedding side by side, then vector
    search, fused with RRF. Returns `variant -> fused chunk list`.

    A worker thread that touched the ORM (the embedding's spend row) owns a
    connection of its own, so the wrapper closes it rather than leaving it to
    GC.
    """

    def embed_query(variant: str) -> list[float]:
        try:
            # Tagged so the cost report can separate query-time
            # embeds from index-time ones (purpose="index").
            with spend_purpose("embed_query"):
                return embed_one(variant)
        finally:
            db.connections.close_all()

    def run_variant(variant: str) -> list[dict]:
        # The embedding does not depend on the keyword lane, so it is asked for first
        # and awaited after (MIP-2733).
        embedder: Optional[ThreadPoolExecutor] = None
        if use_vector:
            embedder = ThreadPoolExecutor(max_workers=1)
            embedding = embedder.submit(contextvars.copy_context().run, embed_query, variant)
        try:
            keyword_hits = _run_keyword(
                client,
                index,
                variant,
                base_filter,
                pool_size,
                for_agent=for_agent,
                tiered=tiered,
                context_terms=context_terms,
            )
        except Exception as e:
            # MIP-2898: for Spotlight, a node that is slow or down costs this variant its
            # keyword hits, not the search. The agent (which is not told a result is partial),
            # eval mode and real errors still raise.
            if for_agent or not (isinstance(client, BudgetClient) and is_unavailable(e)):
                raise
            log.warning("Keyword search failed for a variant: %s", describe_exception(e))
            keyword_hits = []
        finally:
            # Also when the keyword lane failed: the embedding's cost row must be written
            # before the request that is metering it ends.
            if embedder is not None:
                embedder.shutdown(wait=True)
        vector_hits: list[dict] = []
        if use_vector:
            try:
                qvec = embedding.result()
                vector_hits = _run_vector(
                    client,
                    index,
                    qvec,
                    base_filter,
                    pool_size,
                    for_agent=for_agent,
                    ef_search=ef_search,
                )
            except Exception as e:  # noqa: BLE001 — degrade to keyword-only for this variant
                # Not the variant: it is the user's question (MIP-622).
                log.warning(
                    "Vector search failed for a variant, keyword-only: %s", describe_exception(e)
                )

        return _rrf_fuse(keyword_hits, vector_hits)

    def run_in_worker(variant: str) -> list[dict]:
        try:
            return run_variant(variant)
        finally:
            db.connections.close_all()

    return run_in_worker


def _multi_variant_fuse(
    *,
    variants: list[str],
    client,
    index: str,
    base_filter: list[dict],
    pool_size: int,
    use_vector: bool,
    for_agent: bool,
    ef_search: int,
    tiered: bool = False,
    context_terms: Optional[list[str]] = None,
    first_result: Optional[Future] = None,
) -> list[dict]:
    """Run keyword + vector for each variant and merge into one ranked list.

    Per-variant: `_run_keyword` + `_run_vector` (if enabled) → `_rrf_fuse`.
    Across variants: chunk-level WEIGHTED score summation. The original
    query (index 0 in `variants`) contributes at a higher weight than
    LLM-generated rewrites because it carries the user's actual intent;
    rewrites are aids that can drift on-topic-but-off-meaning. Without
    this weighting, an exact-phrase match against the original (e.g.
    "competitor analysis" → task titled "Competitor analysis") gets
    crowded out by RRF noise from variant-only hits.

    Weight is `RAG_REWRITE_ORIGINAL_WEIGHT` (default 2.0); each
    variant contributes weight 1.0. With weight 1.0 the behavior is
    byte-identical to the un-weighted Phase-10 path. Single-variant
    case (`len(variants) == 1`) is unaffected by weighting.
    """
    original_weight = float(settings.SEARCH_ENGINE.get("RAG_REWRITE_ORIGINAL_WEIGHT", 2.0))

    run_variant = _variant_runner(
        client=client,
        index=index,
        base_filter=base_filter,
        pool_size=pool_size,
        use_vector=use_vector,
        for_agent=for_agent,
        ef_search=ef_search,
        tiered=tiered,
        context_terms=context_terms,
    )

    # Each variant is an embedding call plus two OpenSearch queries, and they
    # are independent, so they run side by side (MIP-843: four embeddings one
    # after another were about a third of an agent search). The merge below
    # still walks the results in variant order, so scores are summed in the
    # same order and the ranking is identical to the sequential loop. Each
    # worker runs in a copy of this thread's context, which carries the spend
    # attribution and the LLM choice.
    #
    # `first_result` is the original query's lanes, already started by the
    # caller while the rewrite LLM call was still running (they don't depend
    # on it); only the rewrites are run here.
    rest = variants[1:] if first_result is not None else variants
    with ThreadPoolExecutor(max_workers=max(1, len(rest))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, run_variant, v) for v in rest]
        results = [f.result() for f in futures]
    per_variant = ([first_result.result()] if first_result is not None else []) + results

    chunks_by_id: dict[str, dict] = {}
    for idx, variant_fused in enumerate(per_variant):
        weight = original_weight if idx == 0 else 1.0
        for hit in variant_fused:
            cid = hit["chunk_id"]
            weighted_score = hit["score"] * weight
            existing = chunks_by_id.get(cid)
            if existing is None:
                # First time we see this chunk — keep the dict, but
                # store the weighted score so subsequent merges are on
                # equal footing.
                copied = dict(hit)
                copied["score"] = weighted_score
                chunks_by_id[cid] = copied
                continue
            # Same chunk surfaced for a previous variant. Add the
            # weighted RRF contribution and keep best (lowest) lane
            # ranks for the UI's debug fields.
            existing["score"] += weighted_score
            existing["keyword_rank"] = _min_rank(
                existing.get("keyword_rank"), hit.get("keyword_rank")
            )
            existing["vector_rank"] = _min_rank(existing.get("vector_rank"), hit.get("vector_rank"))
            _merge_tier(existing, hit)
    return sorted(chunks_by_id.values(), key=lambda x: x["score"], reverse=True)


def _min_rank(a, b):
    """Lower rank is better; pick the smaller of two values, ignoring None."""
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _apply_freshness(hits: list[dict], *, half_life_days: float) -> list[dict]:
    """Multiply each hit's score by an exponential decay on `updated_at`.

    Formula: `score *= exp(-age_days / half_life_days)`. Result: a
    same-day update keeps its score; one half-life old loses half its
    score; chunks with no `updated_at` are left alone.

    Operates in place on the fused-chunk list and returns it for
    convenience.
    """
    now = datetime.now(timezone.utc)
    for hit in hits:
        ts_str = (hit.get("source") or {}).get("updated_at")
        if not ts_str:
            continue
        try:
            ts = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
        except ValueError:
            # Unparseable timestamp → don't penalize.
            continue
        age_days = max(0.0, (now - ts).total_seconds() / 86400.0)
        hit["score"] *= math.exp(-age_days / half_life_days)
    return hits


def _dedup_by_text_hash(hits: list[dict]) -> list[dict]:
    """Drop duplicate chunks by `text_hash`, keeping the highest score.

    Catches the case where identical content is indexed under multiple
    chunks — e.g. a note that quotes a chat message verbatim. Hits
    without a `text_hash` are passed through unchanged (we never merge
    two distinct chunks just because they happen to lack a hash).
    """
    seen: dict[str, dict] = {}
    out: list[dict] = []
    for hit in hits:
        text_hash = (hit.get("source") or {}).get("text_hash")
        if not text_hash:
            out.append(hit)
            continue
        existing = seen.get(text_hash)
        if existing is None:
            seen[text_hash] = hit
            out.append(hit)
        elif hit["score"] > existing["score"]:
            # Replace in-place: bump the score onto the kept hit so we
            # don't have to re-walk `out`.
            existing["score"] = hit["score"]
            existing["keyword_rank"] = hit.get("keyword_rank") or existing.get("keyword_rank")
            existing["vector_rank"] = hit.get("vector_rank") or existing.get("vector_rank")
    return out


def _collapse_mirror_entities(entities: list[dict]) -> list[dict]:
    """Same-title mirror collapse (see call site for the why).

    `entities` must already be sorted by score desc. Two rules:

    1. Cross-type: the first (highest-ranked) row of a given normalized
       title claims that title for its entity_type; later rows of OTHER
       types with the same title are dropped as mirrors (a project's PM
       channel, a milestone's backing task, a DM titled after the
       person). Later rows of the SAME type keep — equal titles within
       one type are genuinely distinct entities (two tasks both called
       "Fix flaky test").
    2. Chat surfaces: within entity_type "chat", rows sharing
       (chat_id, title) are surfaces of the SAME channel — the channel
       anchor plus its thread windows, which all inherit the channel's
       display title. Keep only the highest-ranked one. A thread that
       carries its OWN title, and two different channels that happen to
       share a name, both survive (different key).

    Untitled rows always pass through.
    """
    claimed_type: dict[str, str] = {}
    chat_surfaces: set[tuple[Any, str]] = set()
    out: list[dict] = []
    for e in entities:
        title = (e.get("title") or "").strip().lower()
        if not title:
            out.append(e)
            continue
        etype = e.get("entity_type") or ""
        owner = claimed_type.get(title)
        if owner is not None and owner != etype:
            continue  # lower-ranked cross-type mirror
        if etype == "chat":
            surface_key = (e.get("chat_id"), title)
            if surface_key in chat_surfaces:
                continue  # another surface of the same channel
            chat_surfaces.add(surface_key)
        if owner is None:
            claimed_type[title] = etype
        out.append(e)
    return out


def _apply_relevance_threshold(
    grouped: list[dict], min_score_ratio: float, min_score: float
) -> list[dict]:
    """Drop results that are weak in absolute or relative terms.

    `grouped` must already be sorted by score desc.

    Adaptive guard: when the threshold would leave fewer than
    `RAG_THRESHOLD_MIN_SURVIVORS` entities, we treat that as evidence
    the candidate set is already tight (small or low-confidence corpus
    for this query) and skip the cut entirely. The original bug this
    addresses: a query that surfaced one strong DM + two weaker hits
    saw all three cut because the strong DM made the ratio floor too
    high — leaving the user with zero results instead of three useful
    ones. Default min_survivors=3; setting 0 disables the guard.
    """
    if not grouped:
        return grouped
    top_score = grouped[0]["score"]
    relative_floor = top_score * min_score_ratio if min_score_ratio > 0 else 0.0
    floor = max(relative_floor, min_score)
    if floor <= 0:
        return grouped
    survivors = [g for g in grouped if g["score"] >= floor]

    min_survivors = int(settings.SEARCH_ENGINE.get("RAG_THRESHOLD_MIN_SURVIVORS", 3))
    if 0 < min_survivors and len(survivors) < min_survivors:
        # Keep the top-`min_survivors` un-cut so the consumer always
        # sees a usable set. They were ranked highest pre-threshold;
        # their absolute scores being low just means this query was
        # narrow, not that the matches are wrong.
        return grouped[:min_survivors]
    return survivors


def _apply_representation_floor(survivors: list[dict], pre_threshold: list[dict]) -> list[dict]:
    """Guarantee each entity type that had ANY match survives the cut.

    Walks `pre_threshold` (the un-cut, score-sorted ranking) for each
    entity type. If a type is missing from `survivors`, the highest-
    ranked entity of that type is appended back.

    Preserves the score order of `survivors`; restored entries land at
    the tail (they were already below the threshold so they shouldn't
    outrank the legitimate survivors, but they're better than zero
    representation for that type).
    """
    if not pre_threshold:
        return survivors

    present_types = {e.get("entity_type") for e in survivors}
    seen_ids = {(e.get("entity_type"), e.get("entity_id")) for e in survivors}
    out = list(survivors)
    for entity in pre_threshold:
        etype = entity.get("entity_type")
        if etype in present_types:
            continue
        key = (etype, entity.get("entity_id"))
        if key in seen_ids:
            continue
        out.append(entity)
        present_types.add(etype)
        seen_ids.add(key)
    return out


# Memory-lane exclusions per `agent_memory` level (UX tier model §6):
#   none — Genos remembers only the live conversation: no recall lane,
#          no collected team answers.
#   own  — + the user's own past conversations (the lane
#          `search_past_conversations` opts into).
#   team — + collected team answers (Spotlight typeahead's
#          "Previous answer" cards).
# Unknown levels are impossible here — `get_agent_memory` normalizes —
# but `.get(..., frozenset())` keeps even that failure permissive.
_MEMORY_LANE_EXCLUSIONS: dict[str, frozenset[str]] = {
    "none": frozenset({"conversation", "spotlight_answer"}),
    "own": frozenset({"spotlight_answer"}),
    "team": frozenset(),
}


def memory_exclude_lanes(user_id: str) -> frozenset[str]:
    """The /search/ entry point's tier-driven `exclude_lanes` value.

    ONLY for user-facing search — the agent's `search_knowledge_base`
    pins both lanes regardless of tier (grounding never recalls), and
    `search_past_conversations` must never pass this (its lane gate is
    the tool being undeclared at `agent_memory == "none"`).
    """
    return _MEMORY_LANE_EXCLUSIONS.get(get_agent_memory(user_id), frozenset())


# --------------------------------------------------------------------------- #
# Internal helpers                                                            #
# --------------------------------------------------------------------------- #


# Seconds a membership verdict may be reused inside `_build_filter`.
_GUEST_CACHE_TTL = 30


@lru_cache(maxsize=512)
def _is_member_cached(team_id: str, user_id: str, bucket: int) -> bool:
    from origin.views.utils.scope_guards import is_team_member

    return is_team_member(team_id, user_id)


def _may_match_team_sentinel(team_id, user_id) -> bool:
    """May this searcher match the `team:<id>` ACL sentinel?

    Only a real member of the team. The question is asked in exactly that
    direction on purpose. It used to be asked as "is this person a guest",
    which meant "do they hold a `ProjectMembers` row here" — true of a
    project guest, but FALSE of someone let into the team's chat or a
    shared note folder by a cross-team grant, who holds no project row at
    all. Those people would have been handed the sentinel, and with it
    every public Team Notes folder in a company they do not work for.
    Membership is the property the sentinel actually stands for, so it is
    the property to check.

    One indexed `exists()`, memoised for a few seconds because
    `_build_filter` runs on every lane of every search and the answer
    changes only when someone's membership does. The `bucket` argument is
    what expires the cache: the current time floored to
    `_GUEST_CACHE_TTL`, so a new member misses public-folder hits for at
    most that long — the direction worth erring in.
    """
    if not team_id or not user_id:
        return False
    # Ids that are not UUIDs at all never reach the membership question.
    # They name no team, so the `{"term": {"team_id": ...}}` clause beside
    # this one already matches nothing and the sentinel is inert — while
    # answering "not a member" here would make every caller that only
    # checks the filter's SHAPE (several suites do, without a database)
    # depend on DB-valid ids.
    try:
        uuid.UUID(str(team_id))
        uuid.UUID(str(user_id))
    except (ValueError, TypeError, AttributeError):
        return True
    try:
        bucket = int(time.time() // _GUEST_CACHE_TTL)
        return _is_member_cached(str(team_id), str(user_id), bucket)
    except (DjangoValidationError, ValueError, TypeError):
        return False
    except Exception:  # noqa: BLE001 — a search must not 500 on this
        # Fail closed: dropping the sentinel only loses public-Team-Notes
        # hits, whereas keeping it on a wrong verdict would show an
        # outsider the team wiki.
        log.warning("membership lookup failed for team=%s user=%s", team_id, user_id)
        return False


def _viewer_acl_terms(team_id: str, user_id: str) -> list[str]:
    """What this searcher may match in an ACL field: their own id and, for
    a member of the team, the `team:<id>` sentinel."""
    terms = [user_id]
    if _may_match_team_sentinel(team_id, user_id):
        terms.append(f"team:{team_id}")
    return terms


# The index rows of a chat's messages. A note on a chat also carries its `chat_id`, and belongs
# to the team it was filed under.
_CHAT_ENTITY_TYPES = ("chat", "thread_summary")


def _chats_of_other_teams(team_id, user_id) -> list[str]:
    """`channel_scope.chats_filed_elsewhere`, for a search: none where an id is no UUID,
    and none where the lookup fails."""
    try:
        uuid.UUID(str(team_id))
        uuid.UUID(str(user_id))
    except ValueError:
        return []
    from origin.services.channel_scope import chats_filed_elsewhere  # noqa: PLC0415

    try:
        return chats_filed_elsewhere(str(team_id), str(user_id))
    except Exception:  # noqa: BLE001 — the team's own rows are still searched
        log.warning("shared chat lookup failed for team=%s user=%s", team_id, user_id)
        return []


# The index rows of a project that a team it is shared with can open: its tasks (their comments
# are on them) and milestones, and the notes on its tasks (`_NOTE_ENTITY_TYPES`, note_type task).
_PROJECT_ENTITY_TYPES = ("task", "milestone")
_NOTE_ENTITY_TYPES = ("note", "note_summary")


def _projects_of_other_teams(team_id, user_id) -> dict[str, list[int]]:
    """`scope_guards.shared_projects_by_team`, for a search: none where an id is no UUID,
    and none where the lookup fails."""
    try:
        uuid.UUID(str(team_id))
        uuid.UUID(str(user_id))
    except ValueError:
        return {}
    from origin.views.utils.scope_guards import shared_projects_by_team  # noqa: PLC0415

    try:
        return shared_projects_by_team(str(user_id), str(team_id))
    except Exception:  # noqa: BLE001 — the team's own rows are still searched
        log.warning("shared project lookup failed for team=%s user=%s", team_id, user_id)
        return {}


def _shared_project_rows(owner_team_id: str, project_ids: list[int]) -> dict:
    """The rows of one team's shared projects. A task note is listed on its task, so a note on
    no task is not among them, nor is a row filed under any other team."""
    project_rows = {"terms": {"entity_type": list(_PROJECT_ENTITY_TYPES)}}
    task_notes = {
        "bool": {
            "filter": [
                {"terms": {"entity_type": list(_NOTE_ENTITY_TYPES)}},
                {"term": {"note_type": "task"}},
                {"exists": {"field": "task_id"}},
            ]
        }
    }
    return {
        "bool": {
            "filter": [
                {"term": {"team_id": owner_team_id}},
                {"terms": {"project_id": [str(p) for p in project_ids]}},
                {"bool": {"should": [project_rows, task_notes], "minimum_should_match": 1}},
            ]
        }
    }


def _team_clause(team_id, user_id, entity_types: Optional[list[str]]) -> dict:
    """The rows that are searched in `team_id`: those filed under it, and those the searcher can
    open there while they are filed under another team: the messages of chats
    (`channel_scope.chats_filed_elsewhere`), and the tasks, milestones and task notes of shared
    projects (`scope_guards.shared_projects_by_team`). The access list is asked of all of them."""
    own = {"term": {"team_id": team_id}}
    wanted = set(entity_types or ())
    theirs: list[dict] = []
    if not wanted or wanted & set(_CHAT_ENTITY_TYPES):
        chats = _chats_of_other_teams(team_id, user_id)
        if chats:
            theirs.append(
                {
                    "bool": {
                        "filter": [
                            {"terms": {"chat_id": chats}},
                            {"terms": {"entity_type": list(_CHAT_ENTITY_TYPES)}},
                        ]
                    }
                }
            )
    if not wanted or wanted & {*_PROJECT_ENTITY_TYPES, *_NOTE_ENTITY_TYPES}:
        projects = _projects_of_other_teams(team_id, user_id)
        theirs += [_shared_project_rows(owner, ids) for owner, ids in sorted(projects.items())]
    if not theirs:
        return own
    return {"bool": {"should": [own, *theirs], "minimum_should_match": 1}}


def _build_filter(
    team_id: str,
    user_id: str,
    entity_types: Optional[list[str]],
    date_from: Optional[str],
    date_to: Optional[str],
    mode: Optional[SearchMode] = None,
    person_id: Optional[str] = None,
    chat_retention_cutoff: Optional[str] = None,
    conversation_retention_cutoff: Optional[str] = None,
    project_ids: Optional[list[str]] = None,
    milestone_ids: Optional[list[str]] = None,
    exclude_lanes: Optional[frozenset[str]] = None,
    exclude_project_ids: Optional[list[str]] = None,
    note_tags: Optional[list[str]] = None,
    chat_ids: Optional[list[str]] = None,
) -> list[dict]:
    # `acl_user_ids` holds user ids plus, for content readable by the
    # whole team (a public Team Notes folder), a `team:<team_id>`
    # SENTINEL. Matching the sentinel here is what keeps a public
    # folder's chunks from having to carry one entry per member.
    #
    # An OUTSIDER must not match it — neither a project guest nor someone
    # a cross-team grant let into one chat or one folder. The sentinel
    # means "any member of this team", and a public Team Notes folder
    # grants EDITOR to every team member, so matching here would hand the
    # whole team wiki to someone outside the company. Their own reachable
    # content still matches on `user_id`, which is how a shared project's
    # tasks, an external chat and a shared folder reach them.
    acl_terms = _viewer_acl_terms(team_id, user_id)

    filt: list[dict] = [
        _team_clause(team_id, user_id, entity_types),
        {"terms": {"acl_user_ids": acl_terms}},
    ]
    if person_id:
        # Person-scoped search (mentions v2): only chunks authored by,
        # assigned to, or owned by this member. OR across the three
        # member fields because each chunk family populates a different
        # one (chat_message → author_id; task chunks → task_assignee_id;
        # note chunks → note_owner_id). Composes into both the keyword
        # and vector lanes like every other clause here.
        filt.append(
            {
                "bool": {
                    "should": [
                        {"term": {"author_id": person_id}},
                        {"term": {"task_assignee_id": person_id}},
                        {"term": {"note_owner_id": person_id}},
                    ],
                    "minimum_should_match": 1,
                }
            }
        )
    if entity_types:
        filt.append({"terms": {"entity_type": entity_types}})
    else:
        # Default-search exclusions. Both are reachable only when a caller
        # opts in explicitly via `entity_types`:
        #   * conversation     — the per-user Q2.3 memory lane (private; the
        #                         `search_past_conversations` tool opts in).
        #   * spotlight_answer  — collected team answers. Surfaced in Spotlight
        #                         typeahead, but kept OUT of agent grounding
        #                         (ai_search / eval) so a past answer can't feed
        #                         back into a new answer (answer→grounding loop).
        excluded = ["conversation"]
        if mode != "typeahead":
            # Folders (MIP-841) are a Spotlight destination: a folder hit
            # has no body to ground an answer on, and `list_note_folders`
            # is the agent's way to read the tree.
            excluded += ["spotlight_answer", "note_folder"]
        filt.append({"bool": {"must_not": [{"term": {"entity_type": et}} for et in excluded]}})
    if exclude_lanes:
        # UNCONDITIONAL lane exclusion (UX tier model §6). The default
        # exclusions above live in the `else` branch, which an explicit
        # `entity_types` request bypasses — that bypass is exactly how
        # `search_past_conversations` opts into its lane, so it must
        # stay. This clause is the one a caller cannot tunnel under:
        # tier memory gates and the agent grounding guard compose here
        # regardless of what `entity_types` asks for.
        filt.append(
            {"bool": {"must_not": [{"term": {"entity_type": et}} for et in sorted(exclude_lanes)]}}
        )
    if exclude_project_ids:
        # Soft-deleted projects (MIP-1621): everything indexed under one is as gone as the
        # project, in the query itself so it also narrows `limit` and the counts. Added only
        # when there is one, so a search that has none builds the filter it always built.
        filt.append(
            {
                "bool": {
                    "must_not": [{"terms": {"project_id": [str(p) for p in exclude_project_ids]}}]
                }
            }
        )
    if project_ids:
        # Project scoping (Spotlight's project filter). A plain `terms`
        # clause, so chunks with NO `project_id` are excluded — DMs/GMs,
        # personal notes and todos aren't "content in a project" and the
        # user picked specific projects. Composes with `entity_types`:
        # Tasks + project P narrows to that project's tasks.
        #
        # Deliberately a filter and not a boost — see the `project_ids`
        # note in `search()`'s docstring for why both exist.
        filt.append({"terms": {"project_id": [str(p) for p in project_ids]}})
    folded_tags = normalise_note_tags(note_tags)
    if folded_tags:
        # Note tags (MIP-3277): a note carrying ANY of the names. Only note chunks have the
        # field, so this keeps notes and nothing else; it composes with the ACL filter above,
        # so a tag never reaches a note the viewer cannot read.
        filt.append({"terms": {"note_tags": folded_tags}})
    if chat_ids:
        # One chat's content (MIP-3747). The ACL filter above still applies.
        filt.append({"terms": {"chat_id": [str(c) for c in chat_ids]}})
    if milestone_ids:
        # Milestone scoping (MIP-797): the tasks filed under it (and their
        # comments: `task_milestone_id` is on every task chunk, the milestone's
        # own backing row included) plus the milestone's own chunk. A task
        # attached to a milestone by `parent_task_id` alone has no
        # `task_milestone_id` and is not matched. Like `project_ids` this is a
        # FILTER, applied in the query so it also narrows `limit`.
        ids = [str(m) for m in milestone_ids]
        filt.append(
            {
                "bool": {
                    "should": [
                        {"terms": {"task_milestone_id": ids}},
                        {"terms": {"entity_id": [f"milestone:{m}" for m in ids]}},
                    ],
                    "minimum_should_match": 1,
                }
            }
        )
    if date_from or date_to:
        rng: dict = {}
        if date_from:
            rng["gte"] = date_from
        if date_to:
            rng["lte"] = date_to
        filt.append({"range": {"updated_at": rng}})
    if chat_retention_cutoff:
        # Viewer-tier retention (ISO cutoff computed in Python by the
        # caller — no OpenSearch date-math ambiguity): hide chat-family
        # chunks older than the viewer's message-history window. Clause
        # reads "NOT a chat-family chunk OR recent enough". Chat chunks
        # stamp `created_at = ts_sent_at` (chat_chunker), matching the
        # REST read-path filter exactly. `thread_summary` chunks carry
        # their own regeneration `created_at` — a freshly regenerated
        # summary of old messages can still surface a coarse digest;
        # accepted for v1 (documented in SUBSCRIPTION_TIERS.md).
        filt.append(
            {
                "bool": {
                    "should": [
                        {
                            "bool": {
                                "must_not": [{"terms": {"entity_type": ["chat", "thread_summary"]}}]
                            }
                        },
                        {"range": {"created_at": {"gte": chat_retention_cutoff}}},
                    ],
                    "minimum_should_match": 1,
                }
            }
        )
    if conversation_retention_cutoff:
        # Agent-history retention (§6.3): "NOT a conversation chunk OR
        # recent enough" — same shape as the chat clause above; the
        # anchor rationale lives at the `search()` call site.
        filt.append(
            {
                "bool": {
                    "should": [
                        {"bool": {"must_not": [{"term": {"entity_type": "conversation"}}]}},
                        {"range": {"updated_at": {"gte": conversation_retention_cutoff}}},
                    ],
                    "minimum_should_match": 1,
                }
            }
        )
    return filt


# The three per-chunk member fields a person can be linked through.
# Populated by the chunkers as: chat_message chunks → author_id;
# every task chunk (incl. comments) → task_assignee_id; note chunks +
# note summaries → note_owner_id.
_PERSON_FIELDS = ("author_id", "task_assignee_id", "note_owner_id")


def _apply_mention_boost(
    fused: list[dict],
    *,
    person_ids: list[str],
    entity_ids: list[str],
    project_ids: list[str],
    weight: float,
) -> list[dict]:
    """Mentions v2 — multiply the fused score of chunks matching a
    user-provided @/# mention.

    Pure function over the chunk-level hit list (same contract as
    `_apply_freshness`): mutates `hit["score"]` in place and returns the
    list. A hit matches when its source carries one of `person_ids` in
    any member field, OR its `entity_id` is in `entity_ids`, OR its
    `related_entity_ids` intersects `entity_ids` (so a mentioned task
    also lifts the notes/threads that reference it), OR its `project_id`
    is in `project_ids` (a mentioned project lifts everything indexed
    under it: tasks + comments, task notes, PM-chat messages,
    milestones). The multiplier is applied AT MOST ONCE per hit — a
    chunk that is both Bob-authored and about the mentioned task doesn't
    compound.

    The caller re-sorts after the multiplier block, so ordering is
    handled there.
    """
    if not fused or weight == 1.0 or (not person_ids and not entity_ids and not project_ids):
        return fused
    persons = set(person_ids)
    entities = set(entity_ids)
    projects = set(project_ids)
    for hit in fused:
        src = hit.get("source") or {}
        matched = any(src.get(f) in persons for f in _PERSON_FIELDS) if persons else False
        if not matched and entities:
            matched = src.get("entity_id") in entities or bool(
                entities.intersection(src.get("related_entity_ids") or ())
            )
        if not matched and projects:
            matched = src.get("project_id") in projects
        if matched:
            hit["score"] *= weight
    return fused


# Trailing `:msg:<id>` on a chat_message chunk's id. Used to surface
# the matched message id to the frontend so Spotlight can deep-link to
# the exact message bubble. Matches both main-channel
# (`chat:dm:<uuid>:msg:<uuid>`) and in-thread
# (`chat:dm:<uuid>:thread:<uuid>:msg:<uuid>`) message chunks; anchor
# chunks (`...:anchor:<uuid>`) and thread-window chunks (`...:window`)
# don't match, which is what we want — an anchor id refers to the
# thread-root message which doesn't map cleanly to a reply URL, and
# windows aggregate many messages.
#
# The id is the v3 `Message.id` UUID ([0-9a-fA-F-]); the legacy numeric
# form is a subset of this class, so the pattern stays back-compatible.
_CHAT_MSG_ID_RE = re.compile(r":msg:([0-9a-fA-F-]+)$")


def _extract_chat_message_id(chunk_id: str | None, chunk_type: str | None) -> str | None:
    """Pull the message id from a chat_message chunk's id, or None.
    See `_CHAT_MSG_ID_RE` for the formats this recognises.
    """
    if chunk_type != "chat_message" or not chunk_id:
        return None
    m = _CHAT_MSG_ID_RE.search(chunk_id)
    return m.group(1) if m else None


_HIGHLIGHT_PRE = "\x02"
_HIGHLIGHT_POST = "\x03"
# Matches one analyzer-marked term inside the highlight response, e.g.
# "\x02running\x03". Control chars are used instead of `<em>` so we
# can't collide with literal `<em>` substrings in user-generated text.
_HIGHLIGHT_TERM_RE = re.compile(rf"{_HIGHLIGHT_PRE}(.*?){_HIGHLIGHT_POST}", re.DOTALL)


def _extract_matched_terms(highlight: Optional[dict]) -> list[str]:
    """Pull the unique analyzer-matched terms (stemmed/synonym forms
    included) out of an OpenSearch hit's `highlight` block. Returned
    lowercased and sorted longest-first so the frontend regex alternation
    gives longer tokens priority over their prefixes.
    """
    if not highlight:
        return []
    seen: set[str] = set()
    for fragments in highlight.values():
        if not isinstance(fragments, list):
            continue
        for frag in fragments:
            if not frag:
                continue
            for term in _HIGHLIGHT_TERM_RE.findall(frag):
                cleaned = term.strip().lower()
                if cleaned:
                    seen.add(cleaned)
    return sorted(seen, key=len, reverse=True)


# The result row shows the part of the chunk that matched (MIP-836), not the
# first 280 characters `snippet_text` was fixed to at index time. The keyword
# query already highlights `search_text` as a whole (`number_of_fragments: 0`),
# so the marked text is in the response: window it here, with the analyzer's
# own idea of a match (stems, prefixes, Japanese tokens), and no reindex.
_MATCH_SNIPPET_CHARS = 250
_MATCH_SNIPPET_PAD = 30  # context kept before the first matched word
_MATCH_SNIPPET_DRIFT = 20  # how far a cut may move to land on a space
_MATCH_SNIPPET_MIN_TEXT = 280  # `make_snippet`'s cap: a shorter chunk is already whole


def _snap_to_space(text: str, pos: int) -> int:
    """Move a cut back to the nearest space within the drift; a run of CJK
    text with no space nearby is cut where it falls."""
    if pos <= 0 or pos >= len(text):
        return max(0, min(pos, len(text)))
    for i in range(pos, max(0, pos - _MATCH_SNIPPET_DRIFT), -1):
        if text[i - 1] == " ":
            return i
    return pos


def _match_snippet(highlight: Optional[dict]) -> Optional[str]:
    """The ~250 characters of a chunk's body around where the query matched,
    or None when the indexed top-of-body snippet already shows the match:
    vector-only hits (no highlight), a short chunk, or a match at the start.

    Returns plain text: the highlight markers are removed, and the frontend
    bolds the words from `matched_terms`.
    """
    if not highlight:
        return None
    best_text: Optional[str] = None
    best_spans: list[tuple[int, int]] = []
    for field, fragments in highlight.items():
        if not field.startswith("search_text") or not isinstance(fragments, list):
            continue
        for frag in fragments:
            if not frag:
                continue
            # Collapse whitespace the way `make_snippet` does; the markers
            # are control characters, so they survive it.
            marked = " ".join(frag.split())
            parts: list[str] = []
            spans: list[tuple[int, int]] = []
            pos = length = 0
            for m in _HIGHLIGHT_TERM_RE.finditer(marked):
                before = marked[pos : m.start()]
                parts.append(before)
                length += len(before)
                parts.append(m.group(1))
                spans.append((length, length + len(m.group(1))))
                length += len(m.group(1))
                pos = m.end()
            parts.append(marked[pos:])
            if len(spans) > len(best_spans):
                best_text, best_spans = "".join(parts), spans
    if not best_text or not best_spans or len(best_text) <= _MATCH_SNIPPET_MIN_TEXT:
        return None

    # The window holding the most matched words; the earliest on a tie.
    start, most = 0, 0
    for s_start, _ in best_spans:
        cand = max(0, s_start - _MATCH_SNIPPET_PAD)
        n = sum(1 for a, _b in best_spans if cand <= a < cand + _MATCH_SNIPPET_CHARS)
        if n > most:
            start, most = cand, n
    if start == 0:
        return None
    end = min(len(best_text), start + _MATCH_SNIPPET_CHARS)
    if end == len(best_text):
        start = max(0, end - _MATCH_SNIPPET_CHARS)
    start = _snap_to_space(best_text, start)
    if end < len(best_text):
        end = _snap_to_space(best_text, end)
    window = best_text[start:end].strip()
    if not window:
        return None
    return ("… " if start > 0 else "") + window + (" …" if end < len(best_text) else "")


# --------------------------------------------------------------------------- #
# Lexical tiers (Spotlight)                                                    #
# --------------------------------------------------------------------------- #
#
# `best_fields` scores each query word on its own (OR), and RRF weighs the
# keyword and vector lanes equally. Left alone, a long body holding the
# user's exact sentence falls out of the lane's pool behind short titles
# that share one of its words, and a vector-only neighbour can outrank a
# document containing every word typed. Each keyword hit therefore gets a
# tier, and Spotlight orders by it before score:
#
#   TIER_PHRASE     the exact phrase appears. Always returned, first.
#   TIER_ALL_WORDS  every query word appears (any fields).
#   TIER_SOME_WORDS some query words appear.
#   (no tier)       vector-only. Ranked after the lexical tiers for a short
#                   query; a long query keeps plain RRF after the pinned
#                   phrase hits, since meaning matters more there.
TIER_PHRASE = 0
TIER_ALL_WORDS = 1
TIER_SOME_WORDS = 2
_VECTOR_ONLY_RANK = 3

# "Short" is how people usually search: a word or a few. CJK text has no
# spaces between words, so it is measured in characters instead.
_SHORT_QUERY_MAX_WORDS = 3
_SHORT_QUERY_MAX_CJK_CHARS = 6

# The all-words and phrase queries use the base (`standard` analyzer)
# fields plus the body's English-stemmed copy. Without `.en`, typing
# "the missing comment" did not count as the phrase "the missing
# comments:" a comment held. Its stop filter keeps position gaps, so a
# phrase still has to be in order. The prefix and ICU/kuromoji subfields
# stay with the any-word query.
_TIER_FIELDS = ("title^4", "snippet_text^2", "search_text", "search_text.en")


def _is_cjk(ch: str) -> bool:
    """Han or kana. Hangul is excluded: Korean separates words with spaces."""
    o = ord(ch)
    return (
        0x3040 <= o <= 0x30FF  # hiragana, katakana
        or 0x3400 <= o <= 0x4DBF  # CJK extension A
        or 0x4E00 <= o <= 0x9FFF  # CJK unified ideographs
        or 0xFF66 <= o <= 0xFF9F  # half-width katakana
    )


def _cjk_chars(query: str) -> int:
    return sum(1 for ch in query if _is_cjk(ch))


def _is_short_query(query: str) -> bool:
    words = len(query.split())
    cjk = _cjk_chars(query)
    if cjk:
        return words <= _SHORT_QUERY_MAX_WORDS and cjk <= _SHORT_QUERY_MAX_CJK_CHARS
    return words <= _SHORT_QUERY_MAX_WORDS


def _is_multi_token(query: str) -> bool:
    """Whether "all words" and "exact phrase" differ from "the word": two
    or more words, or two or more CJK characters (the `standard` analyzer
    makes each CJK character a token)."""
    return len(query.split()) >= 2 or _cjk_chars(query) >= 2


# How many index terms a prefixed last word may expand to. Lucene expands
# in term order, so a short prefix ("comm" → comma, command, …) needs room
# to reach the word being typed.
_PREFIX_MAX_EXPANSIONS = 200


# Where a note's container names (folders, project > task, chat) are
# searched, below the title (^4) and body (^1): a folder name must not
# outrank the note that IS the query. The tiers use the base field only,
# like their other fields.
_ANY_WORD_CONTEXT_FIELDS = ("context_text^0.8", "context_text.icu^0.7", "context_text.ja^0.7")
_TIER_CONTEXT_FIELDS = ("context_text",)


def _add_context_fields(clause: dict, fields: tuple[str, ...]) -> dict:
    """`clause` with `fields` added to every `multi_match` in it."""
    mm = clause.get("multi_match")
    if mm is not None:
        mm["fields"] = [*mm["fields"], *fields]
    for part in ("must", "should", "filter"):
        sub = clause.get("bool", {}).get(part)
        if isinstance(sub, dict):
            _add_context_fields(sub, fields)
        elif isinstance(sub, list):
            for item in sub:
                _add_context_fields(item, fields)
    return clause


def _with_context(
    clause: dict, context_terms: Optional[list[str]], fields: tuple[str, ...]
) -> dict:
    """`clause`, or (when the searcher may see container names) `clause`
    OR a copy that also searches them, restricted to chunks whose
    `context_acl` includes the searcher (MIP-839).

    Container names are searchable for the people who may see them and
    nobody else. A field can't be ACL-gated inside one `multi_match`, so
    the gate is the second branch's filter; everyone else only ever runs
    the first. The two branches OR rather than replace, so an all-words
    query can span fields ("Specs" in the folder, "roadmap" in the title).
    """
    if not context_terms:
        return clause
    wide = _add_context_fields(copy.deepcopy(clause), fields)
    return {
        "bool": {
            "should": [
                clause,
                {"bool": {"filter": [{"terms": {"context_acl": context_terms}}], "must": wide}},
            ],
            "minimum_should_match": 1,
        }
    }


def _all_words(text: str) -> dict:
    return {
        "multi_match": {
            "query": text,
            "fields": list(_TIER_FIELDS),
            "type": "cross_fields",
            "operator": "and",
        }
    }


def _tier_queries(query: str) -> list[tuple[int, dict]]:
    """The all-words and exact-phrase queries.

    Spotlight searches as the user types, so the last word is usually
    unfinished: "the missing comm" must still count as the phrase "the
    missing comments". Unless it is CJK (an IME commits whole characters),
    the last word is matched as a prefix in both tiers.
    """
    words = query.split()
    if not words or _cjk_chars(words[-1]):
        return [
            (TIER_ALL_WORDS, _all_words(query)),
            (
                TIER_PHRASE,
                {"multi_match": {"query": query, "fields": list(_TIER_FIELDS), "type": "phrase"}},
            ),
        ]
    prefix = {
        "multi_match": {
            "query": words[-1],
            "fields": list(_TIER_FIELDS),
            "type": "phrase_prefix",
            "max_expansions": _PREFIX_MAX_EXPANSIONS,
        }
    }
    all_words = {"bool": {"must": [_all_words(" ".join(words[:-1])), prefix]}}
    return [
        (TIER_ALL_WORDS, all_words),
        (
            TIER_PHRASE,
            {
                "multi_match": {
                    "query": query,
                    "fields": list(_TIER_FIELDS),
                    "type": "phrase_prefix",
                    "max_expansions": _PREFIX_MAX_EXPANSIONS,
                }
            },
        ),
    ]


def _order_by_tier(
    term_hits: list[dict], tier_hits: dict[int, list[dict]], size: int
) -> list[dict]:
    """Tag every hit with its best tier and order the lane tier-first.

    Within a tier, hits the any-word query found keep its order, which
    weighs the prefix and multilingual subfields the tier queries don't:
    a title that IS the query stays above a body that merely contains it.
    Tier hits outside the any-word pool follow them. Position is all RRF
    reads from the lane, so this is what moves a deep hit into it.
    """
    tier_of: dict[str, int] = {}
    for tier in sorted(tier_hits):
        for h in tier_hits[tier]:
            tier_of.setdefault(h["_id"], tier)

    ordered: list[dict] = []
    placed: set[str] = set()
    for tier in (TIER_PHRASE, TIER_ALL_WORDS, TIER_SOME_WORDS):
        for h in term_hits + tier_hits.get(tier, []):
            hid = h["_id"]
            if hid in placed or tier_of.get(hid, TIER_SOME_WORDS) != tier:
                continue
            h["_lexical_tier"] = tier
            ordered.append(h)
            placed.add(hid)
    return ordered[:size]


def _run_keyword_tiered(
    client,
    index: str,
    query: str,
    base_filter: list[dict],
    size: int,
    body: dict,
    context_terms: Optional[list[str]] = None,
) -> list[dict]:
    # Separate `_search` calls, not one `_msearch`: production's OpenSearch
    # role (`genos_app`, genos-platform security/roles.yml) holds index
    # permissions on knowledge_chunks*, and the security plugin checks
    # `_msearch` as a cluster action it doesn't grant (403).
    def run(search_body: dict) -> list[dict]:
        return list(client.search(index=index, body=search_body).get("hits", {}).get("hits", []))

    if not _is_multi_token(query):
        try:
            term_hits = run(body)
        except NotFoundError:
            return []
        # One word: every hit contains it (or its stem/prefix).
        for h in term_hits:
            h["_lexical_tier"] = TIER_ALL_WORDS
        return term_hits

    # The tier queries do not depend on the any-word one, so they run beside it (MIP-2733).
    tiers = _tier_queries(query)
    tier_hits: dict[int, list[dict]] = {}
    with ThreadPoolExecutor(max_workers=len(tiers)) as pool:
        futures = {}
        for tier, clause in tiers:
            clause = _with_context(clause, context_terms, _TIER_CONTEXT_FIELDS)
            tier_body = {**body, "query": {"bool": {"must": clause, "filter": base_filter}}}
            futures[tier] = pool.submit(contextvars.copy_context().run, run, tier_body)
        try:
            term_hits = run(body)
        except NotFoundError:
            return []
        for tier, future in futures.items():
            try:
                tier_hits[tier] = future.result()
            except Exception:  # noqa: BLE001 — the any-word hits stand on their own
                log.warning("Keyword lane: tier %s query failed; skipping it", tier, exc_info=True)
                tier_hits[tier] = []
    return _order_by_tier(term_hits, tier_hits, size)


def _merge_tier(into: dict, other: dict, key: str = "lexical_tier") -> None:
    """Keep the better (lower) lexical tier of two records of one chunk or
    entity. A record without the key is vector-only."""
    t = other.get(key)
    if t is not None and (into.get(key) is None or t < into[key]):
        into[key] = t


def _apply_lexical_tiers(
    grouped: list[dict], pre_threshold: list[dict], *, short: bool
) -> list[dict]:
    """Spotlight's final order: exact-phrase entities first, always.

    A phrase entity the relevance threshold cut is put back: a comment
    holding the typed sentence verbatim scores ~1/3 of a title both lanes
    found (keyword lane only, comment weight 0.7), under the 0.5 floor.
    For a short query the rest is ordered all words > some words >
    vector-only; for a long one, by score.
    """
    kept = {(e.get("entity_type"), e.get("entity_id")) for e in grouped}
    restored = [
        e
        for e in pre_threshold
        if e.get("lexical_tier") == TIER_PHRASE
        and (e.get("entity_type"), e.get("entity_id")) not in kept
    ]

    def rank(e: dict) -> int:
        tier = e.get("lexical_tier")
        if tier == TIER_PHRASE:
            return 0
        if not short:
            return 1
        return tier if tier is not None else _VECTOR_ONLY_RANK

    return sorted(grouped + restored, key=lambda e: (rank(e), -e.get("score", 0.0)))


def _run_keyword(
    client,
    index: str,
    query: str,
    base_filter: list[dict],
    size: int,
    *,
    for_agent: bool = False,
    tiered: bool = False,
    context_terms: Optional[list[str]] = None,
) -> list[dict]:
    body = {
        "size": size,
        # `track_total_hits: false` — RRF only needs the top-N; counting
        # exact total hits is wasted work on every query.
        "track_total_hits": False,
        # Allowlist projection: `_source_fields` already excludes the
        # `embedding` blob, but we add an explicit `excludes` as defence
        # in depth in case `_source_fields` ever drifts.
        "_source": {
            "includes": _source_fields(for_agent=for_agent),
            "excludes": ["embedding"],
        },
        "query": {
            "bool": {
                "must": _with_context(
                    {
                        "multi_match": {
                            "query": query,
                            # Field-level BM25 boosts. Title is the
                            # densest signal — short, intentional, often
                            # the verbatim query for "find me this thing"
                            # asks. Snippet_text is the next-densest
                            # (entity-level highlight). Search_text
                            # carries the full chunk body. v2 added two
                            # subfields:
                            #   title.prefix   — edge n-gram, wins on
                            #                    1-3 char prefixes
                            #                    ("fra" → "framer-motion")
                            #                    even before BM25 partial
                            #                    matching kicks in.
                            #   search_text.en — English-stemmed copy of
                            #                    the body; recovers
                            #                    conjugation variants
                            #                    ("ruling/ruled/rules").
                            # Base `search_text` (standard analyzer) stays
                            # for exact-phrase matching; the .en subfield
                            # is the recall path.
                            # v3 multilingual subfields (analysis-icu +
                            # analysis-kuromoji). `.icu` segments CJK into
                            # words + folds accents for all 7 languages;
                            # `.ja` adds Japanese base-form/inflection
                            # recall (走った/走って → 走る). `.ja` is weighted
                            # just above `.icu` (higher-precision JA lane);
                            # all sit under the base/`standard` boosts so an
                            # exact-phrase hit still wins ties.
                            "fields": [
                                f"title^{int(settings.SEARCH_ENGINE.get('RAG_BM25_TITLE_BOOST', 4))}",
                                "title.prefix^4",
                                "title.icu^3",
                                "title.ja^3.2",
                                "title.icu_prefix^3",
                                f"snippet_text^{int(settings.SEARCH_ENGINE.get('RAG_BM25_SNIPPET_BOOST', 2))}",
                                "snippet_text.icu^1.6",
                                "snippet_text.ja^1.7",
                                "search_text",
                                "search_text.en^0.8",
                                "search_text.icu^0.9",
                                "search_text.ja^1.0",
                            ],
                            "type": "best_fields",
                        }
                    },
                    context_terms,
                    _ANY_WORD_CONTEXT_FIELDS,
                ),
                "filter": base_filter,
            }
        },
        # Highlight lets the frontend bold analyzer-matched terms
        # (stemming, synonyms) — not just literal user-typed words.
        # `number_of_fragments: 0` returns the whole field with markers
        # rather than fragments; we only consume the marked term list,
        # not the marked text itself.
        #
        # v2: also highlight `title.prefix` + `search_text.en` so the
        # frontend's matched-term list picks up stemmed/prefix hits.
        "highlight": {
            "pre_tags": [_HIGHLIGHT_PRE],
            "post_tags": [_HIGHLIGHT_POST],
            "fields": {
                "title": {"number_of_fragments": 0},
                "title.prefix": {"number_of_fragments": 0},
                "title.icu": {"number_of_fragments": 0},
                "title.ja": {"number_of_fragments": 0},
                "title.icu_prefix": {"number_of_fragments": 0},
                "snippet_text": {"number_of_fragments": 0},
                "snippet_text.icu": {"number_of_fragments": 0},
                "snippet_text.ja": {"number_of_fragments": 0},
                "search_text": {"number_of_fragments": 0},
                "search_text.en": {"number_of_fragments": 0},
                "search_text.icu": {"number_of_fragments": 0},
                "search_text.ja": {"number_of_fragments": 0},
            },
        },
    }
    if tiered:
        return _run_keyword_tiered(
            client, index, query, base_filter, size, body, context_terms=context_terms
        )
    try:
        resp = client.search(index=index, body=body)
    except NotFoundError:
        return []
    return list(resp.get("hits", {}).get("hits", []))


# A task id as typed: the project code (a letter, then up to five letters or
# digits) and its number, with an optional leading "#". "MIP-" (no number
# yet) and "MIP-7" are prefixes of what the user is typing.
_DISPLAY_ID_QUERY = re.compile(r"^#?([A-Za-z][A-Za-z0-9]{0,5}-\d{0,9})$")
# The chunks that carry a task's own id: its title chunk, and a milestone's.
_DISPLAY_ID_CHUNK_TYPES = ("task_title_content", "milestone_title_content")
_DISPLAY_ID_MAX_PINS = 10


def _display_id_number(entity: dict) -> int:
    tail = (entity.get("task_display_id") or "").rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def _former_task_ids(typed: str, team_id: str | None, user_id: str | None = None) -> set[str]:
    """The ids (as indexed) of the tasks that were `typed` before a move, in the team and in the
    teams whose projects the searcher can open there. Who may see them is still the index
    filters' call."""
    code, _, number = typed.rpartition("-")
    if not team_id or not number or len(number) > 9:
        return set()
    from origin.services.task_number_alias import former_task_ids  # noqa: PLC0415

    teams = [team_id, *sorted(_projects_of_other_teams(team_id, user_id))]
    return {str(i) for team in teams for i in former_task_ids(code, int(number), team)}


def _pin_display_id_matches(
    grouped: list[dict],
    query: str,
    *,
    client,
    index: str,
    base_filter: list[dict],
    for_agent: bool,
    team_id: str | None = None,
    user_id: str | None = None,
) -> list[dict]:
    """Put the tasks (and milestones) whose display id the query is, or
    starts with, ahead of everything else: the exact id first, then the
    rest in number order. Same ACL and filters as every other lane."""
    m = _DISPLAY_ID_QUERY.match((query or "").strip())
    if not m:
        return grouped
    typed = m.group(1)
    body = {
        "size": _DISPLAY_ID_MAX_PINS * 2,
        "track_total_hits": False,
        "_source": {"includes": _source_fields(for_agent=for_agent), "excludes": ["embedding"]},
        "query": {
            "bool": {
                "should": [
                    {"term": {"task_display_id": {"value": typed, "case_insensitive": True}}},
                    {"prefix": {"task_display_id": {"value": typed, "case_insensitive": True}}},
                ],
                "minimum_should_match": 1,
                "filter": [*base_filter, {"terms": {"chunk_type": list(_DISPLAY_ID_CHUNK_TYPES)}}],
            }
        },
    }
    try:
        hits = client.search(index=index, body=body).get("hits", {}).get("hits", [])
    except Exception:  # noqa: BLE001 — the ranked results stand on their own
        log.warning("Display-id lookup failed; skipping it", exc_info=True)
        return grouped
    exact = typed.lower()
    former: set[str] = set()
    if not any((h["_source"].get("task_display_id") or "").lower() == exact for h in hits):
        # The id may be one a task had before it moved (MIP-2497). The chunks
        # carry only the current id, so ask the database who held it and fetch
        # those tasks under the SAME team and access filters.
        try:
            former = _former_task_ids(typed, team_id, user_id)
            if former:
                body["query"] = {
                    "bool": {
                        "filter": [
                            *base_filter,
                            {"terms": {"chunk_type": list(_DISPLAY_ID_CHUNK_TYPES)}},
                            {"terms": {"task_id": sorted(former)}},
                        ]
                    }
                }
                moved = client.search(index=index, body=body).get("hits", {}).get("hits", [])
                hits = moved + [h for h in hits if h["_id"] not in {m["_id"] for m in moved}]
        except Exception:  # noqa: BLE001 — the prefix matches still stand
            log.warning("Former display-id lookup failed; skipping it", exc_info=True)
    if not hits:
        return grouped

    top = max((e.get("score", 0.0) for e in grouped), default=0.0) or 1.0
    pins = _group_by_entity(
        [
            {
                "chunk_id": h["_id"],
                "source": h["_source"],
                "score": top,
                "keyword_rank": None,
                "vector_rank": None,
                "matched_terms": [typed.lower()],
            }
            for h in hits
        ],
        for_agent=for_agent,
    )
    # `_group_by_entity` exposes the id on the UI shape only; the order
    # below, and the agent's reading of a pin, need it either way.
    by_key = {(h["_source"].get("entity_type"), h["_source"].get("entity_id")): h for h in hits}
    for e in pins:
        src = by_key[(e["entity_type"], e["entity_id"])]["_source"]
        e["task_display_id"] = src.get("task_display_id")
        e["display_id_match"] = True
    pins = resolve_milestone_mirrors(pins)
    former_keys = {
        (h["_source"].get("entity_type"), h["_source"].get("entity_id"))
        for h in hits
        if h["_source"].get("task_id") in former
    }
    # The task that has the id now, then the one that had it, then the rest.
    pins.sort(
        key=lambda e: (
            (e.get("task_display_id") or "").lower() != exact,
            (e.get("entity_type"), e.get("entity_id")) not in former_keys,
            _display_id_number(e),
        )
    )
    pins = pins[:_DISPLAY_ID_MAX_PINS]
    pinned = {(e.get("entity_type"), e.get("entity_id")) for e in pins}
    return pins + [e for e in grouped if (e.get("entity_type"), e.get("entity_id")) not in pinned]


def _run_vector(
    client,
    index: str,
    qvec: list[float],
    base_filter: list[dict],
    size: int,
    *,
    for_agent: bool = False,
    ef_search: int = 128,
) -> list[dict]:
    # `ef_search` controls how many HNSW candidates the engine inspects
    # before returning `k`. Lucene's default is 512 — overkill at MVP
    # corpus size. Per-mode tuning (see `_MODE_CONFIG`) drops this to
    # 64/128 for typeahead/ai_search and saves real wall-clock per query.
    body = {
        "size": size,
        "track_total_hits": False,
        "_source": {
            "includes": _source_fields(for_agent=for_agent),
            "excludes": ["embedding"],
        },
        "query": {
            "bool": {
                "must": {
                    "knn": {
                        "embedding": {
                            "vector": qvec,
                            "k": size,
                            "method_parameters": {"ef_search": ef_search},
                        }
                    }
                },
                "filter": base_filter,
            }
        },
    }
    try:
        resp = client.search(index=index, body=body)
    except NotFoundError:
        return []
    return list(resp.get("hits", {}).get("hits", []))


def _source_fields(*, for_agent: bool = False) -> list[str]:
    fields = [
        "chunk_id",
        "entity_type",
        "entity_id",
        "chunk_type",
        "title",
        "snippet_text",
        "chat_type",
        "chat_id",
        "thread_id",
        "task_id",
        "note_id",
        "note_type",
        "project_id",
        "related_entity_ids",
        "updated_at",
        "created_at",
        # spotlight_answer lane — stored-only provenance projected so the
        # frontend "Previous answer" card can render the past answer and its
        # clickable source chips. Absent (and so omitted) on every other lane.
        "answer_text",
        "answer_sources",
        # Phase 6 — pulled into projection so `_dedup_by_text_hash` can
        # collapse near-duplicates. SHA-256 of the chunk's search_text
        # written by the chunker; identical text → identical hash.
        "text_hash",
        # Mentions v2 — member linkage fields read by
        # `_apply_mention_boost` (indexed since v2 mappings; absent on
        # chunk families that don't carry them, which `to_dict()` drops).
        "author_id",
        "task_assignee_id",
        "note_owner_id",
        # Task overlay projected for the UI shape's status chip (see
        # `_group_by_entity`). Written by task_chunker on every task
        # chunk incl. comments, and by milestone_chunker; absent on all
        # other chunk families, which `to_dict()` drops.
        "task_status",
        "task_display_id",
        # MIP-839 — read to build the result row's `context_path`, then
        # dropped: `context_acl` (user ids) never leaves `search()`.
        "context_path",
        "context_acl",
        "folder_id",
        "folder_scope",
    ]
    if for_agent:
        # The full chunk text — used as LLM grounding context. Excluded
        # from the UI-facing shape to keep wire size small (the UI only
        # needs `snippet_text`).
        fields.append("search_text")
    return fields


def _rrf_fuse(keyword_hits: list[dict], vector_hits: list[dict]) -> list[dict]:
    """Reciprocal Rank Fusion: combine two ranked chunk-hit lists.

    Returns a list of
    `{chunk_id, source, score, keyword_rank, vector_rank, matched_terms}`
    sorted by RRF score. `matched_terms` is the analyzer-aware token list
    pulled from the keyword hit's highlight response (empty for
    vector-only matches).
    """
    by_chunk: dict[str, dict] = {}

    for rank, hit in enumerate(keyword_hits, start=1):
        cid = hit["_id"]
        by_chunk.setdefault(
            cid,
            {
                "chunk_id": cid,
                "source": hit["_source"],
                "score": 0.0,
                "keyword_rank": None,
                "vector_rank": None,
                "matched_terms": [],
            },
        )
        by_chunk[cid]["score"] += 1.0 / (RRF_K + rank)
        by_chunk[cid]["keyword_rank"] = rank
        by_chunk[cid]["source"] = hit["_source"]
        if "_lexical_tier" in hit:
            by_chunk[cid]["lexical_tier"] = hit["_lexical_tier"]
        # Only keyword hits carry highlights — overwrite unconditionally.
        by_chunk[cid]["matched_terms"] = _extract_matched_terms(hit.get("highlight"))
        by_chunk[cid]["match_snippet"] = _match_snippet(hit.get("highlight"))
        if by_chunk[cid]["match_snippet"] and (own := without_context(hit.get("highlight"))):
            by_chunk[cid]["own_snippet"] = _match_snippet(own)

    for rank, hit in enumerate(vector_hits, start=1):
        cid = hit["_id"]
        by_chunk.setdefault(
            cid,
            {
                "chunk_id": cid,
                "source": hit["_source"],
                "score": 0.0,
                "keyword_rank": None,
                "vector_rank": None,
                "matched_terms": [],
            },
        )
        by_chunk[cid]["score"] += 1.0 / (RRF_K + rank)
        by_chunk[cid]["vector_rank"] = rank
        by_chunk[cid]["source"] = hit["_source"]

    return sorted(by_chunk.values(), key=lambda x: x["score"], reverse=True)


def _group_by_entity(
    fused_chunks: list[dict],
    *,
    for_agent: bool = False,
    max_chunks_per_entity: int = 3,
) -> list[dict]:
    """Collapse chunk-level hits into entity-level rows.

    Per entity we keep:
      * highest chunk score → entity score
      * all chunk types that matched
      * the highest-ranked chunk's snippet

    When `for_agent=True`, also attach a `chunks` list with up to
    `max_chunks_per_entity` matched chunks (each with `chunk_id`,
    `chunk_type`, and `text`) so the caller can stuff full chunk text
    into an LLM prompt instead of only the short snippet.
    """
    by_entity: dict[tuple[str, str], dict] = {}
    for c in fused_chunks:
        src = c["source"]
        key = (src.get("entity_type"), src.get("entity_id"))
        existing = by_entity.get(key)
        if existing is None:
            entry = {
                "entity_type": src.get("entity_type"),
                "entity_id": src.get("entity_id"),
                "title": src.get("title"),
                "best_matched_chunk_id": shown_chunk_id(c["chunk_id"]),
                "matched_chunk_types": [src.get("chunk_type")] if src.get("chunk_type") else [],
                "snippet": src.get("snippet_text"),
                "score": c["score"],
                "keyword_rank": c["keyword_rank"],
                "vector_rank": c["vector_rank"],
                "updated_at": src.get("updated_at"),
                "chat_type": src.get("chat_type"),
                "chat_id": src.get("chat_id"),
                "thread_id": src.get("thread_id"),
                "task_id": src.get("task_id"),
                "note_id": src.get("note_id"),
                "note_type": src.get("note_type"),
                "project_id": src.get("project_id"),
                "folder_id": src.get("folder_id"),
                "folder_scope": src.get("folder_scope"),
                "related_entity_ids": src.get("related_entity_ids") or [],
                "matched_terms": list(c.get("matched_terms") or []),
                # spotlight_answer lane provenance — present only on
                # spotlight_answer hits (None elsewhere). Lets the frontend
                # render the stored answer + clickable source chips.
                "answer_text": src.get("answer_text"),
                "answer_sources": src.get("answer_sources"),
                # Surfaced for chat_message chunks so the frontend can
                # deep-link straight to the matched message bubble.
                # None for chat_thread_window / anchor chunks and for
                # non-chat entities — frontend treats that as "land on
                # the chat/thread, no specific message focus".
                "message_id": _extract_chat_message_id(c["chunk_id"], src.get("chunk_type")),
            }
            if not for_agent:
                # UI-shape only: powers the Spotlight status chip on
                # task / milestone rows. Deliberately withheld from the
                # agent shape — those entries are serialized into LLM
                # grounding context, so adding a field there would
                # change agent behaviour (and the eval numbers) for a
                # purely presentational need. None on non-task rows and
                # on docs indexed before the field was written.
                entry["task_status"] = src.get("task_status")
                entry["task_display_id"] = src.get("task_display_id")
                entry[WRITTEN_BY] = written_by(c)
            if "lexical_tier" in c:
                entry["lexical_tier"] = c["lexical_tier"]
            if not for_agent and c.get("match_snippet"):
                entry["_match_snippet"] = c["match_snippet"]
            if src.get("context_acl") is not None:
                entry["_context_acl"] = src.get("context_acl")
                entry["_context_path"] = src.get("context_path")
            if for_agent:
                entry["chunks"] = [_chunk_for_agent(c)]
            by_entity[key] = entry
        else:
            # The best-scoring chunk isn't always the best-tier one: a
            # comment holding the exact phrase can score under its own
            # task's title chunk.
            tier_before = existing.get("lexical_tier")
            _merge_tier(existing, c)
            if (
                not for_agent
                and existing.get("lexical_tier") != tier_before
                and c.get("match_snippet")
            ):
                # This chunk is the entity's best match: show its text.
                existing["_match_snippet"] = c["match_snippet"]
                existing[WRITTEN_BY] = written_by(c)
            chunk_type = src.get("chunk_type")
            if chunk_type and chunk_type not in existing["matched_chunk_types"]:
                existing["matched_chunk_types"].append(chunk_type)
            # Backfill the deep-link target: if the top (highest-scoring)
            # chunk for this entity was a thread-window / anchor (no single
            # message id), a lower-ranked per-message chunk can still supply
            # one so the chip deep-links to a concrete bubble instead of
            # landing at the chat/thread top.
            if not existing.get("message_id"):
                mid = _extract_chat_message_id(c["chunk_id"], src.get("chunk_type"))
                if mid:
                    existing["message_id"] = mid
            if for_agent and len(existing.get("chunks", [])) < max_chunks_per_entity:
                existing["chunks"].append(_chunk_for_agent(c))
            # Merge analyzer-matched terms across chunks of the same
            # entity — a lower-ranked chunk may have surfaced a stemmed
            # form the top chunk missed.
            new_terms = c.get("matched_terms") or []
            if new_terms:
                seen = set(existing["matched_terms"])
                for t in new_terms:
                    if t not in seen:
                        existing["matched_terms"].append(t)
                        seen.add(t)
            # Keep the highest score — `fused_chunks` is already sorted
            # by score desc, so the first occurrence wins.
    return list(by_entity.values())


def _apply_match_snippets(rows: list[dict]) -> None:
    """Show each row's matched passage as its `snippet`. Rows without one
    (vector-only, short, or matched at the start) keep the indexed snippet."""
    for row in rows:
        passage = row.pop("_match_snippet", None)
        if passage:
            row["snippet"] = passage


def _finalize_context(rows: list[dict], viewer_terms: list[str], viewer_id: str) -> None:
    """Turn each note row's stored container fields into `context_path`.

    The path is returned only to a viewer in the chunk's `context_acl` (see
    `note_context`); the ACL itself, a list of user ids, is removed from
    every row either way. A chat note's path is the viewer-relative chat
    name (a DM shows the partner), resolved the way chat rows are.
    """
    allowed = set(viewer_terms)
    for row in rows:
        acl = row.pop("_context_acl", None)
        path = row.pop("_context_path", None)
        if acl is None or not path or not allowed.intersection(acl):
            continue
        if row.get("note_type") == "chat":
            from origin.search_engine.friendly_titles import friendly_chat_title  # noqa: PLC0415

            name = friendly_chat_title(viewer_id, row.get("chat_type"), row.get("chat_id"))
            if name:
                path = [name]
        row["context_path"] = list(path)


def _chunk_for_agent(c: dict) -> dict:
    src = c["source"]
    return {
        "chunk_id": shown_chunk_id(c["chunk_id"]),
        "chunk_type": src.get("chunk_type"),
        "text": src.get("search_text") or src.get("snippet_text") or "",
        "score": c["score"],
    }


def _walk_dependency_graph(
    fetch_edges,
    src_score: dict[int, float],
    *,
    weight: float,
    reverse_weight: float,
    max_hops: int,
) -> dict[int, tuple[float, str]]:
    """Bounded frontier walk over the TaskDependency graph (pure — the
    DB access is injected via `fetch_edges(ids) -> [(blocker, blocked)]`,
    one call per hop, so the scoring logic unit-tests without a DB).

    Score propagation: a node reached at hop `h` scores
    `source_score * weight**h`, additionally multiplied by
    `reverse_weight` for every reverse step (traversing blocked→blocker,
    i.e. surfacing an UPSTREAM blocker). `reverse_weight=1.0` reproduces
    the original undirected behavior exactly; < 1.0 makes "what does X
    block" queries favour downstream neighbours without hiding upstream
    ones. Best (max) score across paths wins.

    Returns `{task_id: (score, direction)}` for every node reached that
    is NOT itself a source; `direction` is the last step's traversal
    ("downstream" = reached via blocker→blocked, "upstream" = reverse)
    for chip provenance. Nodes already in the result set still propagate
    (a 2-hop path through an already-retrieved task is legitimate) —
    the caller filters already-present entities at injection time.
    """
    scores: dict[int, float] = dict(src_score)
    reached: dict[int, tuple[float, str]] = {}
    frontier: dict[int, float] = dict(src_score)
    for _hop in range(max(1, max_hops)):
        if not frontier:
            break
        next_frontier: dict[int, float] = {}
        for blocker, blocked in fetch_edges(list(frontier)):
            for start, end, direction, mult in (
                (blocker, blocked, "downstream", weight),
                (blocked, blocker, "upstream", weight * reverse_weight),
            ):
                if start not in frontier or end in src_score:
                    continue
                cand = frontier[start] * mult
                if cand <= 0 or cand <= scores.get(end, 0.0):
                    continue
                scores[end] = cand
                reached[end] = (cand, direction)
                next_frontier[end] = cand
        frontier = next_frontier
    return reached


def _graph_expand(
    grouped: list[dict],
    *,
    team_id: str,
    user_id: str,
    for_agent: bool,
    client,
    index: str,
    exclude_project_ids: Optional[list[str]] = None,
) -> list[dict]:
    """GraphRAG ranking-fusion (A1 / Q2.4, multi-hop since A1-ext).

    Walk up to `RAG_GRAPH_MAX_HOPS` hops of the `TaskDependency` graph out
    from the top retrieved TASK hits and inject the graph-reachable tasks
    into the result set with a per-hop-decayed score. This surfaces a
    related task the lexical/vector lanes can't reach (the relation lives
    in a FK table, not in the text) — e.g. "what's blocked by the
    framer-motion spike?" surfaces the blocked Hero build even though that
    task never mentions framer-motion; at 2 hops, "what's downstream of
    the spike?" also surfaces what the Hero build itself gates.

    Bounded + cheap: at most `RAG_GRAPH_MAX_SOURCES` source tasks → one
    `TaskDependency` query PER HOP over the current frontier → ONE
    OpenSearch fetch for the injected neighbours, capped at
    `RAG_GRAPH_MAX_NEIGHBORS` total. ACL is inherited: the neighbour fetch
    goes through `_build_filter` (team + acl_user_ids), so a task the user
    can't see is never injected. Neighbours already present in `grouped`
    are skipped (no dup, no double-count).
    """
    from django.db.models import Q  # noqa: PLC0415

    from origin.models.task.task_models import TaskDependency  # noqa: PLC0415

    se = settings.SEARCH_ENGINE
    weight = float(se.get("RAG_GRAPH_WEIGHT", 0.6))
    max_sources = int(se.get("RAG_GRAPH_MAX_SOURCES", 5))
    max_neighbors = int(se.get("RAG_GRAPH_MAX_NEIGHBORS", 5))
    max_hops = max(1, int(se.get("RAG_GRAPH_MAX_HOPS", 1)))
    reverse_weight = float(se.get("RAG_GRAPH_REVERSE_WEIGHT", 1.0))
    floor_raw = str(se.get("RAG_GRAPH_VECTOR_FLOOR", "") or "").strip()
    vector_floor = float(floor_raw) if floor_raw else None

    # Source task ids = the top task hits (graph edges are task↔task). Only
    # expand from a LEXICALLY-anchored hit (keyword_rank present): a real
    # topical query hits the keyword lane, whereas gibberish / vague-vector
    # noise matches nothing lexically — so this gate stops graph expansion
    # from inflating the result set on a query that should return ~nothing
    # (e.g. the `gibberish_returns_few_or_nothing` case), while still firing
    # on genuine relational queries. `RAG_GRAPH_VECTOR_FLOOR` (empty = off)
    # relaxes the gate for STRONG vector-only hits: a paraphrase relational
    # query that shares no token with the source task can still seed
    # expansion when its post-fusion score clears the calibrated floor —
    # weak vector noise (gibberish sits well below any sane floor) still
    # can't.
    src_score: dict[int, float] = {}
    present_ids: set = {e.get("entity_id") for e in grouped}
    for e in grouped:
        if e.get("entity_type") != "task" or not e.get("task_id"):
            continue
        score = float(e.get("score") or 0.0)
        if e.get("keyword_rank") is None and (vector_floor is None or score < vector_floor):
            continue
        try:
            tid = int(e["task_id"])
        except (TypeError, ValueError):
            continue
        src_score.setdefault(tid, score)
        if len(src_score) >= max_sources:
            break
    if not src_score:
        return grouped

    # The team's own dependencies, and those inside the projects shared with it.
    edges_of = Q(team_id=team_id)
    for owner_team_id, project_ids in _projects_of_other_teams(team_id, user_id).items():
        edges_of |= Q(
            team_id=owner_team_id,
            blocker_task__project_id__in=project_ids,
            blocked_task__project_id__in=project_ids,
        )

    def _fetch_edges(ids: list[int]):
        return (
            TaskDependency.objects.filter(edges_of)
            .filter(Q(blocker_task_id__in=ids) | Q(blocked_task_id__in=ids))
            .values_list("blocker_task_id", "blocked_task_id")
        )

    walked = _walk_dependency_graph(
        _fetch_edges,
        src_score,
        weight=weight,
        reverse_weight=reverse_weight,
        max_hops=max_hops,
    )
    # Inject only tasks not already in the result set (mid-path nodes that
    # were retrieved keep their own retrieval score).
    reachable = {t: sd for t, sd in walked.items() if f"task:{t}" not in present_ids}
    if not reachable:
        return grouped

    neigh_ids = sorted(reachable, key=lambda t: -reachable[t][0])[:max_neighbors]
    neigh_score = {t: reachable[t][0] for t in neigh_ids}
    neigh_direction = {t: reachable[t][1] for t in neigh_ids}
    entity_ids = [f"task:{t}" for t in neigh_ids]

    # ACL-filtered fetch of the neighbour task chunks (same filter as search).
    flt = _build_filter(
        team_id, user_id, ["task"], None, None, exclude_project_ids=exclude_project_ids
    )
    flt.append({"terms": {"entity_id": entity_ids}})
    try:
        resp = client.search(
            index=index,
            body={"size": max(len(entity_ids) * 4, 8), "query": {"bool": {"filter": flt}}},
            _source_excludes=["embedding"],
        )
        hits = resp.get("hits", {}).get("hits", [])
    except Exception:  # noqa: BLE001 — graph expansion is best-effort, never fatal
        log.exception("graph expansion: neighbour fetch failed")
        return grouped
    if not hits:
        return grouped

    fused: list[dict] = []
    for h in hits:
        src = h.get("_source") or {}
        try:
            tid = int(src.get("task_id"))
        except (TypeError, ValueError):
            continue
        fused.append(
            {
                "chunk_id": src.get("chunk_id") or h.get("_id"),
                "source": src,
                "score": neigh_score.get(tid, 0.0),
                "keyword_rank": None,
                "vector_rank": None,
                "matched_terms": [],
            }
        )
    if not fused:
        return grouped

    neighbours = _group_by_entity(fused, for_agent=for_agent)
    for e in neighbours:
        try:
            tid = int(e.get("task_id"))
        except (TypeError, ValueError):
            tid = None
        e["score"] = neigh_score.get(tid, 0.0) if tid is not None else 0.0
        # Mark provenance so the chip-row / agent can tell a graph-pulled
        # result from a lexical/vector hit. The plain `graph:dependency`
        # marker predates the direction split — kept for compatibility;
        # the `:downstream` / `:upstream` variant says which way the last
        # hop traversed (downstream = the source blocks this task).
        direction = neigh_direction.get(tid) if tid is not None else None
        provenance = ["graph:dependency"] + ([f"graph:dependency:{direction}"] if direction else [])
        e["matched_terms"] = list(dict.fromkeys((e.get("matched_terms") or []) + provenance))
        e["graph_related"] = True

    # Injected neighbours are raw `task` rows, so a milestone's backing
    # task can arrive here as a "Task" even though the pass in `search`
    # already ran. Re-resolve over the merged set: a mirror whose
    # milestone is now present (including one this expansion just
    # relabeled) is dropped, and a sole backing task is relabeled.
    grouped = resolve_milestone_mirrors(grouped + neighbours)
    grouped.sort(key=lambda e: float(e.get("score") or 0.0), reverse=True)
    return grouped
