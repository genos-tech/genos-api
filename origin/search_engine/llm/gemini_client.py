"""Gemini adapter for the `ModelClient` interface.

Translates between provider-neutral types (`AgentMessage`,
`FunctionCall`, `ToolDeclaration`) and Google's `google-genai` SDK
wire types (`types.Content`, `types.Part`, `types.Tool`).

Supports two authentication modes (chosen via Django settings):

  Mode A — Gemini AI Studio API key (`GEMINI_USE_VERTEX=false`,
    default): set `GEMINI_API_KEY` from https://aistudio.google.com/apikey.

  Mode B — Vertex AI service account (`GEMINI_USE_VERTEX=true`):
    provide a GCP service-account JSON via either
    `GEMINI_SERVICE_ACCOUNT_FILE` or `GOOGLE_APPLICATION_CREDENTIALS`.
    Also requires `GEMINI_PROJECT` (and optionally `GEMINI_LOCATION`,
    default "us-central1"). The service account needs the
    `roles/aiplatform.user` role. `GEMINI_LLM_LOCATION` may override the
    region for this LLM client alone (falling back to `GEMINI_LOCATION`),
    leaving the Vertex embedder on its own region — e.g. point the LLM at
    `global` for a preview model while embeddings stay regional.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace
from typing import Any, Iterator

from django.conf import settings
from google import genai

from origin.search_engine.llm import gemini_cache, spend
from origin.search_engine.llm.types import (
    GEMINI_REFUSAL_FINISHES,
    AgentMessage,
    CallUsage,
    FunctionCall,
    GenerationParams,
    ModelRefusal,
    ToolDeclaration,
)

log = logging.getLogger(__name__)

_client: genai.Client | None = None

# Added to a caller's output cap on a model that cannot turn thinking off
# (catalog `thinking_level`): thinking is spent from the same cap, so a cap
# sized for the answer alone would cut the answer. A ceiling, not a spend.
_THINKING_HEADROOM_TOKENS = 4096


def _retry_http_options(cfg: Any):
    """HttpOptions enabling the SDK's transient-error retry, or None.

    google-genai wraps request INITIATION in a tenacity retry when
    `retry_options` is set — the streaming path included, but never
    mid-stream, so a retried call can't double-yield chunks the
    controller already consumed. Retryable by SDK default: HTTP
    408/429/500/502/503/504 plus httpx connect/timeout errors, with
    exponential backoff + jitter (initial 1s, base 2). We only pin
    `attempts` (GEMINI_RETRY_ATTEMPTS, total including the first call)
    and keep the SDK defaults for codes/delays.

    Why: a transient Vertex 429 RESOURCE_EXHAUSTED used to hard-fail
    the agent step (and poison the nightly tool_recall metric — issue
    #46); one retried call rides out quota blips instead.
    """
    from google.genai import types  # noqa: PLC0415

    attempts = int(cfg.get("GEMINI_RETRY_ATTEMPTS") or 0)
    if attempts <= 1:
        return None
    return types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=attempts))


def _build_client() -> genai.Client:
    """Construct the underlying Gemini SDK client from settings."""
    cfg = settings.SEARCH_ENGINE
    http_options = _retry_http_options(cfg)

    if cfg.get("GEMINI_USE_VERTEX"):
        project = cfg.get("GEMINI_PROJECT") or ""
        # Prefer the LLM-specific region when set, so the agent can reach a
        # model (e.g. a *-preview) that a shared regional endpoint doesn't
        # serve, WITHOUT moving the Vertex embedder (which reads
        # GEMINI_LOCATION) off the region its index was built in. Falls
        # back to GEMINI_LOCATION, then us-central1. See settings.py.
        location = cfg.get("GEMINI_LLM_LOCATION") or cfg.get("GEMINI_LOCATION") or "us-central1"
        sa_file = cfg.get("GEMINI_SERVICE_ACCOUNT_FILE") or ""
        if not project:
            raise RuntimeError(
                "GEMINI_USE_VERTEX=true but GEMINI_PROJECT is not set. "
                "Set it to your GCP project id."
            )
        if sa_file:
            # Explicit service-account file → load credentials directly
            # rather than relying on the GOOGLE_APPLICATION_CREDENTIALS
            # convention, so the JSON doesn't have to live at a fixed
            # path.
            from google.oauth2 import service_account  # noqa: PLC0415

            credentials = service_account.Credentials.from_service_account_file(
                sa_file,
                scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
            return genai.Client(
                vertexai=True,
                project=project,
                location=location,
                credentials=credentials,
                http_options=http_options,
            )
        # No explicit file → fall through to Application Default
        # Credentials (reads GOOGLE_APPLICATION_CREDENTIALS automatically).
        return genai.Client(
            vertexai=True, project=project, location=location, http_options=http_options
        )

    # Mode A: plain API key.
    api_key = cfg.get("GEMINI_API_KEY") or ""
    if not api_key:
        raise RuntimeError(
            "Neither GEMINI_API_KEY nor GEMINI_USE_VERTEX is configured. "
            "For Gemini AI Studio, set GEMINI_API_KEY. For Vertex AI, "
            "set GEMINI_USE_VERTEX=true plus GEMINI_PROJECT and "
            "GEMINI_SERVICE_ACCOUNT_FILE (or GOOGLE_APPLICATION_CREDENTIALS)."
        )
    return genai.Client(api_key=api_key, http_options=http_options)


# One client per process. Built under a lock: two threads making the first call at once (a fresh
# gunicorn worker taking two requests) would each build a client, and the one that loses the race is
# garbage-collected, whose __del__ closes the HTTP connection pool under the other thread's call in
# flight ("Cannot send a request, as the client has been closed").
_client_lock = threading.Lock()


def _get_client() -> genai.Client:
    """Singleton accessor — builds the SDK client on first call."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = _build_client()
    return _client


class GeminiClient:
    """`ModelClient` adapter backed by Google's `google-genai` SDK."""

    def generate_step(
        self,
        messages: list[AgentMessage],
        tools: list[ToolDeclaration],
        system_instruction: str,
        *,
        model_override: str | None = None,
        usage_sink: CallUsage | None = None,
        params: GenerationParams | None = None,
    ) -> Iterator[tuple[str | None, FunctionCall | None]]:
        """Stream one model turn against the given history.

        Yields `(text_chunk, None)` for incremental text and
        `(None, FunctionCall)` for each function call the model
        requests. The controller assembles these into the agent loop.
        """
        from google.genai import types  # noqa: PLC0415

        model = model_override or settings.SEARCH_ENGINE["GEMINI_MODEL"]
        sdk_messages = _messages_to_sdk(
            messages, types, group=settings.LLM_CATALOG.group_parallel_calls(model)
        )
        sdk_tools = _tools_to_sdk(tools, types) if tools else None
        level = settings.LLM_CATALOG.thinking_level(model)

        # Gemini has NO env-configured output cap (server-side default
        # applies), so the config kwarg is added only when a per-call
        # cap is requested — a params-less call stays byte-identical.
        config_kwargs: dict[str, Any] = {
            "tools": sdk_tools,
            "system_instruction": system_instruction,
        }
        # Sent unless the catalog says this model does not honour it.
        # Gemini 3.x on Vertex accepts `temperature` and IGNORES it
        # (measured MIP-859 on gemini-3.8-flash: temperature=0.0 and 2.0
        # both gave the same answer 10/10), so the 0.2 never made output
        # more deterministic. A model that declares `supports_temperature:
        # false` gets no `temperature`, so a later Google change from
        # "ignored" to "rejected" cannot 400 it. Undeclared / uncatalogued
        # models keep the exact request they always got.
        if settings.LLM_CATALOG.supports_temperature(model):
            config_kwargs["temperature"] = 0.2
        output_cap = (params.max_output_tokens if params else None) or 0
        if output_cap and level:
            output_cap += _THINKING_HEADROOM_TOKENS
        if output_cap:
            config_kwargs["max_output_tokens"] = output_cap
        # Thinking bills at the OUTPUT rate ($7.50/1M on 3.6-flash) and
        # is uncontrolled by default. `is not None` matters: 0 is a real
        # value ("thinking off"), absence means the model's own default.
        if level:
            # No `thinking_budget` on these models (400) and no "off": a caller
            # that bounded thinking at all gets the lowest level.
            asked = params is not None and params.thinking_budget is not None
            config_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level="LOW" if asked else level.upper()
            )
        elif params and params.thinking_budget is not None:
            config_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_budget=params.thinking_budget
            )
        # Explicit prefix cache (GEMINI_EXPLICIT_CACHE, default off).
        # When an entry exists/creates, the system prompt + tool
        # declarations travel by reference and bill at the cached rate
        # on EVERY step — implicit caching measurably misses about half
        # the time on this exact prefix (see llm/gemini_cache.py). The
        # cache carries system + tools, so both leave the per-call
        # config; `None` from the helper means "send the full prefix",
        # byte-identical to today. Once the conversation has outgrown the
        # prefix the cache is skipped for this call: a request that uses one
        # gets no implicit caching for the rest of its prompt, so every tool
        # result would be re-sent at the full rate (MIP-937, see
        # `gemini_cache.history_outgrew_prefix`).
        cached_name: str | None = None
        if (
            sdk_tools
            and settings.SEARCH_ENGINE.get("GEMINI_EXPLICIT_CACHE")
            and settings.LLM_CATALOG.supports_explicit_cache(model)
            and not gemini_cache.history_outgrew_prefix(system_instruction, tools, messages)
        ):
            cached_name = gemini_cache.prefix_cache_name(
                client=_get_client(),
                model=model,
                system_instruction=system_instruction,
                tools=tools,
                sdk_tools=sdk_tools,
            )
            if cached_name:
                config_kwargs["cached_content"] = cached_name
                config_kwargs.pop("tools")
                config_kwargs.pop("system_instruction")
        config = types.GenerateContentConfig(**config_kwargs)

        # Cost accounting. The sink is filled and recorded in a
        # `finally` so a stream that dies part-way through still lands
        # in the ledger: the provider bills whatever it already
        # generated, and this is a generator, so a mid-stream raise or a
        # `GeneratorExit` skips anything written after the loop.
        # `last_usage_metadata` is initialised HERE, before the try, or
        # a failure to open the stream would make the finally raise
        # NameError over the real exception.
        sink = usage_sink if usage_sink is not None else CallUsage()
        # Stamp identity on the sink NOW, not at fill time: an
        # aborted call never reaches `_fill_usage_sink`, and a ledger
        # row with no provider or model cannot be reconciled against
        # any invoice.
        sink.provider = "gemini"
        sink.model = model
        # 0 = no cap sent: the model's own maximum applies (and thinking shares it).
        sink.output_cap = output_cap
        last_usage_metadata: Any = None
        started = time.monotonic()
        call_error = ""
        try:
            stream = _get_client().models.generate_content_stream(
                model=model,
                contents=sdk_messages,
                config=config,
            )
            # Parallel function calls — when Gemini 3 emits multiple
            # function_call parts in one response, only the FIRST part
            # carries a `thought_signature`; the rest come back with
            # `None`. Our controller splits those parallel calls into
            # separate assistant Content turns when echoing, so each
            # split-out call needs its OWN signature or Gemini 3 rejects
            # the request with:
            #   400 INVALID_ARGUMENT: Function call is missing a
            #   thought_signature in functionCall parts.
            # Replicating the shared signature to every split-out call
            # works (verified against the live API): the model treats
            # them as part of the same reasoning block. Track the last
            # signature we saw in THIS stream and back-fill missing ones
            # — scope is one `generate_step` call so we never leak a
            # signature from a prior turn.
            last_seen_signature: bytes | None = None
            yielded_anything = False
            refused_by = ""
            # Capture the last `usage_metadata` we see in any chunk —
            # only the final chunk carries the meaningful totals, but
            # peeking at every chunk avoids assuming chunk order. Logged
            # below the stream so we can verify Gemini implicit caching
            # is actually firing (cached_content_token_count > 0). This
            # per-chunk peek is also what makes partial cost capture
            # free on an aborted stream — the last totals seen are
            # already in hand when the finally runs.
            for chunk in stream:
                usage = getattr(chunk, "usage_metadata", None)
                if usage is not None:
                    last_usage_metadata = usage
                # A blocked PROMPT comes back as a chunk with no candidates and a block
                # reason (MIP-1525): nothing is generated, so without noting it here the loop
                # would call the empty call an "empty response".
                block = _enum_name(
                    getattr(getattr(chunk, "prompt_feedback", None), "block_reason", None)
                )
                if block and block != "BLOCKED_REASON_UNSPECIFIED":
                    sink.block_reason = block
                # A streaming chunk's candidates carry content.parts —
                # each part is either a text fragment or a function
                # call. Yield them in order so the controller sees the
                # same interleaving the model emitted.
                candidates = getattr(chunk, "candidates", None) or []
                for cand in candidates:
                    finish = _finish_reason(cand)
                    if finish:
                        sink.stop_reason = finish
                        if finish == "MAX_TOKENS":
                            sink.truncated = True
                        if finish in _REFUSAL_FINISHES:
                            refused_by = finish
                    content = getattr(cand, "content", None)
                    if content is None:
                        continue
                    parts = getattr(content, "parts", None) or []
                    for part in parts:
                        # Update the carry-forward signature ANY time we
                        # see one, regardless of part kind — text parts
                        # in reasoning mode can carry signatures too.
                        part_sig = getattr(part, "thought_signature", None)
                        if part_sig is not None:
                            last_seen_signature = part_sig

                        fcall = getattr(part, "function_call", None)
                        if fcall is not None:
                            # Use this part's own signature when set;
                            # otherwise the most recent one we saw in
                            # this response (covers parallel calls 2+).
                            sig_for_call = part_sig or last_seen_signature
                            yielded_anything = True
                            yield (None, _sdk_function_call_to_neutral(fcall, sig_for_call))
                            continue
                        text = getattr(part, "text", None)
                        if text:
                            yielded_anything = True
                            yield (text, None)

            _log_usage(last_usage_metadata, model)
            # The safety layer ended a call that produced nothing: a refusal, as Claude's
            # `refusal` is, not an "empty response". After a partial answer the text stays.
            if refused_by and not yielded_anything:
                raise ModelRefusal("gemini", model, refused_by)
        except ModelRefusal as exc:
            # A declined request is an outcome, not a failure: no traceback, and the explicit
            # cache (if any) is fine, so it is not forgotten.
            call_error = f"refusal:{exc.category or 'n/a'}"
            log.info("Gemini declined a request: %s", exc)
            raise
        except BaseException as exc:
            # BaseException so a client disconnect (GeneratorExit) is
            # recorded too — those calls were billed like any other.
            call_error = f"{type(exc).__name__}: {exc}"[:200]
            if isinstance(exc, Exception):
                log.exception("Gemini generate_step failed")
                # If this call referenced an explicit cache, assume the
                # name went stale (expired/deleted server-side) and drop
                # it — the NEXT step then recreates instead of failing
                # on the same dead name for the rest of the loop. Cheap
                # to be wrong: an unnecessary forget costs one create.
                if cached_name:
                    gemini_cache.forget(cached_name)
            raise
        finally:
            try:
                _fill_usage_sink(sink, last_usage_metadata, model)
                spend.record_llm_call(
                    sink,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    error=call_error,
                )
            except Exception:  # noqa: BLE001 — accounting never breaks generation
                log.debug("Gemini spend capture failed", exc_info=True)


