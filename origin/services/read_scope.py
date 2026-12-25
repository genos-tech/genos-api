"""What one read request asks twice, it reads once (MIP-3854).

Inside `with reading():`, `once(key, load)` runs `load` the first time `key` is asked for and
hands the same value back after that. Outside the block it always runs `load`, so a caller that
has not opened one behaves as before.

It lives for one call and no longer: nothing is kept between requests, so a change made by
anyone, or a right that was taken away, is seen by the next request as it is today. Open it
only around work that reads: a value read before a write inside the block stays as it was read.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

T = TypeVar("T")

_held: ContextVar[dict[Hashable, Any] | None] = ContextVar("read_scope", default=None)


@contextmanager
def reading() -> Iterator[None]:
    """Share reads for the body. A block inside another one shares the outer one's."""
    if _held.get() is not None:
        yield
        return
    token = _held.set({})
    try:
        yield
    finally:
        _held.reset(token)


def once(key: Hashable, load: Callable[[], T]) -> T:
    held = _held.get()
    if held is None:
        return load()
    if key not in held:
        held[key] = load()
    return held[key]
