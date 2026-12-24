"""Take the position out of a TIFF structure where it is.

A TIFF block is what a picture's EXIF is written in. The position sits in a
directory of its own (the GPS IFD), and can also be written in an XMP text. The values
of the GPS directory are zeroed and the directory is left holding its version number
alone; the position in the XMP is written over with spaces. Nothing moves, and no other
byte changes.

The block does not parse, and is left as it is, when something to be written over is
also part of another value or of the picture data.
"""

from __future__ import annotations

from dataclasses import dataclass

from origin.views.utils.image_heif import _overlap
from origin.views.utils.in_place import DoesNotParse, Patches
from origin.views.utils.location_xmp import MAX_XMP_BYTES, blank_xmp_position

# Bytes of one value of each TIFF type.
_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}
_TYPE_SIZES |= {13: 4, 16: 8, 17: 8, 18: 8}
# The types an offset or a length is written as.
_WHOLE_NUMBERS = frozenset((3, 4, 13, 16, 18))

_SUB_IFDS = 0x014A
_XMP = 0x02BC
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
_MAX_ALL_XMP = 4 * MAX_XMP_BYTES


@dataclass(frozen=True)
class _Entry:
    tag: int
    kind: int
    count: int
    where: int  # of the value, from the start of the block
    size: int | None  # of the value; None for a type that is not known


class _Tiff:
    def __init__(self, patches: Patches, base: int, length: int):
        self.patches, self.base, self.length = patches, base, length
        self.entries_left, self.numbers_left = _MAX_ALL_ENTRIES, _MAX_NUMBERS
        self.xmp_left = _MAX_ALL_XMP
        head = self.read(0, 4)
        order = {b"II": "little", b"MM": "big"}.get(head[:2])
        if order is None:
            raise DoesNotParse
        self.order = order
        magic = self.number(head[2:4])
        if magic == 42:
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
        self.entries_left -= count
        if count > most or self.entries_left < 0:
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
        self.numbers_left -= entry.count
        if entry.kind not in _WHOLE_NUMBERS or self.numbers_left < 0:
            raise DoesNotParse
        data = self.read(entry.where, entry.size)
        width = _TYPE_SIZES[entry.kind]
        return [self.number(data[at : at + width]) for at in range(0, len(data), width)]

    def xmp(self, entry: _Entry) -> None:
        if entry.size is None or entry.size > MAX_XMP_BYTES:
            raise DoesNotParse
        self.xmp_left -= entry.size
        if self.xmp_left < 0:
            raise DoesNotParse
        held = self.read(entry.where, entry.size)
        blanked = blank_xmp_position(held)
        if blanked != held:
            self.patches.write(self.base + entry.where, blanked)


def blank_tiff_position(patches: Patches, base: int, length: int) -> None:
    """Collect in `patches` what takes the position out of the TIFF block of `length`
    bytes at `base`. Raises `DoesNotParse`."""
    tiff = _Tiff(patches, base, length)
    used = [(0, 8 if tiff.value_size == 4 else 16)]  # what must stay as it is
    queue, seen, positions = [tiff.first], set(), set()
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
            elif entry.tag == _XMP:
                tiff.xmp(entry)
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
        patches.fill(base + start, end - start)
    version = (
        (1).to_bytes(tiff.count_size, tiff.order)
        + (0).to_bytes(2, tiff.order)  # the tag of the version number
        + (1).to_bytes(2, tiff.order)  # bytes
        + (4).to_bytes(tiff.value_size, tiff.order)
        + bytes((2, 3, 0, 0)).ljust(tiff.value_size, b"\x00")
    )
    for at in emptied:
        patches.write(base + at, version)
