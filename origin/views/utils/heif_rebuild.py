"""Build a still HEIC or AVIF again from its coded pictures, without decoding them.

Used for a file that is not made of known parts only (`image_heif`) and that cannot be
decoded, or is too large for it. The new file holds the pictures that are shown, the
parts they are made of and their transparency, depth and gain maps, and of these only
what `_property` and `_coded` know how to read. Nothing else is copied: no metadata
items, thumbnails, names, groups or boxes of another kind.

A coded item holds one picture: what follows it, or is of another layer, is left out.
A picture that is shown only in part cannot be cut without decoding it. It is left out,
or when it is the main picture, `PictureShownInPart` is raised.
"""

from __future__ import annotations

import logging
import struct
from collections import deque
from collections.abc import Iterator

from origin.views.utils.image_chunks import _MAX_CHUNKS, strip_jpeg
from origin.views.utils.image_heif import (
    _AV1_HEAD,
    _AV1_MARK,
    _AV1_PICTURE,
    _AV1_SETTINGS,
    _AV1_WHOLE,
    _LAST_SLICE,
    _PARAMETER_SETS,
    _PROPERTY_LENGTHS,
    _TONE_MAP,
    _associations,
    _av1_units,
    _boxes,
    _hevc_layer,
    _item_places,
    _item_types,
    _number,
    _only_padding,
    _references,
    _same_shape,
    _shortest_side,
    _starts_picture,
)
from origin.views.utils.in_place import DoesNotParse

logger = logging.getLogger(__name__)

_CODED = frozenset((b"hvc1", b"av01", b"avc1", b"jpeg"))
# Pictures made of others, which their `dimg` reference names.
_MADE = frozenset((b"grid", b"tmap", b"iden", b"iovl"))
_BRANDS = frozenset(
    (b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"mif2", b"mif3", b"msf1")
    + (b"avif", b"miaf", b"MiHB", b"MiHE", b"MiHA", b"MA1A", b"MA1B", b"tmap", b"avci", b"jpeg")
)
# The operating point and the layer of an AV1 picture to show, beside the known ones.
_LENGTHS = {**_PROPERTY_LENGTHS, b"a1op": 1, b"lsel": 2}
# The most pixels at an edge that count as an encoder's padding: less than a block.
_PADDING = 15
# The most pixels of its last tiles that a grid leaves out: less than a large tile.
_LARGE_TILE_PADDING = 2047
_MOST_ITEMS = 0xFFFF
# The boxes without which a file has no picture.
_NEEDED = frozenset((b"pitm", b"iinf", b"iloc", b"iprp"))
_NONE = (b"", 0, 0, 0)
# HEVC: the units that hold the settings of a picture, and the one that says its size.
_HEVC_SET_UNITS = (32, 33, 34)
_HEVC_SPS = 33
# The items of the usual phone photo (`usual_picture`).
_USUAL_ITEMS = frozenset((b"hvc1", b"grid", b"tmap", b"Exif", b"mime", b"uri "))
# One tile, or one picture beside a tiled one: phones write 512 x 512 tiles.
_MAX_PART_PIXELS = 12_600_000
# The most pictures of its own that a photo lists (`image_sanitize._MAX_HEIF_PICTURES`).
_MAX_LISTED = 8
# AVC: the units of a picture that is coded on its own, with its parameter sets.
_AVC_SLICES = (1, 5)
_AVC_UNITS = (*_AVC_SLICES, 7, 8)
_AVC_HIGH = (100, 110, 122, 144)
# In place of a picture that cannot be cut.
_NOTHING = bytes(16)


class PictureShownInPart(Exception):
    """The main picture is shown only in part, and cannot be cut without decoding it."""


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + kind + payload


def rebuild_still(data: bytes, *, without_movie: bool = False) -> bytes | None:
    """The file built again from what is shown of it, or None when it does not parse. A
    file that moves gives None, or with `without_movie` its still pictures. Raises
    `PictureShownInPart`."""
    try:
        return _File(data, without_movie).build()
    except DoesNotParse:
        return None


