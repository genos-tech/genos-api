"""OpenAI embedding adapter.

Batches calls to the /v1/embeddings endpoint and retries transient
errors a couple of times with exponential backoff. Embeddings from the
text-embedding-3 family are pre-normalised, so OpenSearch can use
cosine similarity directly.

`task_type` is accepted to satisfy the `Embedder` protocol but ignored
— OpenAI's API has no equivalent to Vertex's RETRIEVAL_DOCUMENT /
RETRIEVAL_QUERY distinction.
"""

from __future__ import annotations

import logging
import threading
import time

from django.conf import settings
from openai import OpenAI

from apis.request_id import describe_exception
from origin.search_engine.embeddings.base import TaskType
from origin.search_engine.llm import spend

logger = logging.getLogger(__name__)


_client: OpenAI | None = None


def _build_client() -> OpenAI:
    api_key = settings.SEARCH_ENGINE["OPENAI_API_KEY"]
    if not api_key:
        raise RuntimeError(
            "OPENAI_API_KEY is not configured. Set it in the environment "
            "before running indexing or query embedding."
        )
    return OpenAI(api_key=api_key)


# One client per process. Built under a lock: two threads making the first call at once (a fresh
# gunicorn worker taking two requests) would each build a client, and the one that loses the race is
# garbage-collected, whose __del__ closes the HTTP connection pool under the other thread's call in
# flight ("Cannot send a request, as the client has been closed").
_client_lock = threading.Lock()


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = _build_client()
    return _client


class OpenAIEmbedder:
    @property
    def model_name(self) -> str:
        return settings.SEARCH_ENGINE["OPENAI_EMBEDDING_MODEL"]

    @property
    def dimensions(self) -> int:
        return settings.SEARCH_ENGINE["OPENAI_EMBEDDING_DIMENSIONS"]

    def embed(self, texts: list[str], task_type: TaskType) -> list[list[float]]:
        del task_type  # OpenAI has no asymmetric encoding mode.
        if not texts:
            return []
        model = self.model_name
        batch_size = settings.SEARCH_ENGINE["EMBEDDING_BATCH_SIZE"]
        client = _get_client()

        results: list[list[float]] = []
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            results.extend(_embed_with_retry(client, batch, model))
        return results


def _embed_with_retry(client: OpenAI, batch: list[str], model: str, max_retries: int = 3):
    delay = 1.0
    for attempt in range(max_retries):
        started = time.monotonic()
        try:
            resp = client.embeddings.create(model=model, input=batch)
            out = [d.embedding for d in resp.data]
            # Ledger. Instrumented HERE — at the wire — and NOT at
            # `embed_one` / `embed_texts`, which sit on an L1 lru_cache
            # wrapping an L2 Redis lookup. Recording at the API surface
            # would invent spend for calls that never left the process.
            # Only a SUCCESS is recorded: the retries above fire on
            # transient faults, and providers do not bill a rejected
            # request.
            #
            # `units` is texts embedded — what the call DID. `tokens` is
            # what it COST, and OpenAI reports it on every response.
            # These rows used to be filed `unpriced` on the stated
            # grounds that no token count existed here; it did, in this
            # object, and discarding it put a real billing line
            # permanently outside the totals.
            spend.record_units(
                unit_kind=spend.UNIT_EMBED,
                units=len(batch),
                tokens=int(getattr(getattr(resp, "usage", None), "prompt_tokens", 0) or 0),
                provider="openai",
                model=model,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            return out
        except Exception as e:  # noqa: BLE001 — rate-limit, transient net, etc.
            if attempt == max_retries - 1:
                raise
            # The type only: the error's text is the provider's response body.
            logger.warning(
                "OpenAI embedding call failed (attempt %d/%d): %s. Retrying in %.1fs.",
                attempt + 1,
                max_retries,
                describe_exception(e),
                delay,
            )
            time.sleep(delay)
            delay *= 2
