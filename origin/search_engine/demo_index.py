"""Index a demo team's sample content in seconds (MIP-3245).

`ingest_all` embeds one chunk at a time, which made a new demo workspace fully searchable only
after about 95 s. A demo team is indexed in three steps instead, ending in the same documents:

1. write the chunks without vectors, so keyword search finds them at once;
2. get the vectors: every demo team is seeded with the same sample, so most come from the cache
   (keyed by model and text hash, holding no text); the rest are embedded several at a time.
   Only a team's first pass adds to the cache: later passes also see what the visitor wrote;
3. the ordinary pass over the same chunks, with those vectors.

A visitor's first build also runs step 1 alone, in the web process, as soon as the content is
committed (`write_keywords`): the child process that does the rest starts several seconds later.
There the cached vectors are written along with the text (no AI call), so for them search by meaning
is ready as soon as search by keyword is (MIP-3258).

Only demo teams take this path. If step 1 or 2 fails, step 3 still indexes everything the slow way.
"""

from __future__ import annotations

import logging
from array import array
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Iterator, Optional

from django.core.cache import cache
from django.db import connection

from origin.search_engine import ingestion
from origin.search_engine.chunkers.base import EntityChunks
from origin.search_engine.embeddings import get_active_embedding_dimensions
from origin.search_engine.llm import spend
from origin.search_engine.models import RagChunk

log = logging.getLogger(__name__)

# Embedding calls in flight for one demo team (at most two teams per web worker). Low, because
# the quota is shared with search and each thread records its spend on its own connection.
_WORKERS = 4
# Stop embedding ahead after this many failures; the ordinary pass retries what is left.
_MAX_FAILURES = 5
_VECTOR_KEY = "rag:demo-vec:{model}:{dims}:{digest}"
_VECTOR_TTL_S = 7 * 24 * 3600
# `write_keywords` wrote vectors for this team, so a tracked vector no longer says the first pass ran.
_HEAD_START_KEY = "rag:demo-head-start:{team_id}"
_HEAD_START_TTL_S = 3600  # longer than a child waits for a free slot plus its own run

# The same chunkers, in the same order, as the team pass of `ingest_all`.
_LANES = {
    "chat": "iter_all_chat_chunks",
    "task": "iter_task_chunks",
    "milestone": "iter_milestone_chunks",
    "note": "iter_all_note_chunks",
    "note_folder": "iter_note_folder_chunks",
    "thread_summary": "iter_thread_summary_chunks",
    "note_summary": "iter_note_summary_chunks",
    "todo": "iter_todo_chunks",
}


def index_demo_team(
    team_id: str, entity_types: Optional[list[str]] = None
) -> ingestion.IngestionStats:
    """`ingest_all(team_id=...)` for a demo team, faster."""
    wanted = set(entity_types or ingestion.TEAM_SCOPED_ENTITY_TYPES)
    entities = list(_team_entities(str(team_id), wanted))
    # Before this pass writes: no vector tracked means it is the pass over the fresh sample, and so
    # does the mark `write_keywords` leaves (read once: a later pass sees what the visitor wrote).
    head_start = _HEAD_START_KEY.format(team_id=team_id)
    first_pass = bool(cache.get(head_start)) or not (
        RagChunk.objects.filter(team_id=str(team_id))
        .exclude(embedding_model=ingestion.VECTOR_PENDING)
        .exists()
    )
    cache.delete(head_start)
    vectors: dict[str, list[float]] = {}
    # One attribution for the whole pass, as in `ingest_all`.
    with spend.spend_context(surface="index"), spend.spend_purpose("index"):
        try:
            ingestion.write_without_vectors(entities)
        except Exception:  # noqa: BLE001 - a head start only
            log.warning("Demo index keyword write failed for team=%s", team_id, exc_info=True)
        try:
            vectors = _vectors_for(_texts_to_embed(entities), remember=first_pass)
        except Exception:  # noqa: BLE001 - the full pass embeds instead
            log.warning("Demo index embed-ahead failed for team=%s", team_id, exc_info=True)

        def embed(texts: list[str]) -> list[list[float]]:
            missing = [t for t in texts if t not in vectors]
            if missing:
                vectors.update(zip(missing, ingestion.embed_texts(missing)))
            return [vectors[t] for t in texts]

        # Read again: the content may have changed while the vectors were made.
        return ingestion.ingest_entity_stream(_team_entities(str(team_id), wanted), embed=embed)