# --------------------------------------------------------------------------- #
# Implicit-cache observability                                                #
# --------------------------------------------------------------------------- #


_REFUSAL_FINISHES = GEMINI_REFUSAL_FINISHES


def _enum_name(raw: Any) -> str:
    """An SDK enum (or a stub's string, or a dotted `str()` of the enum) as its bare upper-case
    name ("MAX_TOKENS", "SAFETY", ...), "" if there is none."""
    if raw is None:
        return ""
    name = getattr(raw, "name", None) or raw
    if not isinstance(name, str):
        return ""
    return name.rsplit(".", 1)[-1].strip().upper()


def _finish_reason(candidate: Any) -> str:
    """The candidate's finish reason as its bare name ("STOP", "MAX_TOKENS", ...), "" if none.

    The SDK gives an enum (`FinishReason.MAX_TOKENS`); a stub or an older SDK may give the string
    or a dotted `str()` of the enum, so normalise all three to the last dotted part."""
    return _enum_name(getattr(candidate, "finish_reason", None))


def _log_usage(usage: Any, model: str) -> None:
    """Log Gemini response usage_metadata so we can see implicit-cache
    hit rate. Implicit caching is on by default on Gemini 2.5+/3.x; this
    just makes the savings visible. `cached_content_token_count > 0`
    means the prompt prefix (system_instruction + tools + earlier turns)
    was served from cache and billed at the cached rate.

    Gated on `LLM_LOG_USAGE_METADATA` (default off) so production logs
    stay quiet unless an operator flips it on.
    """
    if usage is None:
        return
    if not settings.SEARCH_ENGINE.get("LLM_LOG_USAGE_METADATA", False):
        return
    prompt_n = getattr(usage, "prompt_token_count", None) or 0
    cached_n = getattr(usage, "cached_content_token_count", None) or 0
    cand_n = getattr(usage, "candidates_token_count", None) or 0
    thought_n = getattr(usage, "thoughts_token_count", None) or 0
    tool_n = getattr(usage, "tool_use_prompt_token_count", None) or 0
    total_n = getattr(usage, "total_token_count", None) or 0
    cache_pct = round((cached_n / prompt_n) * 100) if prompt_n else 0
    log.info(
        "gemini usage model=%s prompt=%d cached=%d (%d%%) candidates=%d "
        "thoughts=%d tool_prompt=%d total=%d",
        model,
        prompt_n,
        cached_n,
        cache_pct,
        cand_n,
        thought_n,
        tool_n,
        total_n,
    )


