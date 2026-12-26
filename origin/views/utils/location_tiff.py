"""Take the location out of a TIFF structure where it is.

A TIFF block is what a TIFF file, a camera raw file of that family (DNG, CR2, NEF, ARW,
PEF, ORF, RW2 and others) and a picture's EXIF are written in. The position sits in a
directory of its own (the GPS IFD), and can also be written in an XMP text. The values
of the GPS directory are zeroed and the directory is left holding its version number
alone; the position and place names in the XMP, and the place names in IPTC data, are
written over with spaces. A copy of the EXIF among Photoshop's resources is such a
block too, and is treated as one. Nothing moves, and no other byte changes. A raw file carries
previews as JPEG with an EXIF, XMP and IPTC of their own: those are cleaned the same way.
A block of text that runs past the end of the file is cleaned as far as it is there.

The block does not parse, and is left as it is, when something to be written over is
also part of another value or of the picture data.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass
from functools import partial

from origin.views.utils.image_heif import _overlap
from origin.views.utils.in_place import DoesNotParse, Patches
from origin.views.utils.location_iptc import blank_iptc_places, blank_resource_places
from origin.views.utils.location_xmp import MAX_XMP_BYTES, blank_xmp_position

logger = logging.getLogger(__name__)

# How a file laid out as TIFF starts: TIFF and BigTIFF in either byte order, then
# Olympus and Panasonic raw, which have a number of their own in the same place.
_STARTS = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+", b"IIRO", b"IIRS", b"MMOR", b"IIU\x00")
_CLASSIC = frozenset((42, 0x4F52, 0x5352, 0x55))

# Bytes of one value of each TIFF type.
_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}
_TYPE_SIZES |= {13: 4, 16: 8, 17: 8, 18: 8}
# The types an offset or a length is written as.
_WHOLE_NUMBERS = frozenset((3, 4, 13, 16, 18))

_SUB_IFDS = 0x014A
_XMP = 0x02BC
_IPTC = 0x83BB
_PHOTOSHOP = 0x8649
# The entries that hold a place in text, and what takes it out of each.
_TEXTS = {_XMP: blank_xmp_position, _IPTC: blank_iptc_places}
_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825
# Where the picture data is: (the tag of the offsets, the tag of the lengths).
_PICTURE_DATA = ((0x0111, 0x0117), (0x0144, 0x0145), (0x0201, 0x0202))

# Far above what a camera or a raw converter writes, and what bounds the work a file
# that points many times at the same bytes can ask for. The numbers are in all.
_MAX_IFDS = 512
_MAX_ENTRIES = 4096  # in one IFD
_MAX_ALL_ENTRIES = 100_000
_MAX_NUMBERS = 1_000_000
_MAX_GPS_ENTRIES = 256
_MAX_POSITION_BYTES = 1024 * 1024
_MAX_ALL_TEXT = 4 * MAX_XMP_BYTES
# A copy of the EXIF can hold resources with a copy of its own: how deep that is followed,
# and how many copies are read in all.
_MAX_COPY_DEPTH = 4
_MAX_COPIES = 64
# Blocks of one directory tree that run past the end: a damaged file has one or two.
_MAX_CUT_OFF = 16


@dataclass(frozen=True)
class _Entry:
    tag: int
    kind: int
    count: int
    where: int  # of the value, from the start of the block
    size: int | None  # of the value; None for a type that is not known


def _blank_text(patches: Patches, at: int, held: bytes, blank=blank_xmp_position) -> None:
    """Collect in `patches` what takes the location out of the text `held`, found at
    `at`: XMP, unless `blank` says how to read it."""
    try:
        blanked = blank(held)
    except DoesNotParse:
        logger.warning("location not removed from a block that does not parse")
        return
    if blanked != held:
        patches.write(at, blanked)


@dataclass
class Budget:
    """What may still be read: one for all the small blocks of a file, however many."""

    entries: int = _MAX_ALL_ENTRIES
    numbers: int = _MAX_NUMBERS
    text: int = _MAX_ALL_TEXT
    copies: int = _MAX_COPIES  # of the EXIF
    depth: int = 0  # of the copy being read


class _Tiff:
    def __init__(self, patches: Patches, base: int, length: int, budget: Budget | None = None):
        self.patches, self.base, self.length = patches, base, length
        self.left = budget or Budget()
        head = self.read(0, 4)
        order = {b"II": "little", b"MM": "big"}.get(head[:2])
        if order is None:
            raise DoesNotParse
        self.order = order
        magic = self.number(head[2:4])
        if magic in _CLASSIC:
            # The bytes of: an entry count, an entry, a value or offset in an entry.
            self.count_size, self.entry_size, self.value_size = 2, 12, 4
            self.first = self.number(self.read(4, 4))
        elif magic == 43 and self.number(self.read(4, 2)) == 8:  # BigTIFF
            self.count_size, self.entry_size, self.value_size = 8, 20, 8
            self.first = self.number(self.read(8, 8))
        else:
            raise DoesNotParse

    def read(self, at: int, length: int) -> bytes:
        if at < 0 or at + length > self.length:
            raise DoesNotParse
        return self.patches.read(self.base + at, length)

    def number(self, data: bytes) -> int:
        return int.from_bytes(data, self.order)

    def directory(self, at: int, most: int = _MAX_ENTRIES) -> tuple[list[_Entry], int]:
        """The entries of the IFD at `at`, and where its entries end."""
        count = self.number(self.read(at, self.count_size))
        self.left.entries -= count
        if count > most or self.left.entries < 0:
            raise DoesNotParse
        start = at + self.count_size
        table = self.read(start, count * self.entry_size)
        entries = []
        for index in range(count):
            entry = table[index * self.entry_size : (index + 1) * self.entry_size]
            kind = self.number(entry[2:4])
            number = self.number(entry[4 : 4 + self.value_size])
            size = _TYPE_SIZES[kind] * number if kind in _TYPE_SIZES else None
            if size is not None and size <= self.value_size:
                where = start + index * self.entry_size + self.entry_size - self.value_size
            else:
                where = self.number(entry[-self.value_size :])
            entries.append(_Entry(self.number(entry[:2]), kind, number, where, size))
        return entries, start + count * self.entry_size

    def numbers(self, entry: _Entry) -> list[int]:
        """The whole numbers an entry holds."""
        self.left.numbers -= entry.count
        if entry.kind not in _WHOLE_NUMBERS or self.left.numbers < 0:
            raise DoesNotParse
        data = self.read(entry.where, entry.size)
        width = _TYPE_SIZES[entry.kind]
        return [self.number(data[at : at + width]) for at in range(0, len(data), width)]

    def blank_copy(self, data: bytes) -> bytes:
        return _blank_exif_copy(data, self.left)

    def text(self, where: int, size: int | None, blank) -> None:
        """A text that can't be read does not stop the rest of the file."""
        if size is None or size > min(MAX_XMP_BYTES, self.left.text):
            logger.warning("location not removed from a block too long to read")
            return
        self.left.text -= size
        held = self.read(where, size)
        _blank_text(self.patches, self.base + where, held, blank)

    def text_inside(self, where: int, kept: list[tuple[int, int]], blank) -> None:
        """A block at `where` that runs past the end: cleaned up to the end, or up to
        the next of `kept`, what the file holds besides it."""
        if any(start <= where < end for start, end in kept):
            logger.warning("location not removed from a block that lies over another value")
            return
        stop = min([self.length, *(start for start, _ in kept if start > where)])
        size = min(stop - where, MAX_XMP_BYTES, self.left.text)
        logger.warning("a block runs past the end: reading the part that is inside")
        self.text(where, size, partial(blank, cut_off=True))


