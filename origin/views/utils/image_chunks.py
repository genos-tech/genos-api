"""Take the metadata out of a JPEG, PNG or WebP without decoding it.

Used where a picture is not written anew through Pillow: an animation,
whose frames, times or pixels that could change (MIP-3612), a WebP, which
takes much memory to decode (MIP-3717), and a picture that is too large or
too damaged to decode. Metadata sits in segments or chunks of its own, so
those are left out and the picture data is copied as it came. The memory used is a copy of the file, whatever its size in pixels.

Only the parts that change how the picture looks or moves are kept. The
orientation is one of those things: where the EXIF block says the picture
is turned, a new block holding that one tag takes its place.

Each `strip_` function returns None when the file does not parse (the
`animated` one also when it is not an animation); the caller decides what
happens then. Bytes after the end of the picture are not part of it and are
dropped.
"""

from __future__ import annotations

import re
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
_WEBP_PICTURE = frozenset((b"VP8 ", b"VP8L", b"ANMF"))

# JPEG: a marker. `FF 00` is a data byte, `FF D0` to `FF D7` sit inside the
# picture data, and `FF FF` is fill.
_JPEG_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
_SOI, _EOI, _SOS, _DNL, _TEM = 0xD8, 0xD9, 0xDA, 0xDC, 0x01
_APP0, _APP1, _APP2, _APP14 = 0xE0, 0xE1, 0xE2, 0xEE
# Frame headers, tables and scans (F7 and F8 are those of JPEG-LS).
_JPEG_KEEP = frozenset((*range(0xC0, 0xD0), *range(0xDA, 0xE0), 0xF7, 0xF8))
# Application segments that say how the colours are to be read.
_JPEG_COLOUR = {_APP2: b"ICC_PROFILE\x00", _APP14: b"Adobe"}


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


def _jpeg_segment(marker: int, payload: bytes) -> bytes:
    return bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload


def strip_jpeg(data: bytes) -> bytes | None:
    """The first picture of the JPEG in `data` without its metadata segments.

    A file that is cut off inside its picture data keeps all of that data.
    """
    view = memoryview(data)
    out: list[bytes | memoryview] = [b"\xff\xd8"]
    pos = 2
    scans = in_scan = exif_read = False
    for _ in range(_MAX_CHUNKS):
        found = _JPEG_MARKER.search(data, pos)
        if found is None:
            if in_scan:
                out.append(view[pos:])
            break
        start = found.start()
        if in_scan:
            out.append(view[pos:start])
        marker = data[start + 1]
        if marker == _EOI:
            out.append(b"\xff\xd9")
            break
        if marker in (_SOI, _TEM):  # no length follows
            pos = start + 2
            continue
        if start + 4 > len(data):
            break
        length = int.from_bytes(data[start + 2 : start + 4], "big")
        if length < 2:
            return None
        pos = start + 2 + length
        segment = view[start:pos]  # shorter in a file that is cut off
        payload = segment[4:]
        in_scan = marker == _SOS
        scans = scans or in_scan
        if marker in _JPEG_KEEP:
            if marker != _DNL or length == 4:  # a number of lines, and nothing after it
                out.append(segment)
        elif marker == _APP0 and payload[:5] == b"JFIF\x00" and len(payload) >= 12:
            # The header without the small copy of the picture it may carry.
            out.append(_jpeg_segment(_APP0, bytes(payload[:12]) + b"\x00\x00"))
        elif (
            marker in _JPEG_COLOUR and payload[: len(_JPEG_COLOUR[marker])] == _JPEG_COLOUR[marker]
        ):
            out.append(segment)
        elif marker == _APP1 and payload[:5] == b"Exif\x00" and not (exif_read or scans):
            exif_read = True
            if tiff := _orientation_only(bytes(payload)):
                out.append(_jpeg_segment(_APP1, b"Exif\x00\x00" + tiff))
    else:
        return None
    return b"".join(out) if scans else None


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
    """`strip_png` for an animation only."""
    chunks = _png_chunks(data)
    if chunks is None or not any(kind == b"acTL" for kind, _ in chunks):
        return None
    return _without_png_metadata(chunks)


def strip_png(data: bytes) -> bytes | None:
    """The PNG in `data` without its metadata chunks."""
    chunks = _png_chunks(data)
    return None if chunks is None else _without_png_metadata(chunks)


def _without_png_metadata(chunks: list[tuple[bytes, memoryview]]) -> bytes:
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


def strip_webp(data: bytes) -> bytes | None:
    """The WebP in `data` without its metadata chunks."""
    chunks = _webp_file_chunks(data)
    return None if chunks is None else _without_webp_metadata(chunks)


def is_turned_still_webp(data: bytes) -> bool:
    """Whether the WebP in `data`, as `strip_webp` wrote it, is one picture with an
    orientation tag (the only EXIF that leaves in it)."""
    kinds = {kind for kind, _ in _webp_file_chunks(data) or ()}
    return b"EXIF" in kinds and b"ANIM" not in kinds


def _webp_file_chunks(data: bytes) -> list[tuple[bytes, memoryview]] | None:
    """The chunks of a WebP that holds a picture, or None when it does not parse."""
    chunks = _webp_chunks(data, 12, 8 + int.from_bytes(data[4:8], "little"))
    if not chunks or not any(kind in _WEBP_PICTURE for kind, _ in chunks):
        return None
    # The extended header is 10 bytes and carries the flags.
    if chunks[0][0] == b"VP8X" and len(chunks[0][1]) != 18:
        return None
    return chunks


def _without_webp_metadata(chunks: list[tuple[bytes, memoryview]]) -> bytes | None:
    extended = chunks[0][0] == b"VP8X"
    body: list[bytes | memoryview] = []
    flags = 0
    for kind, chunk in chunks[1:] if extended else chunks:
        if kind == b"EXIF":
            size = int.from_bytes(chunk[4:8], "little")
            tiff = _orientation_only(bytes(chunk[8 : 8 + size]))
            if tiff and extended:
                body.append(_webp_chunk(b"EXIF", tiff))
                flags = _WEBP_EXIF_FLAG
        elif kind == b"ANMF":
            frame = _webp_frame(chunk)
            if frame is None:
                return None
            body.append(frame)
        elif kind in _WEBP_KEEP:
            body.append(chunk)
    if extended:
        header = bytearray(chunks[0][1])
        header[8] = (header[8] & ~(_WEBP_EXIF_FLAG | _WEBP_XMP_FLAG)) | flags
        body.insert(0, header)
    payload = b"".join([b"WEBP", *body])
    return b"RIFF" + len(payload).to_bytes(4, "little") + payload