def _fill_usage_sink(sink: CallUsage, usage: Any, model: str) -> None:
    """Copy Gemini `usage_metadata` into the neutral per-call sink.

    Best-effort and total-swallow: metric capture must never break
    generation. `prompt_token_count` is Gemini's TOTAL prompt including
    the cached prefix, so the uncached remainder is prompt - cached (the
    neutral schema keeps the two split, matching Anthropic's shape).
    """
    sink.provider = "gemini"
    sink.model = model
    if usage is None:
        return
    try:
        prompt_n = int(getattr(usage, "prompt_token_count", None) or 0)
        cached_n = int(getattr(usage, "cached_content_token_count", None) or 0)
        sink.cached_tokens = cached_n
        # Neutral `prompt_tokens` = uncached remainder (never negative).
        sink.prompt_tokens = max(prompt_n - cached_n, 0)
        sink.output_tokens = int(getattr(usage, "candidates_token_count", None) or 0)
        sink.thought_tokens = int(getattr(usage, "thoughts_token_count", None) or 0)
        sink.tool_prompt_tokens = int(getattr(usage, "tool_use_prompt_token_count", None) or 0)
        sink.total_tokens = int(getattr(usage, "total_token_count", None) or 0)
    except Exception:  # noqa: BLE001 — metrics must not break generation
        log.debug("Gemini usage sink fill failed", exc_info=True)