def blank_tiff_position(
    patches: Patches, base: int, length: int, budget: Budget | None = None
) -> None:
    """Collect in `patches` what takes the location out of the TIFF block of `length`
    bytes at `base`. Raises `DoesNotParse`."""
    tiff = _Tiff(patches, base, length, budget)
    used = [(0, 8 if tiff.value_size == 4 else 16)]  # what must stay as it is
    queue, seen, positions = [tiff.first], set(), set()
    cut_off = {}  # (where, tag) -> how it is read, of each block that runs past the end
    while queue:
        at = queue.pop()
        if at == 0 or at in seen:
            continue
        seen.add(at)
        if len(seen) > _MAX_IFDS:
            raise DoesNotParse
        entries, end = tiff.directory(at)
        used.append((at, end))
        tags = {entry.tag: entry for entry in entries}
        for entry in entries:
            if entry.tag == _GPS_IFD:
                positions.update(tiff.numbers(entry))
            elif entry.tag in (_SUB_IFDS, _EXIF_IFD):
                queue.extend(tiff.numbers(entry))
            elif entry.tag == _PHOTOSHOP or entry.tag in _TEXTS:
                if entry.tag == _PHOTOSHOP:
                    blank = partial(blank_resource_places, blank_exif=tiff.blank_copy)
                else:
                    blank = _TEXTS[entry.tag]
                if entry.size is not None and entry.where + entry.size > tiff.length:
                    # Read below, and no claim on the bytes it names.
                    if entry.where < tiff.length:
                        cut_off[entry.where, entry.tag] = blank
                    else:
                        logger.warning("location not removed from a block that lies outside")
                    continue
                tiff.text(entry.where, entry.size, blank)
            if entry.size is not None and entry.size > tiff.value_size:
                used.append((entry.where, entry.where + entry.size))
        for offsets, lengths in _PICTURE_DATA:
            if offsets in tags and lengths in tags:
                starts, sizes = tiff.numbers(tags[offsets]), tiff.numbers(tags[lengths])
                used += [(start, start + size) for start, size in zip(starts, sizes) if size]
        # The next IFD of the chain; one that points outside the block is none.
        if end + tiff.value_size <= tiff.length:
            following = tiff.number(tiff.read(end, tiff.value_size))
            if following < tiff.length:
                queue.append(following)
    # Once all that the file holds is known, and before the positions are emptied, so
    # that what is written for them comes last.
    if cut_off:
        if len(cut_off) > _MAX_CUT_OFF:
            logger.warning("location not removed from blocks past %d that run out", _MAX_CUT_OFF)
        blocks = list(cut_off.items())[:_MAX_CUT_OFF]
        kept = used + [(at, at + tiff.count_size) for at in positions if at]
        for (where, _), blank in blocks:
            # Each one stops where another starts, so that none is written over another.
            others = [(at, at + 1) for (at, _), _ in blocks if at != where]
            tiff.text_inside(where, kept + others, blank)
    _blank_positions(tiff, positions, used)


