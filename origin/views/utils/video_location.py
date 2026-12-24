"""Take the place a video was filmed out of it, where it is.

MP4, MOV and animated AVIF files are made of boxes, and the place is written in:

- `©xyz` and `loci` boxes in a user data box (`udta`), of the movie or of a track,
- items of a `meta` box: Apple's location keys, `©xyz`, or a free-form item named for it,
- XMP (`XMP_`, or a `uuid` box) and the XML block some cameras write (`xml `),
- in an animated AVIF, the EXIF and XMP items of its still picture,
- in Canon's own box of a CR3 raw file or video, the position directory (`CMT4`) and
  the first directory of the picture (`CMT1`); a CR3's JPEG previews are cleaned too.

A box or item that holds only a position becomes a `free` box of zeros; a position among
other text or EXIF values is written over with spaces or zeros. The file keeps its length, no offset moves and nothing
else changes. Only box headers and these blocks are read, so the memory used does not
follow the size of the video.
"""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Iterator

from origin.views.utils.image_heif import _METADATA_ITEMS, _item_places, _item_types
from origin.views.utils.in_place import DoesNotParse, Patches
from origin.views.utils.location_tiff import (
    Budget,
    blank_gps_block,
    blank_previews,
    blank_tiff_position,
)
from origin.views.utils.location_xmp import MAX_XMP_BYTES, blank_xmp_position

logger = logging.getLogger(__name__)

_XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")
_CANON_UUID = bytes.fromhex("85c0b687820f11e08111f4ce462b6a48")
# The boxes in Canon's that can hold a location, each a TIFF block, and how it is read.
_CANON_BLOCKS = {b"CMT1": blank_tiff_position, b"CMT4": blank_gps_block}
# A camera writes one of each.
_MAX_CANON_BLOCKS = 8
# What a file made of boxes can start with: QuickTime files need no `ftyp`.
_FIRST_BOXES = frozenset((b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"))
_POSITION_BOXES = frozenset((b"\xa9xyz", b"loci"))
_LOCATION_NAME = re.compile(rb"location|gps", re.IGNORECASE)
# A file in small fragments has thousands of boxes.
_MAX_BOXES = 200_000
# The most of one table or block that is read (and of all the picture items in a file),
# and of all the text in a file.
_MAX_BLOCK = 4 * 1024 * 1024
_MAX_TEXT = 4 * MAX_XMP_BYTES


def is_boxed(head: bytes) -> bool:
    """True when `head` can be the start of a file made of boxes."""
    # Without `ftyp`, the size before the type has to be one: text starts higher.
    return head[4:8] == b"ftyp" or (head[4:8] in _FIRST_BOXES and head[0] < 0x08)


class _Walk:
    def __init__(self, patches: Patches):
        self.patches = patches
        self.boxes = 0
        self.text_left = _MAX_TEXT
        self.items_left = _MAX_BLOCK
        self.canon_blocks_left = _MAX_CANON_BLOCKS
        self.tiff_budget = Budget()  # for all the TIFF blocks inside

    def children(self, pos: int, end: int, top: bool = False) -> Iterator[tuple]:
        """`(type, start, start of the content, end)` of each box from `pos` to `end`."""
        while pos + 8 <= end:
            self.boxes += 1
            if self.boxes > _MAX_BOXES:
                raise DoesNotParse
            head = self.patches.read(pos, 8)
            size, kind, content = int.from_bytes(head[:4], "big"), head[4:], pos + 8
            if size == 1:  # the size follows the type
                size = int.from_bytes(self.patches.read(content, 8), "big")
                content += 8
            elif size == 0:
                # The zero that ends a list in QuickTime, or "to the end".
                if not top and not any(self.patches.read(pos, min(end - pos, 4096))):
                    return
                size = end - pos
            if size < content - pos or pos + size > end:
                # After the last box of a file there can be anything.
                if top and kind not in (b"moov", b"meta", b"udta"):
                    return
                raise DoesNotParse
            yield kind, pos, content, pos + size
            pos += size

    def block(self, content: int, end: int) -> bytes:
        if end - content > _MAX_BLOCK:
            raise DoesNotParse
        return self.patches.read(content, end - content)

    def free(self, start: int, content: int, end: int) -> None:
        self.patches.write(start + 4, b"free")
        self.patches.fill(content, end - content)

    def text(self, content: int, end: int) -> None:
        """XMP or XML. A block that can't be read does not stop the rest of the file."""
        size = end - content
        if size > MAX_XMP_BYTES or size > self.text_left:
            logger.warning("location not removed from a block too long to read")
            return
        self.text_left -= size
        held = self.patches.read(content, size)
        try:
            blanked = blank_xmp_position(held)
        except DoesNotParse:
            logger.warning("location not removed from a block that does not parse")
            return
        if blanked != held:
            self.patches.write(content, blanked)

    def file(self) -> None:
        movie = False
        for kind, _, content, end in self.children(0, self.patches.size, top=True):
            if kind == b"moov":
                movie = True
                self.movie(content, end)
            elif kind == b"moof":
                self.fragment(content, end)
            else:
                self.beside(kind, content, end)
        if not movie:
            raise DoesNotParse

    def movie(self, content: int, end: int) -> None:
        for kind, _, start, stop in self.children(content, end):
            if kind == b"cmov":  # a compressed movie header can't be read
                raise DoesNotParse
            if kind == b"trak":
                for inner, _, where, finish in self.children(start, stop):
                    self.beside(inner, where, finish)
            else:
                self.beside(kind, start, stop)

    def fragment(self, content: int, end: int) -> None:
        for kind, _, start, stop in self.children(content, end):
            if kind == b"traf":
                for inner, _, where, finish in self.children(start, stop):
                    self.beside(inner, where, finish)
            else:
                self.beside(kind, start, stop)

    def beside(self, kind: bytes, content: int, end: int) -> None:
        """A box that describes the file, the movie or a track."""
        if kind == b"udta":
            self.user_data(content, end)
        elif kind == b"meta":
            self.meta(content, end)
        elif kind == b"uuid":
            self.own_box(content, end)

    def own_box(self, content: int, end: int) -> None:
        if end - content < 16:
            return
        owner = self.patches.read(content, 16)
        if owner == _XMP_UUID:
            self.text(content + 16, end)
        elif owner == _CANON_UUID:
            self.canon_box(content + 16, end)

    def readable_children(self, content: int, end: int) -> Iterator[tuple]:
        """The boxes of `children` up to the first that can't be read, which does not
        stop the rest of the file."""
        try:
            yield from self.children(content, end)
        except DoesNotParse:
            logger.warning("location not removed from a block that does not parse")

    def canon_box(self, content: int, end: int) -> None:
        for kind, _, start, stop in self.readable_children(content, end):
            blank = _CANON_BLOCKS.get(kind)
            if blank is None:
                continue
            self.canon_blocks_left -= 1
            if self.canon_blocks_left < 0:
                raise DoesNotParse
            try:
                blank(self.patches, start, stop - start, self.tiff_budget)
            except DoesNotParse:  # the rest of the file is still cleaned
                logger.warning("location not removed from a block that does not parse")

    def user_data(self, content: int, end: int) -> None:
        for kind, start, where, finish in self.children(content, end):
            if kind in _POSITION_BOXES:
                self.free(start, where, finish)
            elif kind == b"XMP_":
                self.text(where, finish)
            elif kind == b"meta":
                self.meta(where, finish)
            elif kind == b"uuid":
                self.own_box(where, finish)

    def meta(self, content: int, end: int) -> None:
        if end - content < 8:
            return
        # A `meta` box starts with a version of zero, except in QuickTime, where its
        # first box follows at once.
        if not any(self.patches.read(content, 4)):
            content += 4
        keys: set[int] = set()
        lists: list[tuple[int, int]] = []
        tables: dict[bytes, tuple[int, int]] = {}
        for kind, _, start, stop in self.children(content, end):
            if kind == b"keys":
                keys = self.location_keys(start, stop)
            elif kind == b"ilst":
                lists.append((start, stop))
            elif kind == b"xml " and stop - start >= 4:  # after version and flags
                self.text(start + 4, stop)
            elif kind in (b"iinf", b"iloc", b"idat"):
                tables[kind] = (start, stop)
        for start, stop in lists:
            self.item_list(start, stop, keys)
        if b"iinf" in tables and b"iloc" in tables:
            self.picture_items(tables)

    def location_keys(self, content: int, end: int) -> set[int]:
        """The `keys` box: the numbers, from 1, of the keys named for a location."""
        data = self.block(content, end)
        count, pos, found = int.from_bytes(data[4:8], "big"), 8, set()
        if count > _MAX_BOXES:
            raise DoesNotParse
        for number in range(1, count + 1):
            size = int.from_bytes(data[pos : pos + 4], "big")
            if size < 8 or pos + size > len(data):
                raise DoesNotParse
            if _LOCATION_NAME.search(data, pos + 8, pos + size):
                found.add(number)
            pos += size
        return found

    def item_list(self, content: int, end: int, keys: set[int]) -> None:
        """A location item becomes a `free` box: an emptied value reads as 0, 0."""
        for kind, start, where, finish in self.children(content, end):
            if (
                kind in _POSITION_BOXES
                or int.from_bytes(kind, "big") in keys
                or (kind == b"----" and self.named_for_location(where, finish))
            ):
                self.free(start, where, finish)

    def named_for_location(self, content: int, end: int) -> bool:
        """A free-form item carries its name in a box of its own."""
        return any(
            kind == b"name" and _LOCATION_NAME.search(self.block(start, stop), 4)
            for kind, _, start, stop in self.children(content, end)
        )

    def picture_items(self, tables: dict[bytes, tuple[int, int]]) -> None:
        """The EXIF and XMP items of a still picture."""
        iinf, iloc = self.block(*tables[b"iinf"]), self.block(*tables[b"iloc"])
        idat = tables[b"idat"][0] if b"idat" in tables else None
        places = _item_places(iloc, 0, idat)
        for item, kind in _item_types(iinf, 0, len(iinf)).items():
            if kind not in _METADATA_ITEMS:
                continue
            ranges = places.get(item, [])
            if not ranges:
                if item in places:  # there, but not where it can be written over
                    raise DoesNotParse
                continue
            self.items_left -= sum(stop - start for start, stop in ranges)
            if self.items_left < 0:  # items can point at the same bytes
                raise DoesNotParse
            held = b"".join(self.patches.read(start, stop - start) for start, stop in ranges)
            try:
                new = _without_position(kind, held, self.tiff_budget)
            except DoesNotParse:  # the rest of the file is still cleaned
                logger.warning("location not removed from a block that does not parse")
                continue
            at = 0
            for start, stop in ranges:
                part = new[at : at + stop - start]
                if part != held[at : at + stop - start]:
                    self.patches.write(start, part)
                at += stop - start


def _without_position(kind: bytes, held: bytes, budget: Budget) -> bytes:
    """What a metadata item holds afterwards, as long as before."""
    if kind != b"Exif":
        return blank_xmp_position(held)
    # Four bytes say how far after them the TIFF block starts.
    start = 4 + int.from_bytes(held[:4], "big")
    block = io.BytesIO(held[start:])
    patches = Patches(block)
    blank_tiff_position(patches, 0, patches.size, budget)
    patches.apply()
    return held[:start] + block.getvalue()


def has_movie(file) -> bool:
    """True when the file has a movie box: it moves."""
    walk = _Walk(Patches(file))
    try:
        boxes = walk.children(0, walk.patches.size, top=True)
        return any(kind == b"moov" for kind, _, _, _ in boxes)
    except DoesNotParse:
        return False


def blank_video_location(file) -> bool:
    """Take the location out of the video or CR3 file in `file`, in place. True when
    anything was written. Raises `DoesNotParse`, with the file untouched."""
    patches = Patches(file)
    _Walk(patches).file()
    if patches.size >= 12 and patches.read(4, 8) == b"ftypcrx ":
        blank_previews(patches)
    return patches.apply()
