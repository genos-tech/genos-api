"""Blank the metadata of a HEIC/HEIF or AVIF file without decoding it.

Used where a picture is not written anew (`image_sanitize`). The metadata
of the file sits in items of their own (Exif, XMP and other blocks) and in
boxes beside the picture, with descriptions among the picture's
properties. Their bytes are overwritten where they are, so
nothing moves and every offset in the file still points where it did. The
pictures, their turn (`irot`, `imir`) and their colour profile are not
touched.
"""

from __future__ import annotations

from collections.abc import Iterator

from origin.views.utils.image_chunks import _MAX_CHUNKS, _orientation_only
from origin.views.utils.in_place import DoesNotParse as _DoesNotParse

_METADATA_ITEMS = frozenset((b"Exif", b"mime", b"uri "))
# Boxes that belong to a still picture. Any other is blanked.
_TOP_KEEP = frozenset((b"ftyp", b"meta", b"mdat"))
_META_KEEP = frozenset(
    (b"hdlr", b"pitm", b"iloc", b"iinf", b"iref", b"iprp", b"idat", b"dinf", b"ipro", b"grpl")
)
# Properties of a picture that hold what somebody wrote, or a vendor's own block.
# They are emptied, not removed: items name properties by their place in the list.
_BLANK_PROPERTIES = frozenset((b"udes", b"uuid"))
# A TIFF block with no tags.
_EMPTY_TIFF = b"MM\x00*\x00\x00\x00\x08\x00\x00\x00\x00\x00\x00"


def _number(data: bytes, at: int, size: int) -> int:
    if at + size > len(data):
        raise _DoesNotParse
    return int.from_bytes(data[at : at + size], "big")


def _boxes(data: bytes, pos: int, end: int) -> Iterator[tuple[bytes, int, int, int]]:
    """`(type, start, start of the content, end)` of each whole box from `pos`
    on. Stops at bytes that are not a whole box."""
    for _ in range(_MAX_CHUNKS):
        if pos + 8 > end:
            return
        size = int.from_bytes(data[pos : pos + 4], "big")
        content = pos + 8
        if size == 1:  # the size follows the type
            size = int.from_bytes(data[content : content + 8], "big")
            content += 8
        elif size == 0:  # to the end
            size = end - pos
        if pos + size > end or pos + size < content:
            return
        yield data[pos + 4 : pos + 8], pos, content, pos + size
        pos += size
    raise _DoesNotParse


def _item_types(data: bytes, pos: int, end: int) -> dict[int, bytes]:
    """The `iinf` box: the type of every item."""
    pos += 6 if _number(data, pos, 1) == 0 else 8  # version, flags, entry count
    types = {}
    for kind, _, content, _ in _boxes(data, pos, end):
        version = _number(data, content, 1)
        if kind != b"infe" or version not in (2, 3):
            raise _DoesNotParse
        id_size = 2 if version == 2 else 4
        at = content + 4 + id_size + 2  # version and flags, id, protection index
        types[_number(data, content + 4, id_size)] = data[at : at + 4]
    return types


def _item_places(data: bytes, pos: int, idat: int | None) -> dict[int, list[tuple[int, int]]]:
    """The `iloc` box: where in the file each item's bytes are, as `(start, end)`.

    An item whose bytes are not plain ranges of this file gets an empty list.
    """
    version = _number(data, pos, 1)
    sizes = _number(data, pos + 4, 2)
    offset_size, length_size, base_size = sizes >> 12, sizes >> 8 & 0xF, sizes >> 4 & 0xF
    index_size = sizes & 0xF if version else 0
    count_size = 2 if version < 2 else 4
    count = _number(data, pos + 6, count_size)
    if count > _MAX_CHUNKS:
        raise _DoesNotParse
    pos += 6 + count_size
    places = {}
    total = 0
    for _ in range(count):
        item = _number(data, pos, count_size)
        pos += count_size
        method = 0
        if version:
            method = _number(data, pos, 2) & 0xF
            pos += 2
        outside = _number(data, pos, 2)  # data reference: 0 is this file
        base = _number(data, pos + 2, base_size)
        pos += 2 + base_size
        extents = _number(data, pos, 2)
        pos += 2
        # Extents can cost no bytes to list: their number is limited in all.
        total += extents
        if total > _MAX_CHUNKS:
            raise _DoesNotParse
        if method == 1 and idat is not None:
            base += idat
        ranges = []
        for _ in range(extents):
            pos += index_size
            start = base + _number(data, pos, offset_size)
            length = _number(data, pos + offset_size, length_size)
            pos += offset_size + length_size
            ranges.append((start, start + length))
        usable = not outside and (method == 0 or (method == 1 and idat is not None))
        places[item] = ranges if usable and all(end > start for start, end in ranges) else []
    return places