def _blank_exif_copy(data: bytes, budget: Budget) -> bytes:
    """A copy of the EXIF with its location taken out; as it came when it does not parse,
    so that what stands next to it is still cleaned."""
    budget.copies -= 1
    if budget.copies < 0:
        if budget.copies == -1:
            logger.warning("location not removed from copies of the EXIF past %d", _MAX_COPIES)
        return data
    held = io.BytesIO(data)
    patches = Patches(held)
    budget.depth += 1
    try:
        if budget.depth > _MAX_COPY_DEPTH:
            raise DoesNotParse
        blank_tiff_position(patches, 0, patches.size, budget)
    except DoesNotParse:
        logger.warning("location not removed from a copy of the EXIF, it does not parse")
        return data
    finally:
        budget.depth -= 1
    patches.apply()
    return held.getvalue()


def blank_gps_block(patches: Patches, base: int, length: int, budget: Budget | None = None) -> None:
    """The same for a TIFF block whose first directory is the position itself, as a
    Canon CR3 file holds it. Raises `DoesNotParse`."""
    tiff = _Tiff(patches, base, length, budget)
    _blank_positions(tiff, {tiff.first}, [(0, 8 if tiff.value_size == 4 else 16)])


def _blank_positions(tiff: _Tiff, positions: set[int], used: list[tuple[int, int]]) -> None:
    """Empty the position directories at `positions`; `used` is what must stay."""
    blanked, emptied, held = [], [], 0
    if len(positions) > _MAX_IFDS:
        raise DoesNotParse
    for at in positions - {0}:
        entries, end = tiff.directory(at, _MAX_GPS_ENTRIES)
        if not entries or [entry.tag for entry in entries] == [0]:  # nothing but the version
            continue
        blanked.append((at, min(end + tiff.value_size, tiff.length)))
        for entry in entries:
            if entry.size is None:
                raise DoesNotParse
            if entry.size > tiff.value_size:
                held += entry.size
                if held > _MAX_POSITION_BYTES or entry.where + entry.size > tiff.length:
                    raise DoesNotParse
                blanked.append((entry.where, entry.where + entry.size))
        emptied.append(at)
    if _overlap(used, blanked):
        raise DoesNotParse
    for start, end in blanked:
        tiff.patches.fill(tiff.base + start, end - start)
    version = (
        (1).to_bytes(tiff.count_size, tiff.order)
        + (0).to_bytes(2, tiff.order)  # the tag of the version number
        + (1).to_bytes(2, tiff.order)  # bytes
        + (4).to_bytes(tiff.value_size, tiff.order)
        + bytes((2, 3, 0, 0)).ljust(tiff.value_size, b"\x00")
    )
    for at in emptied:
        tiff.patches.write(tiff.base + at, version)


