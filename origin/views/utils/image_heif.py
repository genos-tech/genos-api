"""Blank the metadata of a HEIC/HEIF or AVIF file without decoding it.

Used where a picture is not written anew (`image_sanitize`). The metadata
of the file sits in items of their own (Exif, XMP and other blocks) and in
boxes beside the picture, with descriptions among the picture's
properties. Their bytes are overwritten where they are, as
are the names of the items, so nothing moves and every offset in the file still
points where it did. The pictures, their turn (`irot`, `imir`) and their colour
profile are not touched.

With `known_only`, a file is blanked only when everything in its `meta` box is known
(`_all_known`): then the bytes that no item uses are emptied too.
"""

from __future__ import annotations

from collections.abc import Iterator

from origin.views.utils.image_chunks import _MAX_CHUNKS, _orientation_only
from origin.views.utils.in_place import DoesNotParse as _DoesNotParse

_METADATA_ITEMS = frozenset((b"Exif", b"mime", b"uri "))
# Items that are a picture, or how one is made of others.
_PICTURE_ITEMS = frozenset(
    (b"hvc1", b"hev1", b"lhv1", b"avc1", b"av01", b"jpeg", b"unci")
    + (b"grid", b"iden", b"iovl", b"tmap")
)
# Those of them that may have no bytes of their own.
_DERIVED_ITEMS = frozenset((b"iden",))
# Properties that say how a picture is coded or shown, and those that are emptied.
_KNOWN_PROPERTIES = frozenset(
    (b"ispe", b"pixi", b"colr", b"hvcC", b"lhvC", b"av1C", b"avcC", b"jpgC", b"uncC", b"cmpd")
    + (b"irot", b"imir", b"clap", b"pasp", b"rloc", b"lsel", b"auxC", b"a1op", b"a1lx")
    + (b"clli", b"mdcv", b"cclv", b"amve")
    + (b"udes", b"altt", b"crtt", b"mdft", b"uuid", b"free", b"skip")
)
# The `dinf` box of a file that holds its own data, with no address written.
_OWN_DATA = (
    b"\x00\x00\x00\x1cdref\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x0curl \x00\x00\x00\x01"
)
# Boxes that belong to a still picture. Any other is blanked.
_TOP_KEEP = frozenset((b"ftyp", b"meta", b"mdat"))
_META_KEEP = frozenset(
    (b"hdlr", b"pitm", b"iloc", b"iinf", b"iref", b"iprp", b"idat", b"dinf", b"ipro", b"grpl")
)
# Properties of a picture that hold what somebody wrote, a time, or a vendor's own
# block. They are emptied, not removed: items name properties by their place in the
# list.
_BLANK_PROPERTIES = frozenset((b"udes", b"altt", b"crtt", b"mdft", b"uuid", b"free", b"skip"))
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


def _item_types(
    data: bytes, pos: int, end: int, names: list[tuple[int, int]] | None = None
) -> dict[int, bytes]:
    """The `iinf` box: the type of every item. Where their names are is added to `names`."""
    pos += 6 if _number(data, pos, 1) == 0 else 8  # version, flags, entry count
    types = {}
    for kind, _, content, stop in _boxes(data, pos, end):
        version = _number(data, content, 1)
        if kind != b"infe" or version not in (2, 3):
            raise _DoesNotParse
        id_size = 2 if version == 2 else 4
        at = content + 4 + id_size + 2  # version and flags, id, protection index
        types[_number(data, content + 4, id_size)] = data[at : at + 4]
        ends = data.find(b"\x00", at + 4, stop)
        if names is not None and ends > at + 4:
            names.append((at + 4, ends))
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


def blank_heif_metadata(data: bytes, *, known_only: bool = False) -> bytearray | None:
    """The HEIC or AVIF in `data` with its metadata blanked, or None when it does not
    parse, or with `known_only` when not every part of it is known. Bytes after the
    last whole box are dropped."""
    try:
        if known_only and not _all_known(data):
            return None
        return _blank(data, known_only)
    except _DoesNotParse:
        return None


def _blank(data: bytes, known_only: bool) -> bytearray | None:
    blanked: list[tuple[int, int]] = []
    out = bytearray(data)

    def blank_box(start: int, content: int, end: int) -> None:
        out[start + 4 : start + 8] = b"free"
        out[content:end] = bytes(end - content)
        blanked.append((start, end))

    meta = None
    kept_end = 0
    # Where the bytes of items are: the content of each `mdat` and `idat` box.
    stores: list[tuple[int, int]] = []
    for kind, start, content, end in _boxes(data, 0, len(data)):
        kept_end = end
        if kind == b"moov":  # a moving picture, not a still one
            return None
        if kind == b"mdat":
            stores.append((content, end))
        if kind == b"meta":
            meta = (content + 4, end)  # after version and flags
        elif kind not in _TOP_KEEP:
            blank_box(start, content, end)
    if meta is None:
        return None
    iinf = iloc = idat = None
    for kind, start, content, end in _boxes(data, *meta):
        if kind == b"hdlr" and end > content + 24:  # the handler's name
            out[content + 24 : end] = bytes(end - content - 24)
            blanked.append((content + 24, end))
        if kind == b"iinf":
            iinf = (content, end)
        elif kind == b"iloc":
            iloc = content
        elif kind == b"idat":
            idat = content
            stores.append((content, end))
        elif kind == b"iprp":
            for where, finish in _descriptions(data, content, end):
                out[where:finish] = bytes(finish - where)
                blanked.append((where, finish))
        if kind not in _META_KEEP:
            blank_box(start, content, end)
    if iinf is None or iloc is None:
        return None
    names: list[tuple[int, int]] = []
    types = _item_types(data, *iinf, names)
    places = _item_places(data, iloc, idat)
    for start, end in names:
        out[start:end] = b" " * (end - start)
        blanked.append((start, end))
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
    if known_only:
        used = sorted(part for item in types for part in places.get(item, []))
        _empty_unused(out, sorted(stores), used)
    del out[kept_end:]
    return out


