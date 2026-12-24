"""Take the metadata chunks out of an animated PNG or WebP (MIP-3612).

Writing an animation anew through Pillow can change its frames, times or
pixels. Its metadata sits in chunks of its own, so those are left out and
every other byte of the picture is copied as it came.

Only the chunks that change how the picture looks or moves are kept. The
orientation is one of those things: where the EXIF block says the picture
is turned, a new block holding that one tag takes its place.

Each function returns None when the file is not an animation or does not
parse exactly; the caller decides what happens then. Bytes after the end
of the picture are not part of it and are dropped.
"""

from __future__ import annotations

import zlib

from PIL import Image

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# A limit on what is held while parsing, far above what a real animation has.
_MAX_CHUNKS = 100_000
_ORIENTATION = 0x0112

# PNG: critical chunks (upper-case first letter) are always kept, and these
# ancillary ones (animation, transparency, colour, pixel size).
_PNG_KEEP = frozenset(
    b"acTL fcTL fdAT tRNS cHRM gAMA iCCP sBIT sRGB cICP mDCV cLLI mDCv cLLi "
    b"bKGD hIST pHYs sPLT".split()
)
_WEBP_KEEP = frozenset((b"VP8X", b"ICCP", b"ANIM", b"ANMF", b"VP8 ", b"VP8L", b"ALPH"))
# What a frame (ANMF) may hold after its 16-byte header.
_WEBP_FRAME_KEEP = frozenset((b"ALPH", b"VP8 ", b"VP8L"))
_WEBP_FRAME_HEADER = 16
_WEBP_EXIF_FLAG = 0x08
_WEBP_XMP_FLAG = 0x04


def _orientation_only(exif: bytes) -> bytes | None:
    """A TIFF block holding only the orientation in `exif`, or None when
    the picture is upright or the block can't be read."""
    try:
        source = Image.Exif()
        source.load(exif)
        value = source.get(_ORIENTATION)
        if value not in range(2, 9):
            return None
        kept = Image.Exif()
        kept[_ORIENTATION] = int(value)  # the tag can be written as a fraction
        return kept.tobytes().removeprefix(b"Exif\x00\x00")
    except Exception:  # noqa: BLE001 - an unreadable block turns nothing
        return None


def _png_chunks(data: bytes) -> list[tuple[bytes, memoryview]] | None:
    """`(type, whole chunk)` up to IEND, or None when it does not parse."""
    view = memoryview(data)
    pos = len(_PNG_SIGNATURE)
    chunks: list[tuple[bytes, memoryview]] = []
    while pos + 12 <= len(data) and len(chunks) < _MAX_CHUNKS:
        length = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > len(data) or not kind.isalpha():
            return None
        chunks.append((kind, view[pos:end]))
        if kind == b"IEND":
            return chunks if chunks[0][0] == b"IHDR" else None
        pos = end
    return None


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(kind + payload)
    return len(payload).to_bytes(4, "big") + kind + payload + crc.to_bytes(4, "big")


def strip_animated_png(data: bytes) -> bytes | None:
    """The animated PNG in `data` without its metadata chunks."""
    chunks = _png_chunks(data)
    if chunks is None or not any(kind == b"acTL" for kind, _ in chunks):
        return None
    out: list[bytes | memoryview] = [_PNG_SIGNATURE]
    for kind, chunk in chunks:
        if kind == b"eXIf":
            if tiff := _orientation_only(bytes(chunk[8:-4])):
                out.append(_png_chunk(b"eXIf", tiff))
        elif kind[:1].isupper() or kind in _PNG_KEEP:
            out.append(chunk)
    return b"".join(out)


def _webp_chunks(data: bytes, pos: int, end: int) -> list[tuple[bytes, memoryview]] | None:
    """`(type, whole chunk with its pad byte)` from `pos` to exactly `end`, or
    None when they do not parse."""
    view = memoryview(data)
    if end > len(data):
        return None
    chunks: list[tuple[bytes, memoryview]] = []
    while pos + 8 <= end and len(chunks) < _MAX_CHUNKS:
        size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        after = pos + 8 + size + (size & 1)
        if after > end:
            return None
        chunks.append((bytes(data[pos : pos + 4]), view[pos:after]))
        pos = after
    return chunks if pos == end else None


def _webp_chunk(kind: bytes, payload: bytes) -> bytes:
    return kind + len(payload).to_bytes(4, "little") + payload + b"\x00" * (len(payload) & 1)


def _webp_frame(chunk: memoryview) -> bytes | memoryview | None:
    """The ANMF chunk with only picture data inside, or None when it does not parse."""
    end = 8 + int.from_bytes(chunk[4:8], "little")
    inner = _webp_chunks(chunk, 8 + _WEBP_FRAME_HEADER, end)
    if inner is None:
        return None
    if all(kind in _WEBP_FRAME_KEEP for kind, _ in inner):
        return chunk
    header = chunk[8 : 8 + _WEBP_FRAME_HEADER]
    kept = [sub for kind, sub in inner if kind in _WEBP_FRAME_KEEP]
    return _webp_chunk(b"ANMF", b"".join([header, *kept]))


def strip_animated_webp(data: bytes) -> bytes | None:
    """The animated WebP in `data` without its metadata chunks."""
    chunks = _webp_chunks(data, 12, 8 + int.from_bytes(data[4:8], "little"))
    # An animation starts with the 10-byte VP8X header, which carries the flags.
    if not chunks or chunks[0][0] != b"VP8X" or len(chunks[0][1]) != 18:
        return None
    if not any(kind == b"ANIM" for kind, _ in chunks):
        return None
    body: list[bytes | memoryview] = []
    flags = 0
    for kind, chunk in chunks[1:]:
        if kind == b"EXIF":
            size = int.from_bytes(chunk[4:8], "little")
            if tiff := _orientation_only(bytes(chunk[8 : 8 + size])):
                body.append(_webp_chunk(b"EXIF", tiff))
                flags = _WEBP_EXIF_FLAG
        elif kind == b"ANMF":
            frame = _webp_frame(chunk)
            if frame is None:
                return None
            body.append(frame)
        elif kind in _WEBP_KEEP:
            body.append(chunk)
    header = bytearray(chunks[0][1])
    header[8] = (header[8] & ~(_WEBP_EXIF_FLAG | _WEBP_XMP_FLAG)) | flags
    payload = b"".join([b"WEBP", header, *body])
    return b"RIFF" + len(payload).to_bytes(4, "little") + payload