# --------------------------------------------------------------------------- #
# Translation helpers — neutral types <-> google-genai SDK types              #
# --------------------------------------------------------------------------- #


def _messages_to_sdk(messages: list[AgentMessage], types: Any, *, group: bool) -> list:
    """Translate the history; with `group`, rebuild each parallel turn.

    The loop keeps parallel calls as (call, result), (call, result) pairs, each
    call carrying the first one's thought signature (see the back-fill in
    `generate_step`). Gemini 4 rejects both the interleaving and the copied
    signature, so consecutive pairs with the SAME signature (only a copy can be
    identical) become one model turn with all the calls, the signature on the
    first only, then one user turn with all the results in the same order.
    """
    if not group:
        return [_message_to_sdk(m, types) for m in messages]

    def signature(i: int) -> bytes | None:
        """The signature of the (call, result) pair starting at `i`, or None."""
        if i + 1 >= len(messages) or messages[i + 1].role != "tool_response":
            return None
        call = messages[i].function_call if messages[i].role == "assistant" else None
        return call.thought_signature if call is not None else None

    out: list = []
    i = 0
    while i < len(messages):
        head = signature(i)
        if head is None:
            out.append(_message_to_sdk(messages[i], types))
            i += 1
            continue
        calls = [_message_to_sdk(messages[i], types).parts[0]]
        results = [_message_to_sdk(messages[i + 1], types).parts[0]]
        i += 2
        while signature(i) == head:
            follower = replace(messages[i].function_call, thought_signature=None)
            calls.append(
                _message_to_sdk(replace(messages[i], function_call=follower), types).parts[0]
            )
            results.append(_message_to_sdk(messages[i + 1], types).parts[0])
            i += 2
        out.append(types.Content(role="model", parts=calls))
        out.append(types.Content(role="user", parts=results))
    return out