def shown_part(data: bytes) -> tuple[int, int, int, int] | None:
    """What the main picture's `clap` property says to show, as `(left, top, right,
    bottom)` before any turn. None when all of it is shown, or when it says nothing that
    can be shown."""
    file = _File(data)
    size = file.sizes.get(file.primary)
    claps = [held for kind, held, _ in file.properties.get(file.primary, []) if kind == b"clap"]
    if size is None or not claps:
        return None
    return _clap_edges(claps[0], size)


def _clap_edges(clap: bytes, size: tuple[int, int]) -> tuple[int, int, int, int] | None:
    numbers = struct.unpack(">IIIIiIiI", clap)
    if not all(numbers[1::2]):
        return None
    edges = []
    for side, at in ((size[0], 0), (size[1], 2)):
        shown = numbers[at] / numbers[at + 1]
        middle = side / 2 + numbers[at + 4] / numbers[at + 5]
        first = max(0, round(middle - shown / 2))
        last = min(side, round(middle + shown / 2))
        if last <= first:
            return None
        edges.append((first, last))
    (left, right), (top, bottom) = edges
    return left, top, right, bottom


def main_colours(data: bytes) -> bytes | None:
    """The numbers of the colours and of the brightness curve of the main picture, two
    bytes each. None when the file does not say them."""
    file = _File(data)
    for item in (file.primary, *file.made_of.get(file.primary, [])[:1]):
        for kind, held, _ in file.properties.get(item, []):
            if kind == b"colr" and held[:4] == b"nclx":
                return held[4:8]
    return None


def one_of_each(data: bytes, fmt: str) -> bytes:
    """`data` with every box of a picture's description there once, so that each reader of
    the file reads the same one: any other is made a `free` box, and stays where it is.
    `fmt` says which one its decoder reads."""
    try:
        return _one_of_each(data, fmt)
    except DoesNotParse:
        return data


def _one_of_each(data: bytes, fmt: str) -> bytes:
    metas = [box for box in _boxes(data, 0, len(data)) if box[0] == b"meta"]
    inside = [list(_boxes(data, content + 4, end)) for _, _, content, end in metas]
    whole = [n for n, boxes in enumerate(inside) if _NEEDED <= {kind for kind, *_ in boxes}]
    if not whole:
        return data
    read = whole[-1 if fmt == "HEIF" else 0]
    others = [start for n, (_, start, *_) in enumerate(metas) if n != read]

    def keep_first(boxes: list[tuple[bytes, int, int, int]], kinds: frozenset[bytes]) -> None:
        seen = set()
        for kind, start, _, _ in boxes:
            if kind in kinds and kind in seen:
                others.append(start)
            seen.add(kind)

    keep_first(inside[read], _NEEDED | {b"iref", b"idat"})
    iprp = next(box for box in inside[read] if box[0] == b"iprp")
    keep_first(list(_boxes(data, *iprp[2:])), frozenset((b"ipco",)))
    if not others:
        return data
    out = bytearray(data)
    for start in others:
        out[start + 4 : start + 8] = b"free"
    return bytes(out)


def coded_pixels(data: bytes) -> int | None:
    """The pixels that decoding the pictures in the file can take: of every coded one, by
    the sizes it says, shown or not, and of every one made of others, for what it is
    larger than the coded ones it is made of. None when they cannot be counted."""
    try:
        return _coded_pixels(data)
    except DoesNotParse:
        return None


