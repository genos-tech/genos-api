"""Count the parts of a picture before Pillow opens it (MIP-3889).

A JPEG is made of segments, a PNG or WebP of chunks. A file of more than `MOST_PARTS`
of them is not opened in the server: an upload is cleaned without decoding, and no small
copy is made of it.

A file is walked as Pillow reads it: only the lengths and kinds are read, and the walk
stops at the limit. One that is cut off or does not parse is counted as far as it goes.
"""

from __future__ import annotations

# Far above what cameras and editors write: a few hundred at most.
MOST_PARTS = 10_000
# A JPEG usually has one EXIF segment.
MOST_EXIF_PARTS = 16

# The segments of a JPEG that have a length. The other markers stand alone.
_APP = frozenset((*range(0xE0, 0xF0), 0xFE))  # application segments and comments
_FRAME = frozenset((*range(0xC0, 0xC4), *range(0xC5, 0xC8), *range(0xC9, 0xCC), 0xCD, 0xCE, 0xCF))
_FRAME |= {0xDE}
_WITH_LENGTH = _APP | _FRAME | {0xC4, 0xCC, 0xDB, 0xDC, 0xDD, 0xDF}
_ALONE = frozenset((0x00, 0xC8, *range(0xD0, 0xDA), *range(0xF0, 0xFE)))
_SOS = 0xDA
# A frame header before its layers, of three bytes each.
_FRAME_HEADER = 6
# What a WebP frame holds before its own chunks.
_ANMF_HEADER = 16


def _jpeg(data) -> bool:
    parts = exif = 0
    pos, size = 2, len(data)
    while parts <= MOST_PARTS and exif <= MOST_EXIF_PARTS:
        pos = data.find(b"\xff", pos)
        if pos < 0 or pos + 1 >= size:
            return False
        marker = data[pos + 1]
        if marker == 0xFF:  # fill
            pos += 1
        elif marker in _ALONE:
            pos += 2
        elif marker == _SOS or marker not in _WITH_LENGTH:
            return False
        else:
            length = max(int.from_bytes(data[pos + 2 : pos + 4], "big") - 2, 0)
            if marker in _APP:
                parts += 1
                if marker == 0xE1 and data[pos + 4 : pos + 10] == b"Exif\x00\x00":
                    exif += 1
            elif marker in _FRAME:  # each layer it names counts too
                parts += 1 + max(length - _FRAME_HEADER, 0) // 3
            pos += 4 + length
    return True


def _png(data) -> bool:
    parts, pos = 0, 8
    while pos + 8 <= len(data):
        kind = data[pos + 4 : pos + 8]
        # The picture data does not count, however many chunks it is in.
        if kind not in (b"IDAT", b"fdAT"):
            parts += 1
            if parts > MOST_PARTS:
                return True
        if kind == b"IEND":
            break
        pos += 12 + int.from_bytes(data[pos : pos + 4], "big")
    return False


def _webp(data) -> bool:
    parts, pos = 0, 12
    end = min(len(data), 8 + int.from_bytes(data[4:8], "little"))
    while pos + 8 <= end:
        parts += 1
        if parts > MOST_PARTS:
            return True
        size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        if data[pos : pos + 4] == b"ANMF":  # on to the chunks inside it
            pos += 8 + _ANMF_HEADER
        else:
            pos += 8 + size + (size & 1)
    return False


_WALKS = {"JPEG": _jpeg, "PNG": _png, "WEBP": _webp}


def too_many(data, fmt: str) -> bool:
    """Whether the `fmt` file in `data` (bytes or a map of the file) has more parts than are
    opened. False for any other format."""
    walk = _WALKS.get(fmt)
    return walk is not None and walk(data)
