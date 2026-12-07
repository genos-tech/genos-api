"""Claude (Anthropic) adapter for the `ModelClient` interface.

Translates between provider-neutral types (`AgentMessage`,
`FunctionCall`, `ToolDeclaration`) and Anthropic's Messages API.

Two notable shape differences vs. Gemini:

1. **Roles**: Anthropic has only `user` and `assistant`. Tool calls
   live inside assistant messages as `tool_use` content blocks; tool
   results live inside user messages as `tool_result` content blocks.

2. **Tool-use IDs**: every `tool_use` carries an `id`, and the matching
   `tool_result` must reference it via `tool_use_id`. Our neutral
   `AgentMessage` doesn't carry one (Gemini doesn't need it), so we
   synthesize sequential ids (`call_0`, `call_1`, ...) by walking the
   message history in order: each `assistant.function_call` gets the
   next id, and the very next `tool_response` reuses it. The controller
   always appends function-call + function-response turns adjacent, so
   order-based correlation is reliable.

3. **JSON Schema types**: the existing tool definitions use Gemini's
   UPPERCASE form ("OBJECT", "STRING", ...). Anthropic accepts only
   standard lowercase JSON Schema. We normalize via
   `llm/schema.normalize_schema` — the tool definitions stay unchanged.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Iterator

import anthropic
from anthropic.lib.streaming import TextEvent
from django.conf import settings

from origin.search_engine.llm import spend
from origin.search_engine.llm.schema import normalize_schema
from origin.search_engine.llm.types import (
    AgentMessage,
    CallUsage,
    FunctionCall,
    GenerationParams,
    ModelRefusal,
    ToolDeclaration,
)

log = logging.getLogger(__name__)

_client: anthropic.Anthropic | None = None

# For the streamed call, in place of the SDK's 10-minute default. `read` is the
# longest silence between two pieces of the response, not a cap on the whole
# answer: a long streamed answer keeps arriving (pings included) and is not cut.
# Per call, not on the client: the eval commands share the client without
# streaming, where `read` would cap the whole answer.
_STREAM_TIMEOUT = anthropic.Timeout(connect=5.0, read=60.0, write=30.0, pool=10.0)


def _build_client() -> anthropic.Anthropic:
    api_key = settings.SEARCH_ENGINE.get("CLAUDE_API_KEY") or ""
    if not api_key:
        raise RuntimeError(
            "LLM_PROVIDER=claude but CLAUDE_API_KEY is not set. "
            "Get a key from https://console.anthropic.com/ and set "
            "CLAUDE_API_KEY in the environment."
        )
    return anthropic.Anthropic(api_key=api_key)


# One client per process. Built under a lock: two threads making the first call at once (a fresh
# gunicorn worker taking two requests) would each build a client, and the one that loses the race is
# garbage-collected, whose __del__ closes the HTTP connection pool under the other thread's call in
# flight ("Cannot send a request, as the client has been closed").
_client_lock = threading.Lock()


def _get_client() -> anthropic.Anthropic:
    """Singleton accessor for the Anthropic SDK client."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = _build_client()
    return _client


# --------------------------------------------------------------------------- #
# Usage / cache observability                                                 #
# --------------------------------------------------------------------------- #


def _log_usage(usage: Any, model: str) -> None:
    """Log Claude response usage so we can attribute per-model cost and
    see whether prompt caching is firing. Mirrors
    `gemini_client._log_usage` (same `LLM_LOG_USAGE_METADATA` gate).

    Anthropic reports `input_tokens` as the *uncached* prompt remainder;
    the cached prefix (system + tools + earlier turns) shows up as
    `cache_read_input_tokens` (billed ~0.1x) and freshly-written cache as
    `cache_creation_input_tokens` (~1.25x). Total prompt =
    input + cache_read + cache_write. Both cache fields stay 0 until
    `cache_control` breakpoints are added to the request, so a nonzero
    `cache_read` is the signal that prompt caching
    (LLM_TIER_COST_OPTIMIZATION.md §8.2) actually works on this backend.

    Gated on `LLM_LOG_USAGE_METADATA` (default off) so production logs
    stay quiet unless an operator flips it on.
    """
    if usage is None:
        return
    if not settings.SEARCH_ENGINE.get("LLM_LOG_USAGE_METADATA", False):
        return
    input_n = getattr(usage, "input_tokens", None) or 0
    output_n = getattr(usage, "output_tokens", None) or 0
    cache_write_n = getattr(usage, "cache_creation_input_tokens", None) or 0
    cache_read_n = getattr(usage, "cache_read_input_tokens", None) or 0
    billed_input = input_n + cache_write_n + cache_read_n
    cache_pct = round((cache_read_n / billed_input) * 100) if billed_input else 0
    log.info(
        "claude usage model=%s input=%d cache_write=%d cache_read=%d "
        "(%d%% cached) output=%d",
        model,
        input_n,
        cache_write_n,
        cache_read_n,
        cache_pct,
        output_n,
    )


