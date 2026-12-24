"""A text block of a TIFF or raw file that runs past the end of the file: the part that is inside
the file is cleaned of the location (MIP-3683).

Every file here is made up: the block is the last thing in the file, and its entry says it is
longer than the bytes that are there.
"""

import struct

from origin.views.utils.image_sanitize import strip_image_metadata
from origin.views.utils.location_xmp import MAX_XMP_BYTES

from .test_raw_location import (
    _ASCII,
    _BYTE,
    _DATE,
    _DEGREES,
    _LONG,
    _MODEL,
    _PREVIEW_LOGGER,
    _UNDEFINED,
    _XMP,
    Tiff,
    _Case,
    _file,
    _gps_of_block,
    _read,
    position,
)

_TITLE = b"<dc:title>KeepTitle</dc:title>"
_XMP_TAG, _IPTC_TAG, _PHOTOSHOP_TAG = 0x02BC, 0x83BB, 0x8649
_MORE = 1000  # bytes the entry claims beyond the end of the file


def cut_off(tag: int, block: bytes, *, more: int = _MORE, extra: tuple = ()) -> bytes:
    """A TIFF with a position, whose `tag` entry names `block` at the very end of the file
    and says it is `more` bytes longer."""
    tiff = Tiff()
    first = tiff.ifd((tag, _UNDEFINED, b"x" * 8), (0x8825, _LONG, [position(tiff)]), *extra)
    at = len(tiff.data)
    tiff.data += block
    # The entry's count and offset: the entries are sorted by tag.
    tags = sorted([tag, 0x8825, *(entry[0] for entry in extra)])
    field = first + 2 + 12 * tags.index(tag) + 4
    tiff.data[field : field + 8] = struct.pack("<II", len(block) + more, at)
    return tiff.done(first)


def dataset(number: int, value: bytes, *, claimed: int | None = None) -> bytes:
    size = len(value) if claimed is None else claimed
    return b"\x1c\x02" + bytes((number,)) + struct.pack(">H", size) + value


def resource(number: int, held: bytes, *, claimed: int | None = None) -> bytes:
    size = len(held) if claimed is None else claimed
    pad = b"" if claimed is not None else bytes(len(held) % 2)
    return b"8BIM" + struct.pack(">H", number) + b"\x00\x00" + struct.pack(">I", size) + held + pad