def _coded_pixels(data: bytes) -> int:
    """`coded_pixels`. Raises `DoesNotParse`."""
    _, _, pos, end = next((box for box in _boxes(data, 0, len(data)) if box[0] == b"meta"), _NONE)
    got = {kind: (content, stop) for kind, _, content, stop in _boxes(data, pos + 4, end)}
    if not _NEEDED <= got.keys():
        raise DoesNotParse
    sizes: list[int] = []
    held: dict[int, int] = {}
    boxes = list(_boxes(data, *got[b"iprp"]))
    for _, _, content, stop in (box for box in boxes if box[0] == b"ipco"):
        sizes += [
            _number(data, at + 4, 4) * _number(data, at + 8, 4) if kind == b"ispe" else 0
            for kind, _, at, _ in _boxes(data, content, stop)
        ]
    for _, _, content, stop in (box for box in boxes if box[0] == b"ipma"):
        for item, indexes in _associations(data, content, stop)[0].items():
            for index, _ in indexes:
                if 0 < index <= len(sizes):
                    held[item] = max(held.get(item, 0), sizes[index - 1])
    types = _item_types(data, *got[b"iinf"], known_only=False)
    coded = {item: held.get(item, 0) for item, kind in types.items() if kind not in _MADE}
    if not all(coded[item] for item, kind in types.items() if kind in _CODED):
        raise DoesNotParse
    canvases = [item for item, kind in types.items() if kind in (b"grid", b"iovl")]
    if not canvases:
        return sum(coded.values())
    idat = got[b"idat"][0] if b"idat" in got else None
    places = _item_places(data, got[b"iloc"][0], idat)
    made_of: dict[int, set[int]] = {}
    for kind, item, to in _references(data, *got[b"iref"], exact=False) if b"iref" in got else []:
        if kind == b"dimg":
            made_of.setdefault(item, set()).update(to)
    total = sum(coded.values())
    for item in canvases:
        content = b"".join(
            data[start : min(end, start + 18)] for start, end in places.get(item, [])
        )
        number = 4 if _number(content, 1, 1) & 1 else 2
        at = 4 if types[item] == b"grid" else 10
        canvas = _number(content, at, number) * _number(content, at + number, number)
        total += max(0, canvas - sum(coded.get(part, 0) for part in made_of.get(item, ())))
    return total


def usual_picture(data: bytes) -> tuple[int, int] | None:
    """The pixels of the main picture as it is coded, before its crop, and of the largest
    picture that the file's settings name. None unless every coded picture is of the
    usual kind that a phone writes: HEVC, 8 bits, colour at half resolution or none, with
    its settings kept outside its data. Raises for a file that cannot be read."""
    file = _File(data)
    if not set(file.types.values()) <= _USUAL_ITEMS:
        return None
    areas = [_settings_area(held) for held in _raw_settings(data)]
    if not areas or None in areas:
        return None
    for item, kind in file.types.items():
        if kind == b"hvc1":
            held = file._held(item)
            if not held or _holds_settings(held):
                return None
    beside = {item for kind, item, _ in file.references if kind in (b"thmb", b"auxl")}
    listed = [
        item
        for item, kind in file.types.items()
        if kind in (b"hvc1", b"grid") and item not in file.hidden and item not in beside
    ]
    if len(listed) > _MAX_LISTED:
        return None
    size = file.sizes.get(file.primary)
    if size is None:
        return None
    if file.types.get(file.primary) == b"grid":
        parts = file.made_of.get(file.primary, [])
        if not parts or any(file.types.get(part) != b"hvc1" for part in parts):
            return None
        if max(areas) > _MAX_PART_PIXELS:
            return None
    elif file.types.get(file.primary) != b"hvc1":
        return None
    return size[0] * size[1], max(areas)


def _raw_settings(data: bytes) -> list[bytes]:
    """The content of every `hvcC` property, as it is in the file."""
    found = []
    for kind, _, content, end in _boxes(data, 0, len(data)):
        if kind != b"meta":
            continue
        for name, _, where, stop in _boxes(data, content + 4, end):
            if name != b"iprp":
                continue
            for inner, _, at, finish in _boxes(data, where, stop):
                if inner == b"ipco":
                    found += [
                        data[start:last]
                        for one, _, start, last in _boxes(data, at, finish)
                        if one == b"hvcC"
                    ]
    return found


def _settings_area(held: bytes) -> int | None:
    """The largest picture that an `hvcC` says it holds, or None when it says another
    kind than the usual one. Both what it says first and each set in it count."""
    # Chroma format, the two bit depths, and lengths of four bytes before each unit.
    if len(held) < 23 or held[16] & 3 > 1 or held[17] & 7 or held[18] & 7 or held[21] & 3 != 3:
        return None
    largest = 0
    pos = 23
    for _ in range(held[22]):
        count = _number(held, pos + 1, 2)
        pos += 3
        for _ in range(count):
            length = _number(held, pos, 2)
            unit = held[pos + 2 : pos + 2 + length]
            if length < 2 or len(unit) != length:
                raise DoesNotParse
            if unit[0] >> 1 & 0x3F == _HEVC_SPS:
                area = _picture_area(unit)
                if area is None:
                    return None
                largest = max(largest, area)
            pos += 2 + length
    return largest or None


