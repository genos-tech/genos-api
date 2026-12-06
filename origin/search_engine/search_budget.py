"""One time budget for a whole search, and a cap on searches running at once (MIP-2898).

MIP-2730 limited each OpenSearch call. A search makes several, so a slow node could still hold a
request thread for many times that limit, and enough searches at once left no thread for the rest
of the API. `SearchBudget` is the limit for the search as a whole; `search_slot` is the cap.

Neither changes what is asked of OpenSearch: only how long it is waited for.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from functools import lru_cache

from django.conf import settings
from opensearchpy.exceptions import ConnectionError as OpenSearchConnectionError
from opensearchpy.exceptions import TransportError

# Under this much time left a call is not started.
_MIN_CALL_S = 0.05
# Answers that say the node cannot serve now. Anything else is a bug and is raised as before.
_BUSY_STATUSES = frozenset({429, 500, 502, 503, 504})


class SearchDeadlineExceeded(TimeoutError):
    """The search's time ran out before this call could start."""


class SearchUnavailable(Exception):
    """OpenSearch answered none of the search's calls."""


def is_unavailable(exc: BaseException) -> bool:
    """Is this OpenSearch being slow, down or overloaded (and not a bad request)?"""
    if isinstance(exc, (TimeoutError, OpenSearchConnectionError)):
        return True
    return isinstance(exc, TransportError) and exc.status_code in _BUSY_STATUSES


class SearchBudget:
    """How long one search may wait on OpenSearch, and what happened to its calls.

    Only time with a call in flight is counted, once however many run side by side: the database,
    the embedding and the model calls are not OpenSearch's time. `seconds` of 0 or less means no
    deadline; failures are still recorded.
    """

    def __init__(self, seconds: float, per_call: float, *, clock=time.monotonic):
        self._clock = clock
        self._per_call = per_call
        self._left = seconds if seconds and seconds > 0 else None
        self._lock = threading.Lock()
        self._in_flight = 0
        self._busy_since = 0.0
        self.answered = False
        self.degraded = False

    @property
    def unavailable(self) -> bool:
        return self.degraded and not self.answered

    @contextmanager
    def call(self):
        """Around one call. Yields its timeout, or None to leave the client's own."""
        with self._lock:
            now = self._clock()
            timeout = None
            if self._left is not None:
                left = self._left - (now - self._busy_since if self._in_flight else 0.0)
                if left < _MIN_CALL_S:
                    self.degraded = True
                    raise SearchDeadlineExceeded("search deadline passed")
                timeout = min(left, self._per_call) if self._per_call > 0 else left
            if not self._in_flight:
                self._busy_since = now
            self._in_flight += 1
        try:
            yield timeout
        finally:
            with self._lock:
                self._in_flight -= 1
                if not self._in_flight and self._left is not None:
                    self._left -= self._clock() - self._busy_since


class BudgetClient:
    """The OpenSearch client, with every `search` held to a `SearchBudget`."""

    def __init__(self, client, budget: SearchBudget):
        self._client = client
        self.budget = budget

    def search(self, *args, **kwargs):
        with self.budget.call() as timeout:
            if timeout is not None:
                kwargs["request_timeout"] = timeout
            try:
                response = self._client.search(*args, **kwargs)
            except Exception as e:
                if is_unavailable(e):
                    self.budget.degraded = True
                raise
        self.budget.answered = True
        return response

    def __getattr__(self, name):
        return getattr(self._client, name)


def budget_for(*, for_agent: bool) -> SearchBudget:
    prefix = "OPENSEARCH_AGENT" if for_agent else "OPENSEARCH_QUERY"
    cfg = settings.SEARCH_ENGINE
    return SearchBudget(
        float(cfg.get(f"{prefix}_DEADLINE_S") or 0), float(cfg.get(f"{prefix}_TIMEOUT_S") or 0)
    )


@lru_cache(maxsize=None)
def _slots(size: int) -> threading.BoundedSemaphore:
    return threading.BoundedSemaphore(size)


@contextmanager
def search_slot():
    """Yields True with one of the process's search slots held, False when none came free."""
    size = int(settings.SEARCH_ENGINE.get("SEARCH_MAX_CONCURRENT") or 0)
    if size <= 0:
        yield True
        return
    slots = _slots(size)
    wait_s = float(settings.SEARCH_ENGINE.get("SEARCH_SLOT_WAIT_S", 0.2))
    if not slots.acquire(timeout=wait_s):
        yield False
        return
    try:
        yield True
    finally:
        slots.release()