def _replacement(kind: bytes, held: bytes) -> bytes:
    """What an item holds afterwards, as long as before."""
    if kind != b"Exif":
        return b" " * len(held)
    # Four bytes say how far after them the TIFF block starts.
    turn = _orientation_only(held[4 + int.from_bytes(held[:4], "big") :])
    new = bytes(4) + (turn or _EMPTY_TIFF)
    return new.ljust(len(held), b"\x00") if len(new) <= len(held) else bytes(len(held))


def blank_heif_metadata(data: bytes) -> bytearray | None:
    """The HEIC or AVIF in `data` with its metadata blanked, or None when it does not
    parse. Bytes after the last whole box are dropped."""
    try:
        return _blank(data)
    except _DoesNotParse:
        return None


def _blank(data: bytes) -> bytearray | None:
    blanked: list[tuple[int, int]] = []
    out = bytearray(data)

    def blank_box(start: int, content: int, end: int) -> None:
        out[start + 4 : start + 8] = b"free"
        out[content:end] = bytes(end - content)
        blanked.append((start, end))

    meta = None
    kept_end = 0
    for kind, start, content, end in _boxes(data, 0, len(data)):
        kept_end = end
        if kind == b"moov":  # a moving picture, not a still one
            return None
        if kind == b"meta":
            meta = (content + 4, end)  # after version and flags
        elif kind not in _TOP_KEEP:
            blank_box(start, content, end)
    if meta is None:
        return None
    iinf = iloc = idat = None
    for kind, start, content, end in _boxes(data, *meta):
        if kind == b"iinf":
            iinf = (content, end)
        elif kind == b"iloc":
            iloc = content
        elif kind == b"idat":
            idat = content
        elif kind == b"iprp":
            for where, finish in _descriptions(data, content, end):
                out[where:finish] = bytes(finish - where)
                blanked.append((where, finish))
        if kind not in _META_KEEP:
            blank_box(start, content, end)
    if iinf is None or iloc is None:
        return None
    types = _item_types(data, *iinf)
    places = _item_places(data, iloc, idat)
    pictures: list[tuple[int, int]] = []
    held = 0
    for item, kind in types.items():
        ranges = places.get(item, [])
        if any(end > kept_end for _, end in ranges):
            return None
        if kind not in _METADATA_ITEMS:
            pictures += ranges
            continue
        if not ranges:
            if item in places:  # there, but not where it can be overwritten
                return None
            continue
        # Extents may repeat: together the blocks are no more than the file.
        held += sum(end - start for start, end in ranges)
        if held > len(data):
            return None
        new = _replacement(kind, b"".join(data[start:end] for start, end in ranges))
        at = 0
        for start, end in ranges:
            out[start:end] = new[at : at + end - start]
            at += end - start
            blanked.append((start, end))
    # Nothing a picture is made of may have been overwritten, and there is one.
    if not pictures or _overlap(pictures, blanked):
        return None
    del out[kept_end:]
    return out


def _descriptions(data: bytes, pos: int, end: int) -> Iterator[tuple[int, int]]:
    """The content of each property to blank in the `iprp` box, as `(start, end)`."""
    for kind, _, content, stop in _boxes(data, pos, end):
        if kind == b"ipco":
            for name, _, where, finish in _boxes(data, content, stop):
                if name in _BLANK_PROPERTIES:
                    yield where, finish


def _overlap(first: list[tuple[int, int]], second: list[tuple[int, int]]) -> bool:
    second = sorted(second)
    index = reach = 0
    for start, end in sorted(first):
        # The furthest any range of `second` that starts before `end` goes.
        while index < len(second) and second[index][0] < end:
            reach = max(reach, second[index][1])
            index += 1
        if reach > start:
            return True
    return False