def _picture_area(unit: bytes) -> int | None:
    """The pixels of a picture whose HEVC sequence settings are `unit`, or None when it
    has more than 8 bits, colour at more than half resolution, or layers."""
    if (unit[0] & 1) << 5 | unit[1] >> 3:  # a layer above the first is written otherwise
        return None
    held = unit[2:].replace(b"\x00\x00\x03", b"\x00\x00")[:256]
    bits = int.from_bytes(held, "big")
    left = 8 * len(held)

    def take(count: int) -> int:
        nonlocal left
        left -= count
        if left < 0:
            raise DoesNotParse
        return bits >> left & ((1 << count) - 1)

    def number() -> int:  # Exp-Golomb
        zeros = 0
        while not take(1):
            zeros += 1
            if zeros > 31:
                raise DoesNotParse
        return (1 << zeros) - 1 + take(zeros)

    take(4)
    layers = take(3)
    take(1)
    take(96)  # profile, tier and level
    present = [(take(1), take(1)) for _ in range(layers)]
    if layers:
        take(2 * (8 - layers))
    for profile, level in present:
        take(88 * profile + 8 * level)
    number()  # the id of these settings
    if number() > 1:  # chroma format: none or 4:2:0
        return None
    width, height = number(), number()
    if take(1):  # a window
        for _ in range(4):
            number()
    if number() or number():  # bits above 8
        return None
    return width * height


def _holds_settings(held: bytes) -> bool:
    """Whether a coded picture, each unit after four bytes of length, has settings of its
    own among its units."""
    pos = 0
    while pos < len(held):
        length = _number(held, pos, 4)
        if not length or pos + 4 + length > len(held):
            raise DoesNotParse
        if held[pos + 4] >> 1 & 0x3F in _HEVC_SET_UNITS:
            return True
        pos += 4 + length
    return False


def av1_pixels(data: bytes) -> int | None:
    """The pixels of every AV1 picture in the file, as it is coded. None when one is coded
    with more than its size says."""
    file = _File(data)
    seen = {}
    total = 0
    for item, kind in file.types.items():
        places = tuple(file.places.get(item, []))
        if kind != b"av01" or not places:
            continue
        if places not in seen:
            seen[places] = coded_size(file._held(item))
        said, coded = file.sizes.get(item), seen[places]
        if said is None or coded is None or coded[0] * coded[1] > said[0] * said[1]:
            return None
        total += coded[0] * coded[1]
    return total


def coded_size(held: bytes) -> tuple[int, int] | None:
    """The largest width and height in the settings of an AV1 picture, or None when they
    cannot be read."""
    sizes = [
        _av1_size(held[start:end])
        for kind, _, start, end in _av1_units(held, 0, len(held))
        if kind == _AV1_SETTINGS
    ]
    known = [size for size in sizes if size]
    if not known or len(known) < len(sizes):
        return None
    return max(width for width, _ in known), max(height for _, height in known)


def _av1_size(settings: bytes) -> tuple[int, int] | None:
    settings = settings[:512]  # the size is near the start
    bits = int.from_bytes(settings, "big")
    left = 8 * len(settings)

    def take(count: int) -> int:
        nonlocal left
        left -= count
        if left < 0:
            raise DoesNotParse
        return bits >> left & ((1 << count) - 1)

    try:
        take(4)  # the profile, and whether it is a still picture
        if take(1):  # a short form for still pictures
            take(5)
        else:
            if take(1):  # timing
                take(64)
                if take(1):
                    zeros = 0
                    while not take(1):
                        zeros += 1
                    take(zeros)
                if take(1):  # a model of the decoder, which no still picture needs
                    return None
            delays = take(1)
            for _ in range(take(5) + 1):
                take(12)
                if take(5) > 7:
                    take(1)
                if delays and take(1):
                    take(4)
        across, down = take(4) + 1, take(4) + 1
        return take(across) + 1, take(down) + 1
    except DoesNotParse:
        return None


