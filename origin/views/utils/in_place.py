"""Change a file where it is: read by seeking, collect overwrites, then apply them.

Used to take a position out of a video or a TIFF file. Nothing is inserted or removed,
so every offset in the file still points where it did, and the memory used does not
follow the size of the file. Nothing is written until the whole file has been read:
a file that turns out not to parse is left exactly as it was.
"""

from __future__ import annotations

# The most written at once when a range is filled.
_FILL_AT_ONCE = 64 * 1024


class DoesNotParse(Exception):
    """The file's structure is not what it says it is."""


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