def _message_to_sdk(msg: AgentMessage, types: Any):
    """Translate one `AgentMessage` into a `types.Content` turn."""
    if msg.role == "user":
        return types.Content(
            role="user",
            parts=[types.Part(text=msg.text or "")],
        )
    if msg.role == "assistant":
        if msg.function_call is not None:
            # Build Part kwargs dynamically so we only set
            # `thought_signature` when we actually captured one — old
            # SDK versions whose Part type rejects unknown kwargs
            # stay happy, and we don't accidentally send a `None`
            # signature that the API might reject.
            part_kwargs: dict[str, Any] = {
                "function_call": types.FunctionCall(
                    name=msg.function_call.name,
                    args=dict(msg.function_call.args),
                ),
            }
            if msg.function_call.thought_signature is not None:
                part_kwargs["thought_signature"] = msg.function_call.thought_signature
            return types.Content(
                role="model",
                parts=[types.Part(**part_kwargs)],
            )
        return types.Content(
            role="model",
            parts=[types.Part(text=msg.text or "")],
        )
    if msg.role == "tool_response":
        return types.Content(
            role="user",
            parts=[
                types.Part.from_function_response(
                    name=msg.function_response_name or "",
                    response=msg.function_response or {},
                )
            ],
        )
    raise ValueError(f"Unknown AgentMessage role: {msg.role!r}")


def _tools_to_sdk(tools: list[ToolDeclaration], types: Any) -> list:
    """Translate neutral tool declarations into the SDK's `types.Tool`."""
    declarations = [
        types.FunctionDeclaration(
            name=t.name,
            description=t.description,
            parameters=t.parameters_schema,
        )
        for t in tools
    ]
    return [types.Tool(function_declarations=declarations)]


def _sdk_function_call_to_neutral(
    fcall: Any,
    thought_signature: bytes | None = None,
) -> FunctionCall:
    """Convert a Gemini SDK function-call object to neutral `FunctionCall`.

    `thought_signature` comes from the surrounding `Part` (not the
    function-call object itself) and is required by Gemini 3+ when we
    echo this call back as part of the assistant turn — see
    `FunctionCall.thought_signature` in `types.py` for the rationale.
    """
    return FunctionCall(
        name=getattr(fcall, "name", "") or "",
        args=dict(getattr(fcall, "args", {}) or {}),
        thought_signature=thought_signature,
    )