# A JPEG segment that holds EXIF, XMP or Photoshop's resources: its marker, length and name.
_SEGMENT = re.compile(
    rb"\xff[\xe1\xed](..)"
    rb"(Exif\x00\x00|http://ns\.adobe\.com/x(?:ap/1\.0|mp/extension)/\x00|Photoshop 3\.0\x00)",
    re.DOTALL,
)
_SEGMENT_HEAD = 4 + 35  # the longest marker, length and name
_SCAN_AT_ONCE = 1024 * 1024
# A raw file carries a few previews.
_MAX_SEGMENTS = 64


def _segments(patches: Patches, first: int, last: int):
    """`(where its content starts, where it ends, its name, whether it runs past
    `last`)` of each such segment from `first` to `last`."""
    found = 0
    for start in range(first, last, _SCAN_AT_ONCE):
        chunk = patches.read(start, min(_SCAN_AT_ONCE + _SEGMENT_HEAD, last - start))
        for match in _SEGMENT.finditer(chunk):
            if match.start() >= _SCAN_AT_ONCE:  # the next round's
                break
            found += 1
            if found > _MAX_SEGMENTS:  # what was found so far is still cleaned
                logger.warning("location not removed from previews past %d segments", found - 1)
                return
            end = start + match.start() + 2 + int.from_bytes(match[1], "big")
            yield start + match.end(), min(end, last), match[2], end > last


# What comes before the content of a segment of Photoshop's resources: marker, length, name.
_RESOURCES_HEAD = 4 + len(b"Photoshop 3.0\x00")


def _blank_resources(
    patches: Patches, parts: list[tuple[int, int]], budget: Budget, cut_off: bool
) -> None:
    """Photoshop's resources of one picture: a long block is cut into segments that
    follow each other, and is read joined."""
    held = b"".join(patches.read(start, end - start) for start, end in parts)
    try:
        blank_exif = partial(_blank_exif_copy, budget=budget)
        blanked = blank_resource_places(held, blank_exif, cut_off=cut_off)
    except DoesNotParse:
        logger.warning("location not removed from a block that does not parse")
        return
    at = 0
    for start, end in parts:
        part = blanked[at : at + end - start]
        if part != held[at : at + end - start]:
            patches.write(start, part)
        at += end - start


def blank_previews(patches: Patches, first: int = 0, last: int | None = None) -> None:
    """Take the location out of the JPEG pictures from `first` to `last`, by default
    the whole file."""
    budget = Budget()  # one for them all
    resources: list[list[tuple[int, int]]] = []  # the segments of each block
    others: list[tuple[int, int, bytes, bool]] = []
    stopped = set()  # the ends of the segments that run past `last`
    found = _segments(patches, first, patches.size if last is None else last)
    for content, end, name, past in found:
        if end <= content:
            continue
        if not name.startswith(b"Photoshop"):
            others.append((content, end, name, past))
            continue
        if past:
            stopped.add(end)
        if resources and content == resources[-1][-1][1] + _RESOURCES_HEAD:
            resources[-1].append((content, end))
        else:
            resources.append([(content, end)])
    # The resources first: a changed block is written back whole, and what is collected
    # for a picture inside it must come after.
    for parts in resources:
        _blank_resources(patches, parts, budget, parts[-1][1] in stopped)
    for content, end, name, past in others:
        if name.startswith(b"Exif"):
            try:
                blank_tiff_position(patches, content, end - content, budget)
            except DoesNotParse:  # the rest of the file is still cleaned
                logger.warning("location not removed from a preview inside, it does not parse")
        else:
            blank = partial(blank_xmp_position, cut_off=past)
            _blank_text(patches, content, patches.read(content, end - content), blank)


def is_tiff(head: bytes) -> bool:
    """True when `head` is the start of a file laid out as TIFF."""
    return head.startswith(_STARTS)


def blank_tiff_location(file) -> bool:
    """Take the location out of the TIFF or raw file in `file`, in place. True when
    anything was written. Raises `DoesNotParse`, with the file untouched."""
    patches = Patches(file)
    blank_tiff_position(patches, 0, patches.size)
    blank_previews(patches)
    return patches.apply()
