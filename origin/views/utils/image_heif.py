"""Blank the metadata of a HEIC/HEIF or AVIF file without decoding it.

Used where a picture is not written anew (`image_sanitize`). The metadata
of the file sits in items of their own (Exif, XMP and other blocks) and in
boxes beside the picture, with descriptions among the picture's
properties. Their bytes are overwritten where they are, as
are the names of the items, so nothing moves and every offset in the file still
points where it did. The pictures, their turn (`irot`, `imir`) and their colour
profile are not touched.

With `known_only`, a file is blanked only when it is made of known parts, those of a
phone photo or of a plain AVIF (`_all_known`): then the bytes that no item uses are
emptied too. Any other is written anew, or built again from its pictures (`heif_rebuild`).
"""

from __future__ import annotations

from collections.abc import Iterator

from origin.views.utils.image_chunks import _MAX_CHUNKS, _orientation_only
from origin.views.utils.in_place import DoesNotParse as _DoesNotParse

_METADATA_ITEMS = frozenset((b"Exif", b"mime", b"uri "))
# Known items that are a picture, or how one is made of others.
_PICTURE_ITEMS = frozenset((b"hvc1", b"av01", b"grid", b"tmap"))
# The most bytes a `tmap` item has: one tone map for each of three colours.
_TONE_MAP = 142
# Known properties with a fixed length, version and flags included.
_PROPERTY_LENGTHS = {
    b"ispe": 12,
    b"irot": 1,
    b"imir": 1,
    b"pasp": 8,
    b"clli": 4,
    b"mdcv": 24,
    b"amve": 8,
    b"clap": 32,
}
# HEVC: the last type of a unit that is a part of the picture, and the parameter sets.
_LAST_SLICE = 21
_PARAMETER_SETS = (32, 33, 34)
# AV1: the types of unit that make up a picture: its settings, an empty mark, the head of
# a picture, its tiles, and the two together.
_AV1_SETTINGS, _AV1_MARK, _AV1_HEAD, _AV1_WHOLE = 1, 2, 3, 6
_AV1_PICTURE = (_AV1_SETTINGS, _AV1_MARK, _AV1_HEAD, 4, _AV1_WHOLE)
# The most properties in a file, lists of parameter sets in a property and sets in a
# list: far above what a photo has.
_MOST_PROPERTIES = 1000
_MOST_SETS = 8, 64
# A HEVC encoder makes a side at least this long, and even, and says how much of it to show.
_SHORTEST_SIDE = 64
# The most pixels of its last tiles that a grid leaves out: less than a phone's tile.
_TILE_PADDING = 511
# The `dinf` box of a file that holds its own data, with no address written.
_OWN_DATA = (
    b"\x00\x00\x00\x1cdref\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x0curl \x00\x00\x00\x01"
)
# The most boxes, with the bytes of the property lists, that are read of one file: far
# above what a photo has.
_MOST_IN_A_FILE = _MAX_CHUNKS
# The boxes whose own boxes are read, by the box they are in.
_READ_INSIDE = frozenset(
    ((None, b"meta"), (b"meta", b"iprp"), (b"meta", b"iinf"), (b"meta", b"iref"))
    + ((b"meta", b"grpl"), (b"iprp", b"ipco"))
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


def _check_size(data: bytes) -> None:
    """Raises when there is more in the file than is read of one. Every reader of a file
    asks this first: what it holds of the file then has one bound, however many boxes
    the file has of a kind."""
    left = _MOST_IN_A_FILE
    inside: list[tuple[bytes | None, int, int]] = [(None, 0, len(data))]
    while inside:
        parent, pos, end = inside.pop()
        for kind, _, content, stop in _boxes(data, pos, end):
            left -= 1 + (stop - content if (parent, kind) == (b"iprp", b"ipma") else 0)
            if left < 0:
                raise _DoesNotParse
            if (parent, kind) not in _READ_INSIDE:
                continue
            if kind in (b"meta", b"iref"):  # after version and flags
                content += 4
            elif kind == b"iinf":  # and the number of entries
                content += 6 if _number(data, content, 1) == 0 else 8
            inside.append((kind, content, stop))


def _item_types(
    data: bytes,
    pos: int,
    end: int,
    names: list[tuple[int, int]] | None = None,
    hidden: set[int] | None = None,
    *,
    known_only: bool = True,
) -> dict[int, bytes]:
    """The `iinf` box: the type of every item. Where their names are is added to `names`,
    and the items that are not shown to `hidden`. An entry that gives its item no type is
    left out, or with `known_only` the box does not parse."""
    pos += 6 if _number(data, pos, 1) == 0 else 8  # version, flags, entry count
    types = {}
    for kind, _, content, stop in _boxes(data, pos, end):
        version = _number(data, content, 1) if stop > content else 0
        if not known_only and (kind != b"infe" or version < 2):
            continue
        if kind != b"infe" or version not in (2, 3):
            raise _DoesNotParse
        id_size = 2 if version == 2 else 4
        at = content + 4 + id_size + 2  # version and flags, id, protection index
        item = _number(data, content + 4, id_size)
        types[item] = data[at : at + 4]
        if hidden is not None and _number(data, content + 3, 1) & 1:
            hidden.add(item)
        ends = data.find(b"\x00", at + 4, stop)
        if names is not None and ends > at + 4:
            names.append((at + 4, ends))
    return types


def _item_places(
    data: bytes, pos: int, idat: int | None, stop: int | None = None
) -> dict[int, list[tuple[int, int]]]:
    """The `iloc` box: where in the file each item's bytes are, as `(start, end)`.

    An item whose bytes are not plain ranges of this file gets an empty list. With
    `stop`, the places must end there and have no index.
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
        # The data reference is not looked at, as the decoders do not: it is this file.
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
        usable = method == 0 or (method == 1 and idat is not None)
        places[item] = ranges if usable and all(end > start for start, end in ranges) else []
    if stop is not None and (pos != stop or index_size):
        raise _DoesNotParse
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
        _check_size(data)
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
    """Whether the file has nothing but known parts, each with nothing beside what it
    is for: pictures and metadata items, listed once and with a fixed place, the
    properties `_known_property` takes, and no picture that is not shown, or shown
    only in part (`_all_shown`)."""
    top = list(_boxes(data, 0, len(data)))
    metas = [(content + 4, end) for kind, _, content, end in top if kind == b"meta"]
    if len(metas) != 1 or sum(kind == b"ftyp" for kind, *_ in top) != 1:
        return False
    boxes = [box for box in _filled(data, *metas[0]) if box[0] in _META_KEEP]
    got = {kind: (content, end) for kind, _, content, end in boxes}
    if len(got) != len(boxes) or b"ipro" in got:
        return False
    if not {b"pitm", b"iinf", b"iloc", b"iprp"} <= got.keys():
        return False
    if b"dinf" in got and data[slice(*got[b"dinf"])] != _OWN_DATA:
        return False
    if b"grpl" in got:
        for _, _, content, end in _filled(data, *got[b"grpl"]):
            # Version and flags, the group's id, and the ids in it.
            if end - content != 12 + 4 * _number(data, content + 8, 4):
                return False
    listed = _known_items(data, *got[b"iinf"])
    if listed is None:
        return False
    types, hidden = listed

    pos, end = got[b"iloc"]
    places = _item_places(data, pos, got[b"idat"][0] if b"idat" in got else None, end)
    count = _number(data, pos + 6, 2 if _number(data, pos, 1) < 2 else 4)
    if count != len(places) or places.keys() != types.keys() or not all(places.values()):
        return False

    pos, end = got[b"pitm"]
    id_size = 2 if _number(data, pos, 1) == 0 else 4
    primary = _number(data, pos + 4, id_size)
    if pos + 4 + id_size != end or types.get(primary) not in _PICTURE_ITEMS:
        return False
    properties = _known_properties(data, *got[b"iprp"])
    if properties is None:
        return False
    references = _references(data, *got[b"iref"]) if b"iref" in got else []

    pictures = {item: kind for item, kind in types.items() if kind in _PICTURE_ITEMS}
    shortest = _shortest_side(types)
    sizes = {}
    units = 0
    for item, kind in pictures.items():
        (start, end), *more = places[item]
        held = properties.get(item, {})
        if more or end > len(data) or len(held.get(b"ispe", ())) != 1:
            return False
        at = held[b"ispe"][0][0]
        sizes[item] = (_number(data, at + 4, 4), _number(data, at + 8, 4))
        if not all(
            _only_padding(data, clap, sizes[item], shortest) for clap, _ in held.get(b"clap", ())
        ):
            return False
        if kind == b"hvc1":
            if len(held.get(b"hvcC", ())) != 1:
                return False
            length_size = (data[held[b"hvcC"][0][0] + 21] & 3) + 1
            units = _count_slices(data, start, end, length_size, units)
        elif kind == b"av01":
            if len(held.get(b"av1C", ())) != 1 or not _one_av1_picture(data, start, end):
                return False
        elif kind == b"tmap" and end - start > _TONE_MAP:
            return False
    made_of: dict[int, list[int]] = {}
    for kind, item, to in references:
        if kind == b"dimg":
            if item in made_of:
                return False
            made_of[item] = to
    for item, kind in pictures.items():
        if kind == b"grid" and not _known_grid(
            data[slice(*places[item][0])],
            sizes[item],
            [sizes.get(t) for t in made_of.get(item, [])],
        ):
            return False
    return _all_shown(pictures, hidden, primary, references, sizes)


def _shortest_side(types: dict[int, bytes]) -> int:
    """The shortest side an encoder makes for these items. AV1 has none."""
    return 0 if b"av01" in types.values() else _SHORTEST_SIDE


def _only_padding(
    data: bytes, clap: int, size: tuple[int, int], shortest: int, most: int = 1
) -> bool:
    """Whether the `clap` property at `clap` takes no more off a picture of `size` than
    what an encoder adds to it: `most` pixels, or more on a side up to `shortest`."""
    for at, side in ((clap, size[0]), (clap + 8, size[1])):
        shown, parts = _number(data, at, 4), _number(data, at + 4, 4)
        if parts != 1 or (side - shown > most and side > shortest):
            return False
    return True


def _known_grid(held: bytes, size: tuple[int, int], tiles: list[tuple[int, int] | None]) -> bool:
    """Whether a grid that holds `held` is `size` large and is made of exactly `tiles`,
    all of one size and each at least partly in it."""
    if len(held) != (12 if held[1:2] and held[1] & 1 else 8):
        return False
    rows, columns = held[2] + 1, held[3] + 1
    number = (len(held) - 4) // 2
    said = (int.from_bytes(held[4 : 4 + number], "big"), int.from_bytes(held[4 + number :], "big"))
    if said != size or len(tiles) != rows * columns or len(set(tiles)) != 1 or tiles[0] is None:
        return False
    width, height = tiles[0]
    return all(
        0 <= count * side - whole < min(side, _TILE_PADDING + 1)
        for count, side, whole in ((columns, width, size[0]), (rows, height, size[1]))
    )


def _all_shown(
    pictures: dict[int, bytes],
    hidden: set[int],
    primary: int,
    references: list[tuple[bytes, int, list[int]]],
    sizes: dict[int, tuple[int, int]],
) -> bool:
    """Whether every hidden picture is a part of one that is shown, or is its thumbnail
    or depth or gain map, and those have the shape of the picture they belong to."""
    uses: dict[int, list[int]] = {}
    for kind, item, to in references:
        if kind == b"dimg" and pictures.get(item) in (b"grid", b"tmap"):
            uses.setdefault(item, []).extend(to)
        elif kind in (b"thmb", b"auxl"):
            for other in to:
                if not _same_shape(sizes.get(item), sizes.get(other)):
                    return False
                uses.setdefault(other, []).append(item)
    seen = {primary, *(item for item in pictures if item not in hidden)}
    left = list(seen)
    while left:
        for item in uses.get(left.pop(), []):
            if item not in seen:
                seen.add(item)
                left.append(item)
    return pictures.keys() <= seen


def _same_shape(first: tuple[int, int] | None, second: tuple[int, int] | None) -> bool:
    """Whether one picture is as wide for its height as the other, whatever their size."""
    if first is None or second is None:
        return False
    (width, height), (whole, high) = first, second
    # Rounding may add or take away a pixel or two.
    return abs(width * high - height * whole) <= 2 * max(whole, high)


def _known_items(data: bytes, pos: int, end: int) -> tuple[dict[int, bytes], set[int]] | None:
    """The type of every item in the `iinf` box and which are hidden, or None when one
    is not known, is listed twice, or has other text than its name and XMP's type."""
    types: dict[int, bytes] = {}
    hidden = set()
    first = pos + (6 if _number(data, pos, 1) == 0 else 8)
    for box, _, content, stop in _filled(data, first, end):
        version = _number(data, content, 1)
        if box != b"infe" or version not in (2, 3):
            return None
        id_size = 2 if version == 2 else 4
        item = _number(data, content + 4, id_size)
        at = content + 4 + id_size + 2
        kind = data[at : at + 4]
        if item in types or kind not in _PICTURE_ITEMS | _METADATA_ITEMS:
            return None
        types[item] = kind
        if _number(data, content + 3, 1) & 1:
            hidden.add(item)
        # The name, which is blanked, then nothing but the type XMP says it is.
        _, ended, after = data[at + 4 : stop].partition(b"\x00")
        if kind == b"mime":
            after = after.removeprefix(b"application/rdf+xml\x00")
        if not ended or after.strip(b"\x00"):
            return None
    return types, hidden


_Properties = dict[bytes, list[tuple[int, int]]]


def _known_properties(data: bytes, pos: int, end: int) -> dict[int, _Properties] | None:
    """The properties each item has in the `iprp` box, by type, as `(start, end)` of
    their content. None when one is not known."""
    boxes = _filled(data, pos, end)
    if [kind for kind, *_ in boxes] != [b"ipco", b"ipma"]:
        return None
    listed = _filled(data, *boxes[0][2:])
    if len(listed) > _MOST_PROPERTIES:
        return None
    if not all(_known_property(data, kind, content, stop) for kind, _, content, stop in listed):
        return None
    _, _, pos, end = boxes[1]
    found, after = _associations(data, pos, end)
    if after != end:
        return None
    items: dict[int, _Properties] = {}
    for item, indexes in found.items():
        held = items.setdefault(item, {})
        for index, _ in indexes:
            if index > len(listed):
                return None
            if index:
                kind, _, content, stop = listed[index - 1]
                held.setdefault(kind, []).append((content, stop))
    return items


def _associations(data: bytes, pos: int, end: int) -> tuple[dict[int, list[tuple[int, int]]], int]:
    """The `ipma` box: for each item, the place in the list of each of its properties and
    whether a reader must know it. And where the box's content ends."""
    id_size = 2 if _number(data, pos, 1) == 0 else 4
    index_size = 2 if _number(data, pos + 3, 1) & 1 else 1
    count = _number(data, pos + 4, 4)
    pos += 8
    if count > _MAX_CHUNKS:
        raise _DoesNotParse
    items: dict[int, list[tuple[int, int]]] = {}
    total = 0
    for _ in range(count):
        held = items.setdefault(_number(data, pos, id_size), [])
        many = _number(data, pos + id_size, 1)
        pos += id_size + 1
        total += many
        if total > _MAX_CHUNKS:
            raise _DoesNotParse
        for _ in range(many):
            needed, index = divmod(_number(data, pos, index_size), 1 << (8 * index_size - 1))
            held.append((index, needed))
            pos += index_size
    if pos > end:
        raise _DoesNotParse
    return items, pos


def _known_property(data: bytes, kind: bytes, pos: int, end: int) -> bool:
    """Whether the property is one that says how a picture is coded or shown, and holds
    nothing else, or one that is emptied."""
    if kind in _BLANK_PROPERTIES:
        return True
    if kind in _PROPERTY_LENGTHS:
        return end - pos == _PROPERTY_LENGTHS[kind]
    if kind == b"pixi":
        return end - pos == 5 + _number(data, pos + 4, 1)
    if kind == b"colr":
        return data[pos : pos + 4] in (b"prof", b"rICC") or (
            data[pos : pos + 4] == b"nclx" and end - pos == 11
        )
    if kind == b"auxC":  # what the picture is for, and nothing after it
        return data.find(b"\x00", pos + 4, end) == end - 1
    if kind == b"av1C":  # four bytes, and the settings of the picture
        return end - pos >= 4 and all(
            unit == _AV1_SETTINGS for unit, *_ in _av1_units(data, pos + 4, end)
        )
    if kind != b"hvcC" or end - pos < 23:
        return False
    arrays = data[pos + 22]
    pos += 23
    if arrays > _MOST_SETS[0]:
        return False
    for _ in range(arrays):
        unit = _number(data, pos, 1) & 0x3F
        if unit not in _PARAMETER_SETS:
            return False
        count = _number(data, pos + 1, 2)
        pos += 3
        if count > _MOST_SETS[1]:
            return False
        for _ in range(count):
            if _number(data, pos + 2, 1) >> 1 & 0x3F != unit:  # each says its type too
                return False
            pos += 2 + _number(data, pos, 2)
    return pos == end


def _count_slices(data: bytes, pos: int, end: int, length_size: int, count: int) -> int:
    """`count` and the units of the HEVC picture from `pos` to `end`, which must all be
    parts of the picture itself."""
    first = pos
    while pos < end:
        length = _number(data, pos, length_size)
        pos += length_size
        count += 1
        if length < 2 or count > _MAX_CHUNKS or _number(data, pos, 1) >> 1 & 0x3F > _LAST_SLICE:
            raise _DoesNotParse
        head = data[pos : pos + 3]
        if _hevc_layer(head) or (pos - length_size > first and _starts_picture(head[2:])):
            raise _DoesNotParse
        pos += length
    if pos != end:
        raise _DoesNotParse
    return count


def _hevc_layer(unit: bytes) -> int:
    """The layer a HEVC unit is of: 0 for the picture itself."""
    return (unit[0] & 1) << 5 | unit[1] >> 3


def _starts_picture(slice_head: bytes) -> bool:
    """Whether a HEVC or AVC slice, given from after the head of its unit, is the first
    of a picture."""
    return slice_head[:1] >= b"\x80"


def _av1_units(data: bytes, pos: int, end: int) -> Iterator[tuple[int, int, int, int]]:
    """`(type, start, start of the content, end)` of each AV1 unit from `pos` to `end`,
    which they must fill."""
    for _ in range(_MAX_CHUNKS):
        if pos == end:
            return
        start = pos
        first = _number(data, pos, 1)
        pos += 2 if first & 4 else 1  # with a byte that says which layer it is of
        if first & 2:
            size = 0
            for shift in range(0, 56, 7):
                part = _number(data, pos, 1)
                pos += 1
                size |= (part & 0x7F) << shift
                if part < 0x80:
                    break
            stop = pos + size
        else:  # to the end
            stop = end
        if first & 0x81 or not pos <= stop <= end:
            raise _DoesNotParse
        yield first >> 3 & 0xF, start, pos, stop
        pos = stop
    raise _DoesNotParse


def _one_av1_picture(data: bytes, pos: int, end: int) -> bool:
    """Whether there is exactly one coded AV1 picture from `pos` to `end`, and nothing
    beside it."""
    units = list(_av1_units(data, pos, end))
    kinds = [kind for kind, *_ in units]
    return (
        all(kind in _AV1_PICTURE for kind in kinds)
        and all(start == stop for kind, _, start, stop in units if kind == _AV1_MARK)
        and kinds.count(_AV1_HEAD) + kinds.count(_AV1_WHOLE) == 1
        and kinds.count(_AV1_SETTINGS) <= 1
    )


def _references(
    data: bytes, pos: int, end: int, *, exact: bool = True
) -> list[tuple[bytes, int, list[int]]]:
    """The `iref` box: the type of each reference, the item it is from and those it is to.
    With `exact`, there must be nothing beside them."""
    id_size = 2 if _number(data, pos, 1) == 0 else 4
    found = []
    total = 0
    for kind, _, content, stop in (_filled if exact else _boxes)(data, pos + 4, end):
        count = _number(data, content + id_size, 2)
        first = content + id_size + 2
        total += count
        last = first + count * id_size
        if (last != stop if exact else last > stop) or total > _MAX_CHUNKS:
            raise _DoesNotParse
        to = [_number(data, at, id_size) for at in range(first, last, id_size)]
        found.append((kind, _number(data, content, id_size), to))
    return found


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
