"""Change a file where it is: read by seeking, collect overwrites, then apply them.

Used to take a position out of a video or a TIFF file. Nothing is inserted or removed,
so every offset in the file still points where it did, and the memory used does not
follow the size of the file. Nothing is written until the whole file has been read:
a file that turns out not to parse is left exactly as it was.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

# The most written at once when a range is filled.
_FILL_AT_ONCE = 64 * 1024


# How many small parts (the marks of a text, the fields of a block) are looked at for one file, in
# all its blocks. Each one is a round of a Python loop, and other requests wait meanwhile. A camera
# or an editor writes thousands.
MAX_STEPS = 500_000
_steps_left: ContextVar[int | None] = ContextVar("steps_left", default=None)


class DoesNotParse(Exception):
    """The file's structure is not what it says it is."""


@contextmanager
def one_file():
    """What is read inside counts together, as one file."""
    token = _steps_left.set(MAX_STEPS)
    try:
        yield
    finally:
        _steps_left.reset(token)


def spend(steps: int) -> None:
    """Count `steps` before they are taken. Raises `DoesNotParse` for a block that asks for more
    than the file has left; a smaller one after it is still read."""
    left = _steps_left.get()
    if steps > (MAX_STEPS if left is None else left):
        raise DoesNotParse
    if left is not None:
        _steps_left.set(left - steps)


class Patches:
    def __init__(self, file):
        self._file = file
        file.seek(0, 2)
        self.size = file.tell()
        # (where, how many, the bytes) or (where, how many, the one byte to repeat)
        self._writes: list[tuple[int, int, bytes]] = []

    def read(self, at: int, length: int) -> bytes:
        if at < 0 or length < 0 or at + length > self.size:
            raise DoesNotParse
        self._file.seek(at)
        data = self._file.read(length)
        if len(data) != length:
            raise DoesNotParse
        return data

    def write(self, at: int, data: bytes) -> None:
        if at < 0 or at + len(data) > self.size:
            raise DoesNotParse
        self._writes.append((at, len(data), bytes(data)))

    def fill(self, at: int, length: int, byte: bytes = b"\x00") -> None:
        if at < 0 or length < 0 or at + length > self.size:
            raise DoesNotParse
        if length:
            self._writes.append((at, length, byte))

    def apply(self) -> bool:
        """Write everything collected. True when there was anything."""
        for at, length, data in self._writes:
            self._file.seek(at)
            if len(data) == length:
                self._file.write(data)
                continue
            while length:
                step = min(length, _FILL_AT_ONCE)
                self._file.write(data * step)
                length -= step
        self._file.seek(0)  # also pushes a buffered write to disk
        return bool(self._writes)