def _filled(data: bytes, pos: int, end: int) -> list[tuple[bytes, int, int, int]]:
    """The boxes from `pos` to `end`, which they must fill."""
    boxes = list(_boxes(data, pos, end))
    if (boxes[-1][3] if boxes else pos) != end:
        raise _DoesNotParse
    return boxes


def _all_known(data: bytes) -> bool:
    """Whether everything in the `meta` box is known: every item is a picture or
    metadata, listed once, with a fixed place and no other text than XMP's type;
    every property is one of `_KNOWN_PROPERTIES`; and no hidden picture is left
    that nothing uses."""
    metas = [(c + 4, e) for kind, _, c, e in _boxes(data, 0, len(data)) if kind == b"meta"]
    if len(metas) != 1:
        return False
    boxes = [box for box in _filled(data, *metas[0]) if box[0] in _META_KEEP]
    got = {kind: (content, end) for kind, _, content, end in boxes}
    if len(got) != len(boxes) or b"ipro" in got or not {b"pitm", b"iinf", b"iloc"} <= got.keys():
        return False
    if b"dinf" in got and data[slice(*got[b"dinf"])] != _OWN_DATA:
        return False
    if b"iprp" in got:
        for kind, _, content, end in _filled(data, *got[b"iprp"]):
            if kind == b"ipco":
                if any(box[0] not in _KNOWN_PROPERTIES for box in _filled(data, content, end)):
                    return False
            elif kind != b"ipma":
                return False

    pos, end = got[b"iinf"]
    types: dict[int, bytes] = {}
    hidden = set()
    for box, _, content, stop in _filled(data, pos + (6 if data[pos] == 0 else 8), end):
        version = _number(data, content, 1)
        if box != b"infe" or version not in (2, 3):
            return False
        id_size = 2 if version == 2 else 4
        item = _number(data, content + 4, id_size)
        at = content + 4 + id_size + 2
        kind = data[at : at + 4]
        if item in types or kind not in _PICTURE_ITEMS | _METADATA_ITEMS:
            return False
        types[item] = kind
        if _number(data, content + 3, 1) & 1:
            hidden.add(item)
        # The name, which is blanked, then nothing but the type XMP says it is.
        *strings, rest = data[at + 4 : stop].split(b"\x00")
        after = strings[1:]
        if kind == b"mime" and after[:1] == [b"application/rdf+xml"]:
            after = after[1:]
        if rest or not strings or any(after):
            return False

    pos = got[b"iloc"][0]
    places = _item_places(data, pos, got[b"idat"][0] if b"idat" in got else None)
    listed = _number(data, pos + 6, 2 if _number(data, pos, 1) < 2 else 4)
    if listed != len(places) or not places.keys() <= types.keys():
        return False
    if any(
        not places.get(item) and (item in places or kind not in _DERIVED_ITEMS)
        for item, kind in types.items()
    ):
        return False

    pos = got[b"pitm"][0]
    used = {_number(data, pos + 4, 2 if _number(data, pos, 1) == 0 else 4)}
    if b"iref" in got:
        pos, end = got[b"iref"]
        id_size = 2 if _number(data, pos, 1) == 0 else 4
        for kind, _, content, stop in _filled(data, pos + 4, end):
            count = _number(data, content + id_size, 2)
            first = content + id_size + 2
            if first + count * id_size != stop:
                return False
            if kind == b"dimg":  # the pictures one is made of
                used.update(_number(data, at, id_size) for at in range(first, stop, id_size))
            elif kind in (b"thmb", b"auxl"):  # the thumbnail, the depth or gain map
                used.add(_number(data, content, id_size))
    return all(item in used for item in hidden if types[item] in _PICTURE_ITEMS)


def _empty_unused(
    out: bytearray, stores: list[tuple[int, int]], used: list[tuple[int, int]]
) -> None:
    """Zeroes in each of `stores` what is in none of `used`. Both are sorted."""
    index = reach = 0
    for start, end in stores:
        while index < len(used) and used[index][0] < end:
            first, last = used[index]
            at = max(start, reach)
            if first > at:
                out[at:first] = bytes(first - at)
            reach = max(reach, last)
            index += 1
        at = max(start, reach)
        if end > at:
            out[at:end] = bytes(end - at)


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