def write_keywords(team_id: str) -> None:
    """Make a demo team's content findable now: by keyword, and by meaning where the sample's
    vector is already cached. No AI call. Never raises."""
    try:
        wanted = set(ingestion.TEAM_SCOPED_ENTITY_TYPES)
        entities = list(_team_entities(str(team_id), wanted))
        cached = _cached_vectors([c.search_text for e in entities for c in e.chunks])
        if cached:
            cache.set(_HEAD_START_KEY.format(team_id=team_id), 1, _HEAD_START_TTL_S)
        # Unpacked one write slice at a time: the whole sample as float lists is tens of MB.
        ingestion.write_without_vectors(
            entities, vector_of=lambda t: _unpack(cached[t]) if t in cached else None
        )
    except Exception:  # noqa: BLE001 - a head start only: the full pass follows
        log.warning("Demo index keyword write failed for team=%s", team_id, exc_info=True)


def _team_entities(team_id: str, wanted: set[str]) -> Iterator[EntityChunks]:
    """A lane whose chunker fails is logged and skipped: the cron indexes it later."""
    for entity_type, name in _LANES.items():
        if entity_type not in wanted:
            continue
        try:
            yield from getattr(ingestion, name)(since=None, team_id=team_id)
        except Exception:  # noqa: BLE001
            log.exception("Demo index: the %s chunker failed for team=%s", entity_type, team_id)


def _texts_to_embed(entities: list[EntityChunks]) -> list[str]:
    """The texts the full pass will ask for: chunks with no current vector."""
    model = ingestion.get_active_embedding_model_name()
    chunks = {c.chunk_id: c for entity in entities for c in entity.chunks}
    current = dict(
        RagChunk.objects.filter(chunk_id__in=list(chunks), embedding_model=model).values_list(
            "chunk_id", "text_hash"
        )
    )
    return list(
        dict.fromkeys(
            c.search_text
            for cid, c in chunks.items()
            if current.get(cid) != ingestion.hash_text(c.search_text or "")
        )
    )


def _vector_keys(texts: list[str]) -> dict[str, str]:
    model = ingestion.get_active_embedding_model_name()
    dims = get_active_embedding_dimensions()
    return {
        t: _VECTOR_KEY.format(model=model, dims=dims, digest=ingestion.hash_text(t)) for t in texts
    }


def _cached_vectors(texts: list[str]) -> dict[str, bytes]:
    """The cached vectors, still packed, by text."""
    if not texts:
        return {}
    keys = _vector_keys(texts)
    cached = cache.get_many(list(keys.values())) or {}
    return {t: cached[key] for t, key in keys.items() if key in cached}


def _unpack(packed: bytes) -> list[float]:
    # float32, which is what the index searches with.
    return array("f", packed).tolist()


def _vectors_for(texts: list[str], *, remember: bool) -> dict[str, list[float]]:
    """Vectors by text: cached ones, then new ones. A text that failed is left out."""
    if not texts:
        return {}
    vectors = {t: _unpack(packed) for t, packed in _cached_vectors(texts).items()}
    fresh = _embed_concurrently([t for t in texts if t not in vectors])
    if fresh and remember:
        keys = _vector_keys(list(fresh))
        cache.set_many(
            {keys[t]: array("f", vec).tobytes() for t, vec in fresh.items()}, _VECTOR_TTL_S
        )
    vectors.update(fresh)
    log.info("Demo index: %d vector(s) reused, %d embedded", len(vectors) - len(fresh), len(fresh))
    return vectors


def _embed_concurrently(texts: list[str]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    if not texts:
        return out

    def one(text: str) -> list[float]:
        try:
            return ingestion.embed_texts([text])[0]
        finally:
            connection.close()  # the worker thread's own, opened to record the spend

    # The first call is made here, so the spend rollup row exists before the threads share it,
    # and a provider that is down is not called from eight threads.
    try:
        out[texts[0]] = ingestion.embed_texts([texts[0]])[0]
    except Exception as exc:  # noqa: BLE001 - the full pass retries it
        log.warning("Demo index: embedding failed (%s)", type(exc).__name__)
        return out
    failures = 0
    with ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="demo-embed") as pool:
        futures = {pool.submit(spend.copy_context_for_thread().run, one, t): t for t in texts[1:]}
        for future in as_completed(futures):
            if future.cancelled():
                continue
            try:
                out[futures[future]] = future.result()
            except Exception as exc:  # noqa: BLE001 - the full pass retries it
                failures += 1
                if failures == _MAX_FAILURES:
                    log.warning("Demo index: embedding keeps failing (%s)", type(exc).__name__)
                    for pending in futures:
                        pending.cancel()
    return out