class _File:
    """What there is to know of the pictures in a file. Raises `DoesNotParse`."""

    def __init__(self, data: bytes, without_movie: bool = False) -> None:
        self.data = data
        self.read = 0  # how many bytes of items were read
        meta = None
        for kind, _, content, end in _boxes(data, 0, len(data)):
            if kind == b"moov" and not without_movie:
                raise DoesNotParse
            if kind == b"meta":
                meta = (content + 4, end)
        if meta is None:
            raise DoesNotParse
        got = {kind: (content, end) for kind, _, content, end in _boxes(data, *meta)}
        if not _NEEDED <= got.keys():
            raise DoesNotParse
        self.hidden: set[int] = set()
        self.types = _item_types(data, *got[b"iinf"], hidden=self.hidden, known_only=False)
        idat = got[b"idat"][0] if b"idat" in got else None
        # A file that is cut off keeps what there is of its pictures.
        self.places = {
            item: [(start, min(end, len(data))) for start, end in ranges if start < len(data)]
            for item, ranges in _item_places(data, got[b"iloc"][0], idat).items()
        }
        pos = got[b"pitm"][0]
        self.primary = _number(data, pos + 4, 2 if _number(data, pos, 1) == 0 else 4)
        self.references = _references(data, *got[b"iref"], exact=False) if b"iref" in got else []
        self.made_of = {
            item: to
            for kind, item, to in self.references
            if kind == b"dimg" and self.types.get(item) in _MADE
        }
        self._read_properties(*got[b"iprp"])

    def _read_properties(self, pos: int, end: int) -> None:
        """Fills `properties`, by item `(type, content, whether it must be known)`; `sizes`;
        and `cut`, the pictures of which only a part is shown."""
        data = self.data
        listed: list[tuple[bytes, bytes] | None] = []
        lists = []
        for kind, _, content, stop in _boxes(data, pos, end):
            if kind == b"ipma":
                lists.append((content, stop))
            elif kind == b"ipco" and not listed:
                for name, _, where, finish in _boxes(data, content, stop):
                    held = _property(name, data[where:finish])
                    listed.append(None if held is None else (name, held))
        self.properties: dict[int, list[tuple[bytes, bytes, int]]] = {}
        for content, stop in lists:
            for item, indexes in _associations(data, content, stop)[0].items():
                for index, needed in indexes:
                    one = listed[index - 1] if 0 < index <= len(listed) else None
                    if one is not None:
                        self.properties.setdefault(item, []).append((*one, needed))
        for item, kind in self.types.items():
            held = self.properties.setdefault(item, [])
            if kind == b"av01" and not any(one == b"ispe" for one, *_ in held):
                self._add_size(item, held)
        self.sizes = {}
        self.cut = set()
        for item, held in self.properties.items():
            sizes = [one for kind, one, _ in held if kind == b"ispe"]
            if sizes:
                self.sizes[item] = (_number(sizes[0], 4, 4), _number(sizes[0], 8, 4))
        shortest = _shortest_side(self.types)
        for item, held in self.properties.items():
            for kind, one, _ in held:
                size = self.sizes.get(item)
                if kind == b"clap" and (
                    size is None
                    or _clap_edges(one, size)
                    and not _only_padding(one, 0, size, shortest, _PADDING)
                ):
                    self.cut.add(item)

    def _add_size(self, item: int, properties: list[tuple[bytes, bytes, int]]) -> None:
        """Gives an AV1 picture that has no size, as some encoders write the transparency,
        the one in its own settings."""
        try:
            size = coded_size(self._held(item))
        except DoesNotParse:
            return
        if size:
            properties.insert(0, (b"ispe", bytes(4) + struct.pack(">II", *size), 0))

    def _tiles(self, item: int) -> tuple[bytes, list[int]]:
        """The content of a grid and its tiles, without rows and columns outside it."""
        held = self._held(item)
        number = 4 if held[1:2] and held[1] & 1 else 2
        held = held[: 4 + 2 * number]
        tiles = self.made_of.get(item, [])
        if len(held) != 4 + 2 * number or not tiles or tiles[0] not in self.sizes:
            raise DoesNotParse
        rows, columns = held[2] + 1, held[3] + 1
        width, height = self.sizes[tiles[0]]
        if not width or not height or len(tiles) < rows * columns:
            raise DoesNotParse
        across = min(columns, max(1, -(-_number(held, 4, number) // width)))
        down = min(rows, max(1, -(-_number(held, 4 + number, number) // height)))
        if (
            max(
                across * width - _number(held, 4, number),
                down * height - _number(held, 4 + number, number),
            )
            > _LARGE_TILE_PADDING
        ):
            self.cut.add(item)
        shown = [tiles[row * columns + column] for row in range(down) for column in range(across)]
        return held[:2] + bytes((down - 1, across - 1)) + held[4:], shown

    def _covers(self, held: bytes, parts: list[int]) -> bool:
        """Whether an overlay that holds `held` shows all of each of its `parts`."""
        number = 4 if held[1] & 1 else 2
        numbers = [
            int.from_bytes(held[at : at + number], "big", signed=at >= 10 + 2 * number)
            for at in range(10, len(held), number)
        ]
        across, down, *offsets = numbers
        for part, left, top in zip(parts, offsets[::2], offsets[1::2]):
            width, height = self.sizes.get(part, (across + 1, down + 1))
            if left < 0 or top < 0 or left + width > across or top + height > down:
                return False
        return True

    def _held(self, item: int) -> bytes:
        ranges = self.places.get(item, [])
        self.read += sum(end - start for start, end in ranges)
        # An item is read at most twice. More means ranges that lie over each other.
        if self.read > 2 * len(self.data):
            raise DoesNotParse
        return b"".join(self.data[start:end] for start, end in ranges)

    def _kept(self) -> dict[int, tuple[bytes | None, list[int]]]:
        """The items to write: what a made picture holds (None for a coded one), and the
        items it is made of."""
        maps: dict[int, list[int]] = {}
        beside = {part for to in self.made_of.values() for part in to}
        for kind, item, to in self.references:
            if kind in (b"thmb", b"auxl"):
                beside.add(item)
            if kind == b"auxl":
                for other in to:
                    if _same_shape(self.sizes.get(item), self.sizes.get(other)):
                        maps.setdefault(other, []).append(item)
        left = [
            item
            for item, kind in self.types.items()
            if kind in _CODED | _MADE and item not in self.hidden | beside
        ]
        left = deque([self.primary, *(item for item in left if item != self.primary)])
        kept: dict[int, tuple[bytes | None, list[int]]] = {}
        while left:
            item = left.popleft()
            kind = self.types.get(item)
            if item in kept or item in self.cut or kind not in _CODED | _MADE:
                continue
            made: list[int] = []
            held = None
            try:
                if kind == b"grid":
                    held, made = self._tiles(item)
                elif kind in _MADE:
                    made = self.made_of.get(item, [])
                    held = _made(kind, self._held(item), len(made))
                    if kind == b"iovl" and not self._covers(held, made):
                        self.cut.add(item)
            except DoesNotParse:
                if item == self.primary:
                    raise
                continue
            # A picture made of one that is left out is left out with it.
            if item in self.cut or any(part in self.cut or part not in self.types for part in made):
                self.cut.add(item)
                continue
            kept[item] = held, made
            left += made + maps.get(item, [])
        return kept

    def build(self) -> bytes:
        if self.types.get(self.primary) not in _CODED | _MADE:
            raise DoesNotParse
        kept = self._kept()
        if self.primary in self.cut:
            raise PictureShownInPart
        coded = _Coded(self)
        parts = {part for _, made in kept.values() for part in made}
        items: list[tuple[int, bytes, bytes]] = []  # the number, type and content of each
        for item, (held, _) in kept.items():
            content = coded.content(item) if held is None else held
            if held is None and not content:
                if item == self.primary:
                    raise DoesNotParse
                if item not in parts:
                    continue
                content = _NOTHING  # the others keep their places
            items.append((item, self.types[item], content))
        if len(items) > _MOST_ITEMS:
            raise DoesNotParse
        numbers = {item: number for number, (item, *_) in enumerate(items, 1)}
        references = [
            (b"dimg", item, made) for item, (_, made) in kept.items() if made and item in numbers
        ]
        references += [
            (kind, item, [other for other in to if other in numbers])
            for kind, item, to in self.references
            if kind in (b"auxl", b"prem") and item in numbers
        ]
        listed = [
            (kind, numbers[item], [numbers[other] for other in to if other in numbers])
            for kind, item, to in references
        ]
        return self._write(items, numbers, [one for one in listed if one[2]])

    def _write(
        self,
        items: list[tuple[int, bytes, bytes]],
        numbers: dict[int, int],
        references: list[tuple[bytes, int, list[int]]],
    ) -> bytes:
        infe = b"".join(
            _box(
                b"infe",
                bytes((2, 0, 0, item in self.hidden))
                + struct.pack(">HH", numbers[item], 0)
                + kind
                + b"\0",
            )
            for item, kind, _ in items
        )
        listed: dict[tuple[bytes, bytes], int] = {}
        ipma = []
        for item, _, _ in items:
            held = self.properties.get(item, [])[:255]
            indexes = [
                needed << 15 | listed.setdefault((kind, one), len(listed) + 1)
                for kind, one, needed in held
            ]
            ipma.append(struct.pack(f">HB{len(held)}H", numbers[item], len(held), *indexes))
        if len(listed) > 0x7FFF:
            raise DoesNotParse
        iprp = _box(b"ipco", b"".join(_box(*one) for one in listed)) + _box(
            b"ipma", bytes(3) + b"\x01" + struct.pack(">I", len(items)) + b"".join(ipma)
        )
        iref = b"".join(
            _box(kind, struct.pack(f">HH{len(to)}H", item, len(to), *to))
            for kind, item, to in references
        )
        # Items that hold the same bytes share them.
        contents = list(dict.fromkeys(content for *_, content in items if content))

        def head(start: int) -> bytes:
            at = {}
            for content in contents:
                at[content] = start
                start += len(content)
            iloc = b"".join(
                struct.pack(">HHH", numbers[item], 0, 1)
                + struct.pack(">II", at[content], len(content))
                if content
                else struct.pack(">HHH", numbers[item], 0, 0)
                for item, _, content in items
            )
            return _box(b"ftyp", self._brands()) + _box(
                b"meta",
                bytes(4)
                + _box(b"hdlr", bytes(8) + b"pict" + bytes(13))
                + _box(b"pitm", bytes(4) + struct.pack(">H", numbers[self.primary]))
                + _box(b"iloc", bytes(4) + b"\x44\0" + struct.pack(">H", len(items)) + iloc)
                + _box(b"iinf", bytes(4) + struct.pack(">H", len(items)) + infe)
                + (_box(b"iref", bytes(4) + iref) if iref else b"")
                + _box(b"iprp", iprp),
            )

        size = sum(map(len, contents)) + 8
        start = len(head(0)) + 8
        if start + size > 0xFFFFFFFF:
            raise DoesNotParse
        return b"".join((head(start), struct.pack(">I", size), b"mdat", *contents))

    def _brands(self) -> bytes:
        data = self.data
        end = min(_number(data, 0, 4), len(data))
        major = data[8:12] if data[8:12] in _BRANDS else b"mif1"
        others = dict.fromkeys(data[at : at + 4] for at in range(16, end - 3, 4))
        return major + bytes(4) + b"".join(one for one in others if one in _BRANDS)


class _Coded:
    """The cleaned bytes of coded pictures. Each range of the file is read once."""

    def __init__(self, file: _File) -> None:
        self.file = file
        self.seen: dict[tuple, bytes] = {}

    def content(self, item: int) -> bytes:
        """What the coded picture holds, or nothing when it cannot be read."""
        file = self.file
        kind = file.types[item]
        length_size = 0
        for name, held, _ in file.properties.get(item, []):
            if (kind, name) == (b"hvc1", b"hvcC"):
                length_size = (held[21] & 3) + 1
            elif (kind, name) == (b"avc1", b"avcC"):
                length_size = (held[4] & 3) + 1
        key = (kind, length_size, *file.places.get(item, []))
        if key not in self.seen:
            self.seen[key] = _coded(kind, file._held(item), length_size)
        return self.seen[key]


def _coded(kind: bytes, held: bytes, length_size: int) -> bytes:
    """The units of a coded picture that are parts of the picture itself, up to where
    another one starts."""
    if kind == b"jpeg":
        return strip_jpeg(held) or b"" if held[:2] == b"\xff\xd8" else b""
    if kind == b"av01":
        return _av1(held, _AV1_PICTURE, one=True)
    if not length_size:
        return b""
    out = []
    pos = 0
    started = False
    for _ in range(_MAX_CHUNKS):
        first = pos + length_size
        length = int.from_bytes(held[pos:first], "big")
        unit = held[first : first + length]  # shorter in a file that is cut off
        if not unit:
            return b"".join(out)
        if kind == b"hvc1":
            unit_type = unit[0] >> 1 & 0x3F
            is_slice = unit_type <= _LAST_SLICE
            known = is_slice or unit_type in _PARAMETER_SETS
            known = known and len(unit) > 1 and not _hevc_layer(unit)
            head = unit[2:3]
        else:
            is_slice = unit[0] & 0x1F in _AVC_SLICES
            known = unit[0] & 0x1F in _AVC_UNITS
            head = unit[1:2]
        if known and is_slice:
            if started and _starts_picture(head):
                return b"".join(out)
            started = True
        if known:
            out += (len(unit).to_bytes(length_size, "big"), unit)
        pos = first + length
    raise DoesNotParse


def _av1(held: bytes, kinds: tuple[int, ...], *, one: bool = False) -> bytes:
    """The units of those kinds, with `one` up to the mark after the first picture."""
    out = []
    started = False
    try:
        for kind, start, _, end in _av1_units(held, 0, len(held)):
            if one and started and kind == _AV1_MARK:
                break
            started = started or kind in (_AV1_HEAD, _AV1_WHOLE)
            if kind in kinds:
                out.append(held[start:end])
    except DoesNotParse:  # what is before the damage stays
        pass
    return b"".join(out)


def _made(kind: bytes, held: bytes, count: int) -> bytes:
    """What a picture made of `count` others holds."""
    if kind == b"iden":
        return b""
    if kind == b"tmap":
        return held[:_TONE_MAP]
    # An overlay: a colour, its size, and where each picture goes.
    number = 4 if held[1:2] and held[1] & 1 else 2
    length = 10 + number * (2 + 2 * count)
    if len(held) < length:
        raise DoesNotParse
    return held[:length]


def _property(kind: bytes, held: bytes) -> bytes | None:
    """What a property holds for the picture, or None when it is not known."""
    try:
        if kind in _LENGTHS:
            return held[: _LENGTHS[kind]] if len(held) >= _LENGTHS[kind] else None
        if kind == b"pixi":
            return held[: 5 + _number(held, 4, 1)]
        if kind == b"colr":
            if held[:4] == b"nclx" and len(held) >= 11:
                return held[:11]
            return held if held[:4] in (b"prof", b"rICC") else None
        if kind == b"auxC":  # what the picture is for
            use, ended, _ = held[4:].partition(b"\x00")
            return held[:4] + use + b"\x00" if ended else None
        if kind == b"hvcC":
            return _hevc_settings(held)
        if kind == b"avcC":
            return _avc_settings(held)
        if kind == b"av1C" and len(held) >= 4:
            return held[:4] + _av1(held[4:], (1,))
    except DoesNotParse:
        pass
    return None


def _sets(held: bytes, pos: int, count: int) -> tuple[bytes, int]:
    """`count` parameter sets from `pos`, each with its length, and where they end."""
    start = pos
    for _ in range(count):
        pos += 2 + _number(held, pos, 2)
        if pos > len(held):
            raise DoesNotParse
    return held[start:pos], pos


def _hevc_settings(held: bytes) -> bytes:
    if len(held) < 23:
        raise DoesNotParse
    arrays = []
    pos = 23
    for _ in range(held[22]):
        kind = _number(held, pos, 1) & 0x3F
        sets, after = _sets(held, pos + 3, _number(held, pos + 1, 2))
        # Each set says its own type too.
        if kind in _PARAMETER_SETS and all(one >> 1 & 0x3F == kind for one in _firsts(sets)):
            arrays.append(held[pos : pos + 3] + sets)
        pos = after
    return held[:22] + bytes((len(arrays),)) + b"".join(arrays)


def _firsts(sets: bytes) -> Iterator[int]:
    """The first byte of each parameter set."""
    pos = 0
    while pos < len(sets):
        yield _number(sets, pos + 2, 1)
        pos += 2 + _number(sets, pos, 2)


def _avc_settings(held: bytes) -> bytes:
    count = _number(held, 5, 1) & 0x1F
    _, pos = _sets(held, 6, count)
    _, end = _sets(held, pos + 1, _number(held, pos, 1))
    if held[1] in _AVC_HIGH and end + 4 <= len(held):  # three numbers, then no more sets
        return held[: end + 3] + b"\x00"
    return held[:end]
