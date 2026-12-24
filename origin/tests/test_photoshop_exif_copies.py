"""The position is taken out of the copies of the EXIF in Photoshop's resources (MIP-3700).

Image resources 0x0422 and 0x0423 hold a TIFF block of their own, with a position
directory like the main one. Every file here is made up.
"""

import struct

from origin.views.utils.image_sanitize import strip_image_metadata

from .test_place_names import iptc, jpeg_with_resources, resource
from .test_raw_location import (
    _ASCII,
    _BYTE,
    _DEGREES,
    _LONG,
    _MODEL,
    _PREVIEW_LOGGER,
    Tiff,
    _Case,
    _file,
    _gps_of,
    _read,
    jpeg_preview,
    raf_file,
    raw_file,
)

_COPIES = (0x0422, 0x0423)


def holding(held: bytes, order: str = "<") -> bytes:
    """A TIFF with no position of its own whose Photoshop resources are `held`."""
    tiff = Tiff(order)
    first = tiff.ifd((0x0110, _ASCII, _MODEL), (0x8649, _BYTE, held))
    return tiff.done(first)


class ExifCopyTests(_Case):
    def _clean(self, block: bytes, order: str = "<") -> bytes:
        """The block with its position out, as a file of its own would be."""
        return self._strip(block, order)

    def test_each_copy_in_a_tiff_loses_its_position_and_nothing_else(self):
        for number in _COPIES:
            for order in "<>":
                with self.subTest((hex(number), order)):
                    copy = raw_file(order)
                    held = resource(0x03ED, b"KeepResolution00") + resource(number, copy)
                    data = holding(held, order)
                    out = self._strip(data, order)
                    self.assertEqual(out, data.replace(copy, self._clean(copy, order)))
                    self.assertFalse(strip_image_metadata(_file(out)))

    def test_a_copy_in_a_preview_of_a_raw_file(self):
        copy = raw_file()
        preview = jpeg_with_resources(resource(_COPIES[0], copy))
        tiff = Tiff()
        at = tiff.put(preview)
        first = tiff.ifd((0x0201, _LONG, [at]), (0x0202, _LONG, [len(preview)]))
        for name, data in (("a.tif", tiff.done(first)), ("a.raf", raf_file(preview))):
            with self.subTest(name):
                f = _file(data, name)
                self.assertTrue(strip_image_metadata(f))
                out = _read(f)
                self.assertEqual(len(out), len(data))
                self.assertNotIn(struct.pack("<6I", *_DEGREES), out)
                self.assertIn(self._clean(copy), out)

    def test_a_picture_inside_a_copy_stays_clean(self):
        inner = jpeg_preview()
        preview = jpeg_with_resources(resource(_COPIES[0], raw_file(preview=inner)))
        data = raf_file(preview)
        f = _file(data, "a.raf")
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertNotIn(struct.pack("<6I", *_DEGREES), out)
        at = data.index(inner)
        self.assertLessEqual(set(_gps_of(out[at : at + len(inner)])), {0})

    def test_a_copy_that_does_not_parse_is_left_and_the_rest_is_cleaned(self):
        broken = b"not a TIFF block"
        copy = raw_file()
        data = holding(
            resource(_COPIES[0], broken) + resource(0x0404, iptc()) + resource(_COPIES[1], copy)
        )
        f = _file(data)
        with self.assertLogs(_PREVIEW_LOGGER, level="WARNING"):
            self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertIn(broken, out)
        self.assertNotIn(b"PlaceCity", out)
        self.assertNotIn(struct.pack("<6I", *_DEGREES), out)

    def test_a_file_full_of_copies_is_read_only_so_far(self):
        data = holding(resource(_COPIES[0], b"no") * 5000)
        with self.assertLogs(_PREVIEW_LOGGER, level="WARNING") as logs:
            strip_image_metadata(_file(data))
        self.assertLess(len(logs.output), 100)

    def test_copies_inside_copies_are_followed_only_so_far(self):
        held = raw_file()
        for _ in range(400):
            held = holding(resource(_COPIES[0], held))
        f = _file(held)
        with self.assertLogs(_PREVIEW_LOGGER, level="WARNING"):
            strip_image_metadata(f)
        self.assertEqual(len(_read(f)), len(held))

    def test_a_copy_inside_a_copy_is_cleaned(self):
        data = holding(resource(_COPIES[0], holding(resource(_COPIES[1], raw_file()))))
        self.assertNotIn(struct.pack("<6I", *_DEGREES), self._strip(data))