def _fill_usage_sink(sink: CallUsage, usage: Any, model: str) -> None:
    """Copy Anthropic usage into the neutral per-call sink.

    Anthropic reports `input_tokens` as the uncached prompt remainder,
    the cached prefix as `cache_read_input_tokens`, and freshly-written
    cache as `cache_creation_input_tokens` — a natural fit for the
    neutral schema's prompt / cached / cache_write split. `output_tokens`
    already folds in extended-thinking tokens, so `thought_tokens` stays
    0. Best-effort; never raises.
    """
    sink.provider = "claude"
    sink.model = model
    if usage is None:
        return
    try:
        input_n = int(getattr(usage, "input_tokens", None) or 0)
        cache_read_n = int(getattr(usage, "cache_read_input_tokens", None) or 0)
        cache_write_n = int(getattr(usage, "cache_creation_input_tokens", None) or 0)
        output_n = int(getattr(usage, "output_tokens", None) or 0)
        sink.prompt_tokens = input_n
        sink.cached_tokens = cache_read_n
        sink.cache_write_tokens = cache_write_n
        sink.output_tokens = output_n
        # Anthropic reports no grand total — sum the parts so the
        # aggregator has a consistent field across providers.
        sink.total_tokens = input_n + cache_read_n + cache_write_n + output_n
    except Exception:  # noqa: BLE001 — metrics must not break generation
        log.debug("Claude usage sink fill failed", exc_info=True)


