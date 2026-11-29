"""Per-request LLM choice resolution.

The factory in `origin.search_engine.llm.__init__` consults the
`ContextVar` set by `set_llm_choice()` to decide which provider +
model adapter to return for the current request. When unset (no
choice resolved yet, or a non-request code path), the factory falls
back to `settings.SEARCH_ENGINE["LLM_PROVIDER"]` / `GEMINI_MODEL` /
`CLAUDE_MODEL` / `OPENAI_MODEL`.

Threading note: `AgentAskView` runs the controller loop on a
`threading.Thread` (see `_stream_ndjson` in `agent_views.py`). Bare
threads do NOT inherit `ContextVar` values from their parent thread,
so callers must either `set_llm_choice()` from inside the worker
thread, or wrap the worker with `contextvars.copy_context().run(...)`.

Singleton note: the Gemini/Claude SDK clients are module-level
singletons keyed on server-wide credentials (API key / service
account). Only the model id is per-user; that flows through each
`generate_step(..., model_override=...)` call. A future change to
per-user *auth* (e.g. customer-supplied API keys) would also need
to unwind the singletons in `gemini_client.py` and `claude_client.py`.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.conf import settings

from apis.llm_catalog import EFFORTS

if TYPE_CHECKING:
    from origin.search_engine.llm.types import GenerationParams

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class LlmChoice:
    """Provider + model id pair, normalized lowercase.

    `effort` is set ONLY by `resolve_user_effort` (the
    AGENT_EFFORT_LEVELS path). Empty everywhere else — every legacy
    constructor site stays valid, and readers treat "" as "effort
    machinery inactive for this request".

    `auto` marks a PROVISIONAL choice for a user whose saved effort is
    "auto" (AGENT_AUTO_EFFORT, UX tier model §5.3): `effort`/`model`
    hold the medium fallback so every pre-router consumer (quota
    pre-flight, summary pins, spend quotes) has a real value, and the
    ask worker replaces the choice with the routed one before the
    loop. Default False keeps every existing constructor site and
    equality check byte-identical.

    `subprocess_pins` is True everywhere except the proactive digest
    (MIP-928). It binds a choice to get the effort profile's two-tier
    loop, but its `search_kb` rewrite / rerank calls have always run on
    the server default model; letting the binding quietly move them to
    the `subprocesses` rung 0 would be a second change under the same
    switch. False makes `subprocess_model_override` stand down.
    """

    provider: str  # 'gemini' | 'claude' | 'openai'
    model: str  # e.g. 'gemini-2.5-pro' / 'claude-sonnet-4-6' / 'gpt-5.6-terra'
    effort: str = ""  # '' | 'low' | 'medium' | 'high'
    auto: bool = False  # provisional — the ask worker routes and replaces
    subprocess_pins: bool = True  # False: rewrite/rerank/summaries inherit, as unbound


_current_choice: ContextVar[LlmChoice | None] = ContextVar("llm_choice", default=None)


# Providers a member cannot choose until Genos offers them (MIP-2246). The picker greys them out
# too (`HELD_BACK_PROVIDERS` in genos-frontend's SettingsModal.tsx), and the catalog keeps their
# entries so it still shows them. To offer one again, remove it here and there.
HELD_BACK_PROVIDERS: frozenset[str] = frozenset({"claude", "openai"})


def is_held_back(provider: str) -> bool:
    """True when a member may not choose `provider`.

    The server's own `LLM_PROVIDER` is never held back: it is the operator's choice, and the
    picker sends it back with every effort change.
    """
    server = (settings.SEARCH_ENGINE.get("LLM_PROVIDER") or "gemini").lower()
    return provider in HELD_BACK_PROVIDERS and provider != server


def set_llm_choice(choice: LlmChoice | None):
    """Bind `choice` to the current context; returns the reset token.

    Always pair with `reset_llm_choice(token)` in a `finally:` block —
    sync Django reuses worker threads across requests, so a missing
    reset would leak this user's choice to the next request on the
    same worker.
    """
    return _current_choice.set(choice)


def reset_llm_choice(token) -> None:
    _current_choice.reset(token)


def get_llm_choice() -> LlmChoice | None:
    return _current_choice.get()


def _catalog_has(provider: str, model: str) -> bool:
    """True iff `(provider, model)` is in `SEARCH_ENGINE['MODEL_CATALOG']`."""
    catalog = settings.SEARCH_ENGINE.get("MODEL_CATALOG") or []
    return any(e.get("provider") == provider and e.get("model") == model for e in catalog)


def cheaper_models_same_provider(chosen: LlmChoice) -> list[str]:
    """Same-provider catalog models cheaper than `chosen`, NEAREST-first.

    Cost order is `MODEL_CATALOG` order: the catalog is curated
    cheap→expensive within each provider (flash→pro, haiku→sonnet→opus,
    luna→terra→sol), a contract already relied on by the frontend picker
    and the `catalog[0]` stale-preference fallback. So the models
    *before* `chosen` in its provider's slice are never more expensive.

    ⚠️ Non-decreasing, NOT strictly increasing: the slice may contain
    EQUAL-cost rungs. `claude-opus-4-7` and `claude-opus-4-8` are the
    same price per ask — 4-8 is a capability rung, not a cost one — so
    stepping down from 4-8 lands on 4-7 at the same cost, freeing quota
    without saving money. A step down preserves cost order; it does not
    guarantee a cheaper ask.

    Returned nearest-first (the rung just below `chosen` first), so a
    quota-fallback caller steps down one rung at a time and preserves as
    much of the user's chosen quality as headroom allows — a pro user
    who exhausts opus drops to sonnet, not all the way to haiku.

    Empty when `chosen` is already its provider's cheapest model, or when
    `chosen` isn't in the catalog at all (stale preference — the caller
    has already been resolved to a server default by then, but be safe).
    """
    catalog = settings.SEARCH_ENGINE.get("MODEL_CATALOG") or []
    same = [e["model"] for e in catalog if e.get("provider") == chosen.provider and e.get("model")]
    if chosen.model not in same:
        return []
    idx = same.index(chosen.model)
    return list(reversed(same[:idx]))


def _provider_default_choice(provider: str) -> LlmChoice:
    """That provider's server-configured default model.

    Deliberately NOT catalog-validated: `*_MODEL` is an operator escape
    hatch for pinning something the catalog doesn't list (a preview id,
    a region-specific build). `test_default_models_are_in_catalog`
    covers the committed defaults; an env override is on the operator.
    """
    cfg = settings.SEARCH_ENGINE
    if provider == "claude":
        return LlmChoice(provider="claude", model=cfg.get("CLAUDE_MODEL") or "")
    if provider == "openai":
        return LlmChoice(provider="openai", model=cfg.get("OPENAI_MODEL") or "")
    return LlmChoice(provider="gemini", model=cfg.get("GEMINI_MODEL") or "")


def _server_default_choice() -> LlmChoice:
    """The choice implied by env vars when no user preference applies."""
    provider = (settings.SEARCH_ENGINE.get("LLM_PROVIDER") or "gemini").lower()
    return _provider_default_choice(provider)


def resolve_user_choice(
    preferred_provider: str | None,
    preferred_model: str | None,
) -> LlmChoice:
    """Pick the effective `LlmChoice` for a user.

    - Both fields blank → server default.
    - Provider UNKNOWN → server default + warning.
    - Provider held back (`is_held_back`) → server default. A choice saved
      before the hold stays stored and applies again when it is lifted.
    - Provider known but model blank or stale → that PROVIDER's default
      model. A stale model is the routine outcome of a catalog refresh,
      and it must not change which provider answers the user.
    """
    provider = (preferred_provider or "").lower().strip()
    model = (preferred_model or "").strip()

    if not provider and not model:
        return _server_default_choice()

    if provider not in ("gemini", "claude", "openai"):
        log.warning(
            "User has unknown preferred_llm_provider=%r; falling back to server default",
            preferred_provider,
        )
        return _server_default_choice()

    if is_held_back(provider):
        return _server_default_choice()

    if not model or not _catalog_has(provider, model):
        if model:
            # STALE MODEL, VALID PROVIDER — the common case after a
            # catalog swap, which now happens routinely (models are
            # managed in apis/llm_models.yaml precisely so they can be
            # refreshed often). Keep the user on the provider they
            # chose: falling through to `_server_default_choice()` would
            # silently move every Claude and GPT user onto Gemini,
            # because that is the server default. The picker's own
            # same-provider fallback only fixes what's *displayed*, so
            # the mismatch would be invisible — their asks would just
            # quietly change model AND provider.
            log.info(
                "User preference (%s, %s) is no longer in MODEL_CATALOG; "
                "falling back to that provider's default",
                provider,
                model,
            )
        return _provider_default_choice(provider)

    return LlmChoice(provider=provider, model=model)


# --------------------------------------------------------------------------- #
# Effort levels (AGENT_EFFORT_LEVELS)                                          #
# --------------------------------------------------------------------------- #

# The default when a user has never expressed ANY preference. Low, by
# product decision (2026-07-28): a first-touch user gets the cheapest
# rung and upgrades deliberately. (The original flag-flip default was
# medium — pinned byte-identical to the legacy experience so the flip
# changed nothing for that cohort; that migration concern has passed.)
# Users whose legacy saved model derives a different rung, and users
# who ever picked an effort explicitly, are unaffected — this only
# covers "no preference at all".
DEFAULT_EFFORT = "low"

# The saved-preference value that means "Genos picks the effort per
# question" (UX tier model §5.3). Deliberately NOT in EFFORTS: with
# AGENT_AUTO_EFFORT off, `resolve_user_effort` treats a saved "auto"
# exactly like an unset preference (the not-in-EFFORTS branch), which
# is the whole rollback story — no migration, no special casing.
AUTO_EFFORT = "auto"


def resolve_user_effort(
    preferred_provider: str | None,
    preferred_effort: str | None,
    preferred_model: str | None,
    max_effort: str = "high",
) -> LlmChoice:
    """Effort-aware successor to `resolve_user_choice`.

    Only called when AGENT_EFFORT_LEVELS is on (callers keep using
    `resolve_user_choice` otherwise — flag-off is byte-identical).

    Resolution:
      provider — validated exactly as `resolve_user_choice` does;
        unknown → the server default provider (+ warning); held back
        (`is_held_back`) → the server default provider, keeping the effort.
      effort — the explicit field when valid; else DERIVED from the
        legacy saved model's rung (`effort_for_model`) so existing
        users keep the model they chose without any data migration;
        else DEFAULT_EFFORT. Then CLAMPED to `max_effort`.
      model — `model_for_effort(provider, effort)`, i.e. the rung.

    `max_effort` is the tier ceiling (UX tier model §5). It CLAMPS,
    never rejects: a saved `preferred_llm_effort` outlives a downgrade
    (the preference is a CustomUser column; the subscription is Stripe
    state), so the user keeps working at their ceiling instead of
    hitting a wall — the same posture as the stale-model fallback. An
    unknown ceiling is treated as "high" (permissive), mirroring
    `quota.get_max_effort`.

    The legacy fields are never written by this path — they are the
    rollback substrate (flag off → `resolve_user_choice` reads them
    exactly as before).
    """
    provider = (preferred_provider or "").lower().strip()
    if provider not in ("gemini", "claude", "openai"):
        if provider:
            log.warning(
                "User has unknown preferred_llm_provider=%r; falling back to server default",
                preferred_provider,
            )
        provider = (settings.SEARCH_ENGINE.get("LLM_PROVIDER") or "gemini").lower()
        if provider not in ("gemini", "claude", "openai"):
            provider = "gemini"

    effort = (preferred_effort or "").lower().strip()
    if effort not in EFFORTS:
        derived = settings.LLM_CATALOG.effort_for_model(provider, (preferred_model or "").strip())
        effort = derived or DEFAULT_EFFORT
    # After the derivation, so a saved Claude or GPT model still names the rung the member had.
    if is_held_back(provider):
        provider = (settings.SEARCH_ENGINE.get("LLM_PROVIDER") or "gemini").lower()
        if provider not in ("gemini", "claude", "openai"):
            provider = "gemini"

    ceiling = (max_effort or "").lower().strip()
    if ceiling not in EFFORTS:
        ceiling = "high"
    if EFFORTS.index(effort) > EFFORTS.index(ceiling):
        effort = ceiling

    return LlmChoice(
        provider=provider,
        model=settings.LLM_CATALOG.model_for_effort(provider, effort),
        effort=effort,
    )


def active_effort_profile():
    """The current request's `EffortProfile`, or None.

    None means "run on the legacy env values" — flag off, or a code
    path where no effort-carrying choice was resolved (evals, crons,
    summary views on the legacy path). EVERY reader must treat None as
    exactly today's behavior; that convention is what keeps the flag
    flip inert outside the effort path.
    """
    if not settings.SEARCH_ENGINE.get("AGENT_EFFORT_LEVELS"):
        return None
    choice = get_llm_choice()
    if choice is None or not choice.effort:
        return None
    return settings.LLM_CATALOG.efforts.get(choice.effort)


def subprocess_params(kind: str) -> GenerationParams | None:
    """Generation params for a rewrite / rerank sub-call, or None.

    These calls emit a short list, so a thinking model's default dynamic
    thinking (hundreds of tokens, seconds of latency, billed as output) buys
    nothing. `RAG_SUBPROCESS_THINKING_BUDGET` is the budget: 0 turns thinking
    off (the default), a number caps it, and "default"/empty returns None, the
    adapter's existing behaviour. Adapters other than Gemini ignore it.

    `kind` is accepted so a call can later get its own budget without touching
    every call site.
    """
    from origin.search_engine.llm.types import GenerationParams  # noqa: PLC0415

    raw = str(settings.SEARCH_ENGINE.get("RAG_SUBPROCESS_THINKING_BUDGET", "0")).strip().lower()
    if raw in ("", "default", "none"):
        return None
    try:
        budget = int(raw)
    except ValueError:
        return None
    if budget < 0:
        return None
    return GenerationParams(thinking_budget=budget)


def subprocess_model_override(kind: str, choice: LlmChoice | None) -> str | None:
    """Same-provider model pin for a sub-process LLM call, or None.

    `kind` ∈ {'rewrite', 'rerank', 'summaries'}. Precedence:

      1. The operator env override (RAG_REWRITE_MODEL /
         RAG_RERANKER_MODEL) — the per-subprocess rollback lever that
         needs no deploy. Returning None here lets the CALLER apply it,
         keeping today's code paths untouched.
      2. Flag on + a provider to pin against → the provider's
         `subprocesses` rung from llm_models.yaml. Same-provider by
         construction, so the pin can never hand one provider's id to
         another provider's adapter.
      3. None — inherit the synthesis model (today's behavior). Also the
         answer for a choice with `subprocess_pins=False` (the digest).

    Why callers pass `choice` explicitly instead of this reading the
    ContextVar: the summary calls run on the request thread BEFORE
    `set_llm_choice`, where the ContextVar is still unset — the exact
    accident that had summaries silently running on the server default.
    An explicit argument makes the model deliberate and testable.
    """
    env_key = {"rewrite": "RAG_REWRITE_MODEL", "rerank": "RAG_RERANKER_MODEL"}.get(kind)
    if env_key and (settings.SEARCH_ENGINE.get(env_key) or "").strip():
        return None  # caller's own env-override logic wins, unchanged
    if not settings.SEARCH_ENGINE.get("AGENT_EFFORT_LEVELS"):
        return None
    provider = (choice.provider if choice else "") or ""
    if not provider:
        return None
    if not choice.subprocess_pins:
        return None  # the choice opted out: inherit, exactly as with no choice
    rung = settings.LLM_CATALOG.subprocess_rungs.get(kind)
    if rung is None:
        return None
    try:
        return settings.LLM_CATALOG.model_for_rung(provider, rung)
    except Exception:  # noqa: BLE001 — a pin failure must never kill the ask
        log.warning("subprocess pin %r failed for provider %r", kind, provider)
        return None
