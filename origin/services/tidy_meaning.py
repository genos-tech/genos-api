"""Tasks whose texts mean nearly the same, from the meaning values (embeddings) the search index
already stores (MIP-4097). Nothing is embedded here, so no AI provider is called and no credits are
spent: the values are read back and compared.

OFF until `TIDY_MEANING_MIN_SCORE` is set (0 = off). The right limit depends on real projects, and a
stored value covers the title AND the description, so tasks written from one template look alike.
`manage.py measure_tidy_pairs` counts, for one project, what each limit would add.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Iterator

from origin.search_engine.opensearch_client import get_client, get_index_alias

log = logging.getLogger(__name__)

#: Tasks compared with each other, newest first: every pair is one multiplication of ~1,500 numbers.
MAX_TASKS = 400
_BATCH = 50


def _chunk_id(task_id: int) -> str:
    return f"task:{task_id}:title_content"


def _stored(task_ids: list[int]) -> Iterator[tuple[int, list[float]]]:
    """Each task's stored value, made one long. A task that is not indexed yet has none."""
    client, index = get_client(), get_index_alias()
    for start in range(0, len(task_ids), _BATCH):
        batch = task_ids[start : start + _BATCH]
        answer = client.mget(
            index=index,
            body={"ids": [_chunk_id(t) for t in batch]},
            params={"_source_includes": "embedding"},
        )
        for task_id, doc in zip(batch, answer.get("docs", [])):
            value = (doc.get("_source") or {}).get("embedding")
            length = math.hypot(*value) if value else 0.0
            if length:
                yield task_id, [x / length for x in value]


def pairs(task_ids: Iterable[int], *, min_score: float) -> dict[tuple[int, int], float]:
    """`{(newer, older): score}` for the pairs at `min_score` or more (cosine, up to 1). Empty when
    the index cannot be read: the report then has what the words found."""
    newest = sorted(set(task_ids), reverse=True)[:MAX_TASKS]
    try:
        values = list(_stored(newest))
    except Exception as exc:  # noqa: BLE001 - search is down or not set up; the words still work
        log.warning("tidy_meaning_unavailable error=%s", type(exc).__name__)
        return {}
    found = {}
    for i, (new, a) in enumerate(values):
        for old, b in values[i + 1 :]:
            if len(a) == len(b) and (score := math.sumprod(a, b)) >= min_score:
                found[new, old] = min(score, 1.0)
    return found