class ClaudeClient:
    """`ModelClient` adapter backed by Anthropic's Messages API."""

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

        Same contract as `GeminiClient.generate_step` — yields
        `(text_chunk, None)` for incremental text and
        `(None, FunctionCall)` for each function call.
        """
        # Cost accounting — see the note in gemini_client. Recorded in a
        # `finally` so a stream that dies part-way through is still
        # billed in the ledger, because the provider billed it.
        sink = usage_sink if usage_sink is not None else CallUsage()
        started = time.monotonic()
        call_error = ""

        sdk_messages = _messages_to_anthropic(messages)
        sdk_tools = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": normalize_schema(t.parameters_schema),
            }
            for t in tools
        ]
        # Prompt caching (§8.2): one breakpoint on the LAST tool caches
        # everything up to and including the declarations block — the
        # ~13k-token prefix that is identical on every agent call.
        # Deliberately on the TOOLS block and not on `system`: tools
        # precede system in Anthropic's prompt order, and the ask path
        # appends per-run `system_extra` context to the system string —
        # a system breakpoint would place the boundary after text that
        # VARIES per run and never hit. `_log_usage` / the CallUsage
        # sink already read cache_read/cache_creation tokens, so the
        # effect is visible in AgentLlmCall telemetry immediately.
        if sdk_tools and settings.SEARCH_ENGINE.get("CLAUDE_PROMPT_CACHE"):
            sdk_tools[-1]["cache_control"] = {"type": "ephemeral"}

        model = model_override or settings.SEARCH_ENGINE["CLAUDE_MODEL"]
        # Stamp identity on the sink NOW, not at fill time: an
        # aborted call never reaches `_fill_usage_sink`, and a ledger
        # row with no provider or model cannot be reconciled against
        # any invoice.
        sink.provider = "claude"
        sink.model = model
        # Per-call cap wins; the env cap stays the fallback so a
        # params-less call is byte-identical to pre-GenerationParams.
        max_tokens = (params.max_output_tokens if params else None) or int(
            settings.SEARCH_ENGINE.get("CLAUDE_MAX_TOKENS", 4096)
        )
        sink.output_cap = max_tokens

        # Extended-thinking models reject `temperature` outright (400
        # invalid_request_error); the rest honour the 0.2
        # deterministic-leaning bias we want.
        #
        # Which models those are is DATA, declared per model in
        # `apis/llm_models.yaml` — this used to be a
        # `startswith("claude-opus-4-7")` string test, which silently
        # stopped covering the family the moment a new thinking model was
        # added to the catalog. That is precisely what happens on every
        # model swap, so the check has to live next to the model list.
        #
        # An UNKNOWN model (operator pinned a preview id via CLAUDE_MODEL)
        # keeps the old send-it behaviour — see `supports_temperature`.
        stream_kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system_instruction,
            "tools": sdk_tools or anthropic.NOT_GIVEN,
            "messages": sdk_messages,
        }
        if settings.LLM_CATALOG.supports_temperature(model):
            stream_kwargs["temperature"] = 0.2

        # Thinking + effort, per model, from the catalog (`effort:`).
        # Claude Haiku 5.5 / Sonnet 5.5 / Opus 5.5 run adaptive thinking
        # BY DEFAULT and spend its tokens from the same `max_tokens`
        # budget as the answer, and their default effort differs per
        # model (medium on Haiku and Opus, high on Sonnet) — so a client
        # that sends nothing gets whatever each model's default happens
        # to be. A catalog entry that declares `effort:` pins both
        # explicitly. An entry that does not (older ids, and any model an
        # operator pins via CLAUDE_MODEL that is not in the catalog) gets
        # the request it always got: Haiku 4.5 rejects adaptive thinking
        # and `effort` outright, so this must never be sent blindly.
        effort = settings.LLM_CATALOG.request_effort(model)
        if effort:
            stream_kwargs["thinking"] = {"type": "adaptive"}
            stream_kwargs["output_config"] = {"effort": effort}

        yielded_tool_use = False
        try:
            with _get_client().messages.stream(**stream_kwargs, timeout=_STREAM_TIMEOUT) as stream:
                for event in stream:
                    # Text deltas: one TextEvent per incremental token
                    # batch. (Helper events from `messages.stream` —
                    # not the raw protocol events.)
                    if isinstance(event, TextEvent):
                        if event.text:
                            yield (event.text, None)
                        continue
                    # End-of-content-block fires as either
                    # RawContentBlockStopEvent (text blocks) or
                    # ParsedContentBlockStopEvent (tool_use blocks,
                    # which carry the fully-assembled `content_block`).
                    # The SDK class hierarchy is awkward, so we
                    # discriminate by event.type + presence of
                    # `content_block` — works across SDK versions and
                    # both event flavors.
                    if getattr(event, "type", None) == "content_block_stop":
                        block = getattr(event, "content_block", None)
                        if block is not None and getattr(block, "type", None) == "tool_use":
                            yielded_tool_use = True
                            yield (
                                None,
                                FunctionCall(
                                    name=getattr(block, "name", "") or "",
                                    args=dict(getattr(block, "input", {}) or {}),
                                ),
                            )
                        continue
                    # All other events (message_start, message_delta,
                    # input_json_delta, content_block_start, etc.) are
                    # informational — the high-level helpers above give
                    # us all we need.
                # Usage telemetry, after the stream is fully drained.
                # Observability only — a logging failure must never break
                # generation, so swallow everything here.
                final_message = None
                try:
                    final_message = stream.get_final_message()
                    final_usage = final_message.usage
                    _log_usage(final_usage, model)
                    _fill_usage_sink(sink, final_usage, model)
                except Exception:
                    log.debug("Claude usage logging failed", exc_info=True)
                # Refusals (MIP-859). Claude's safety layer declines with
                # HTTP 200 and `stop_reason == "refusal"` — the stream
                # ends normally, often with NO content, so without this
                # check the loop sees an empty step and reports "Model
                # returned an empty response". Checked AFTER the usage
                # block (the declined call is billed like any other and
                # its row must be sized) and OUTSIDE its try, whose
                # blanket except exists for logging and must not swallow
                # this. Branch on stop_reason only: `stop_details` and
                # its `category` can be null on a real refusal.
                stop_reason = getattr(final_message, "stop_reason", None)
                if stop_reason == "refusal":
                    details = getattr(final_message, "stop_details", None)
                    category = getattr(details, "category", None)
                    raise ModelRefusal(
                        "claude", model, category if isinstance(category, str) else None
                    )
                if isinstance(stop_reason, str):
                    sink.stop_reason = stop_reason
                if stop_reason == "model_context_window_exceeded":
                    # The window filled before the reply ended: cut off like `max_tokens`, but
                    # a larger output cap cannot help, so the controller never retries it.
                    sink.truncated = True
                    sink.partial_call = yielded_tool_use
                if stop_reason == "max_tokens":
                    # The reply (a tool call's arguments included: the SDK hands back
                    # whatever JSON had arrived) ends mid-way; the controller reads this.
                    sink.truncated = True
                    # A tool_use yielded before this stop may be the one that was cut off.
                    sink.partial_call = yielded_tool_use
                    # Adaptive thinking spends from the same budget as the
                    # answer, so a small cap can end a turn before any text.
                    log.warning(
                        "claude %s hit max_tokens=%s (output=%s) — the answer may be "
                        "truncated or empty; thinking shares this budget",
                        model,
                        max_tokens,
                        sink.output_tokens,
                    )
        except ModelRefusal as exc:
            # A declined request is an outcome, not a crash: no traceback,
            # and the spend row carries the reason.
            call_error = f"refusal:{exc.category or 'n/a'}"
            log.info("Claude declined a request: %s", exc)
            raise
        except BaseException as exc:
            # BaseException so a client disconnect (GeneratorExit) is
            # recorded too — that call was billed like any other.
            call_error = f"{type(exc).__name__}: {exc}"[:200]
            if isinstance(exc, Exception):
                log.exception("Claude generate_step failed")
            raise
        finally:
            # Usage comes only from `get_final_message()`, which an
            # aborted stream never reaches — so an abandoned Claude call
            # records a zero-token `incomplete` row rather than a sized
            # one. Honest, and better than the silence it replaces;
            # sizing it needs incremental message_start/message_delta
            # parsing and is deliberately deferred.
            try:
                spend.record_llm_call(
                    sink,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    error=call_error,
                )
            except Exception:  # noqa: BLE001 — accounting never breaks generation
                log.debug("Claude spend capture failed", exc_info=True)


# --------------------------------------------------------------------------- #
# Translation helpers                                                         #
# --------------------------------------------------------------------------- #


def _messages_to_anthropic(messages: list[AgentMessage]) -> list[dict[str, Any]]:
    """Translate neutral `AgentMessage`s into Anthropic Messages-API turns.

    Synthesizes `tool_use` ids (`call_0`, `call_1`, ...) by walking
    function-call assistant turns in order and reusing the same id
    for the immediately-following `tool_response`. See module docstring.
    """
    out: list[dict[str, Any]] = []
    next_call_index = 0
    pending_tool_use_id: str | None = None  # set after a function_call assistant turn

    for m in messages:
        if m.role == "user":
            out.append({"role": "user", "content": m.text or ""})
            pending_tool_use_id = None
            continue

        if m.role == "assistant":
            if m.function_call is not None:
                tool_use_id = f"call_{next_call_index}"
                next_call_index += 1
                out.append(
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": tool_use_id,
                                "name": m.function_call.name,
                                "input": dict(m.function_call.args),
                            }
                        ],
                    }
                )
                pending_tool_use_id = tool_use_id
                continue
            # Plain text assistant turn.
            out.append({"role": "assistant", "content": m.text or ""})
            pending_tool_use_id = None
            continue

        if m.role == "tool_response":
            if pending_tool_use_id is None:
                # Defensive: this shouldn't happen given the controller
                # always pairs function-call + tool-response. Fall back
                # to a fresh synthetic id so the SDK doesn't reject the
                # request outright; log so the misuse surfaces.
                log.warning(
                    "tool_response without a preceding assistant function_call; "
                    "synthesizing fresh id"
                )
                pending_tool_use_id = f"call_{next_call_index}"
                next_call_index += 1
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": pending_tool_use_id,
                            # Anthropic accepts a string here. JSON-encode
                            # the dict so the model sees structured data.
                            "content": json.dumps(m.function_response or {}, ensure_ascii=False),
                        }
                    ],
                }
            )
            pending_tool_use_id = None
            continue

        raise ValueError(f"Unknown AgentMessage role: {m.role!r}")

    return out