class BlockPastTheEndTests(_Case):
    def _cleaned(self, data: bytes, *gone: bytes, kept: tuple = ()) -> bytes:
        f = _file(data)
        with self.assertLogs(_PREVIEW_LOGGER, level="WARNING"):
            self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertEqual(len(out), len(data))
        for secret in (struct.pack("<6I", *_DEGREES), _DATE, *gone):
            self.assertNotIn(secret, out)
        for held in kept:
            self.assertIn(held, out)
        return out

    def test_xmp_that_stops_between_elements(self):
        block = (
            b'<x:xmpmeta><rdf:Description exif:GPSLatitude="35,41.37N">'
            + _TITLE
            + b"<photoshop:City>Shinjuku</photoshop:City>"
        )
        self._cleaned(cut_off(_XMP_TAG, block), b"35,41.37N", b"Shinjuku", kept=(_TITLE,))

    def test_xmp_that_stops_inside_a_value(self):
        for name, tail, gone in (
            ("in an element", b"<photoshop:City>Shinju", b"Shinju"),
            ("in CDATA", b"<photoshop:City><![CDATA[Shinju", b"Shinju"),
            ("in an attribute", b'<rdf:li exif:GPSLatitude="35,41.', b"35,41."),
            ("after a whole attribute", b'<rdf:li photoshop:City="Shinjuku" a', b"Shinjuku"),
            ("with no value closed", b"<rdf:li photoshop:City='Shinju", b"Shinju"),
        ):
            with self.subTest(name):
                block = b"<x:xmpmeta>" + _TITLE + tail
                self._cleaned(cut_off(_XMP_TAG, block), gone, kept=(_TITLE,))

    def test_iptc_with_a_value_that_stops_short(self):
        block = (
            dataset(5, b"KeepName") + dataset(90, b"Shinjuku") + dataset(95, b"Toky", claimed=40)
        )
        out = self._cleaned(cut_off(_IPTC_TAG, block), b"Shinjuku", b"Toky", kept=(b"KeepName",))
        self.assertIn(dataset(95, b"    ", claimed=40), out)

    def test_iptc_that_stops_in_a_header(self):
        for short in (1, 3, 4):
            with self.subTest(short):
                block = dataset(90, b"Shinjuku") + dataset(95, b"")[:short]
                self._cleaned(cut_off(_IPTC_TAG, block), b"Shinjuku")

    def test_iptc_with_a_long_length_far_past_the_end(self):
        # A length of four bytes that claims gigabytes: only what is there is written over.
        block = b"\x1c\x02\x5a\x80\x04\xff\xff\xff\xf0" + b"Shinjuku"
        self._cleaned(cut_off(_IPTC_TAG, block), b"Shinjuku")

    def test_resources_whose_last_one_stops_short(self):
        iptc = resource(0x0404, dataset(90, b"Shinjuku"))
        for name, last, gone in (
            ("XMP", resource(0x0424, b"<photoshop:State>Toky", claimed=400), b"Toky"),
            ("IPTC", resource(0x0404, dataset(95, b"Toky", claimed=40), claimed=400), b"Toky"),
            ("in its head", resource(0x0424, b"")[:9], b"Toky"),
            ("in its sign", b"8B", b"Toky"),
        ):
            with self.subTest(name):
                self._cleaned(cut_off(_PHOTOSHOP_TAG, iptc + last), b"Shinjuku", gone)

    def test_a_copy_of_the_exif_that_is_all_there_in_a_block_that_stops_short(self):
        copy = Tiff()
        inner = copy.done(copy.ifd((0x8825, _LONG, [position(copy)])))
        block = resource(0x0422, inner, claimed=len(inner) + 40)
        self._cleaned(cut_off(_PHOTOSHOP_TAG, block))

    def test_a_block_over_the_rest_of_the_file_stops_at_what_else_is_there(self):
        # The entry names a block that opens a place and says it runs past the end, and
        # other things of the file come after it: they stay as they are.
        block = b"<x:xmpmeta><photoshop:City>Shinjuku"
        tiff = Tiff()
        at = tiff.put(block)
        first = tiff.ifd(
            (0x0110, _ASCII, _MODEL), (_XMP_TAG, _BYTE, b"x" * 8), (0x8825, _LONG, [position(tiff)])
        )
        # The count and offset of the second entry.
        field = first + 2 + 12 + 4
        tiff.data[field : field + 8] = struct.pack("<II", 100_000, at)
        data = tiff.done(first)
        out = self._cleaned(data, b"Shinjuku", kept=(_MODEL,))
        directory = slice(first, first + 2 + 3 * 12 + 4)
        self.assertEqual(out[directory], data[directory])
        self.assertEqual(_gps_of_block(out), [0x0110, _XMP_TAG, 0x8825])

    def test_a_block_that_starts_inside_another_value_is_left(self):
        tiff = Tiff()
        first = tiff.ifd(
            (_XMP_TAG, _BYTE, _XMP),
            (_PHOTOSHOP_TAG, _UNDEFINED, b"x" * 8),
            (0x8825, _LONG, [position(tiff)]),
        )
        data = bytearray(tiff.done(first))
        at = data.index(b"<x:xmpmeta") + 20
        data[first + 2 + 12 + 4 : first + 2 + 12 + 12] = struct.pack("<II", 100_000, at)
        self._cleaned(bytes(data), b"35,41.37N", b"139,41.50E")

    def test_two_blocks_that_run_past_the_end_keep_each_others_cleaning(self):
        # The IPTC starts before the XMP, so up to the end it lies over it.
        iptc = dataset(90, b"Shinjuku")
        tiff = Tiff()
        first = tiff.ifd(
            (_XMP_TAG, _UNDEFINED, b"x" * 8),
            (_IPTC_TAG, _UNDEFINED, b"x" * 8),
            (0x8825, _LONG, [position(tiff)]),
        )
        at = len(tiff.data)
        tiff.data += iptc + b'<rdf:li photoshop:City="Shibuya">'
        for index, where in enumerate((at + len(iptc), at)):
            field = first + 2 + 12 * index + 4
            tiff.data[field : field + 8] = struct.pack("<II", 100_000, where)
        self._cleaned(tiff.done(first), b"Shinjuku", b"Shibuya")

    def test_much_data_after_a_block_that_runs_past_the_end(self):
        block = b'<rdf:li photoshop:City="Shinjuku">' + bytes(MAX_XMP_BYTES)
        self._cleaned(cut_off(_XMP_TAG, block), b"Shinjuku")

    def test_entries_that_point_outside_take_no_place_of_a_block(self):
        tiff = Tiff()
        outside = [(_XMP_TAG, _UNDEFINED, b"x" * 8)] * 20
        first = tiff.ifd(
            *outside, (_IPTC_TAG, _UNDEFINED, b"x" * 8), (0x8825, _LONG, [position(tiff)])
        )
        at = len(tiff.data)
        tiff.data += dataset(90, b"Shinjuku")
        for index in range(20):
            field = first + 2 + 12 * index + 4
            tiff.data[field : field + 8] = struct.pack("<II", 100, 1_000_000 + index)
        field = first + 2 + 12 * 20 + 4
        tiff.data[field : field + 8] = struct.pack("<II", 100_000, at)
        self._cleaned(tiff.done(first), b"Shinjuku")

    def test_nothing_else_changes(self):
        block = b"<x:xmpmeta>" + _TITLE + b"<photoshop:City>Shinjuku"
        data = cut_off(_XMP_TAG, block)
        out = self._cleaned(data, b"Shinjuku")
        at = data.index(b"Shinjuku")
        self.assertEqual(out[at - len(block) + 8 : at], data[at - len(block) + 8 : at])
        self.assertEqual(out[at : at + 8], b" " * 8)

    def test_a_preview_segment_that_runs_past_the_end(self):
        xmp_head = b"http://ns.adobe.com/xap/1.0/\x00"
        resources_head = b"Photoshop 3.0\x00"
        for name, marker, head, block, gone in (
            ("XMP", b"\xff\xe1", xmp_head, b'<rdf:li photoshop:City="Shinju', b"Shinju"),
            ("resources", b"\xff\xed", resources_head, None, b"Shinjuku"),
        ):
            with self.subTest(name):
                if block is None:
                    held = dataset(90, b"Shinjuku") + dataset(95, b"Toky", claimed=40)
                    block = resource(0x0404, held, claimed=400)
                tiff = Tiff()
                first = tiff.ifd((0x8825, _LONG, [position(tiff)]))
                segment = head + block
                tiff.data += marker + struct.pack(">H", len(segment) + _MORE) + segment
                data = tiff.done(first)
                f = _file(data)
                self.assertTrue(strip_image_metadata(f))
                out = _read(f)
                self.assertEqual(len(out), len(data))
                self.assertNotIn(gone, out)
