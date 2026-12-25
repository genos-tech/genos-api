"""How many boxes are read of one HEIC or AVIF (MIP-3889).

Every file here is made up.
"""

import struct
import tracemalloc

from django.test import SimpleTestCase
from PIL import Image

from origin.views.utils.heif_rebuild import coded_pixels, one_of_each, rebuild_still
from origin.views.utils.image_heif import blank_heif_metadata

from .test_image_metadata_frames import _save
from .test_image_metadata_heic import _box, _heic

_META = _box(b"meta", bytes(4) + _box(b"free", b"") * 60_000)
_PROPERTIES = _box(
    b"ipma",
    bytes(4) + struct.pack(">I", 250) + (struct.pack(">HB", 1, 250) + bytes((1,)) * 250) * 250,
)


def _with_meta_before(data: bytes, *boxes: bytes) -> bytes:
    """`data` with more `meta` boxes in front of its own: the last one is the one read."""
    end = int.from_bytes(data[:4], "big")
    return data[:end] + b"".join(boxes) + data[end:]


class FileLimitTests(SimpleTestCase):
    def test_boxes_are_counted_over_the_whole_file(self):
        plain = _heic(b"hvc1")
        for label, data in (
            ("several meta boxes", _with_meta_before(plain, _META, _META)),
            ("several property lists", _heic(b"hvc1", extra=_box(b"iprp", _PROPERTIES * 2))),
        ):
            with self.subTest(label):
                self.assertIsNone(rebuild_still(data))
                self.assertIsNone(blank_heif_metadata(data))
                self.assertIsNone(coded_pixels(data))
                self.assertEqual(one_of_each(data, "HEIF"), data)

    def test_a_file_within_the_count_is_read(self):
        data = _save(Image.new("RGB", (64, 64)), "HEIF") + _box(b"free", b"") * 60_000
        self.assertIsNotNone(rebuild_still(data))
        self.assertIsNotNone(blank_heif_metadata(data))
        self.assertIsNotNone(coded_pixels(data))

    def test_the_memory_taken_does_not_grow_with_the_boxes(self):
        data = _with_meta_before(_heic(b"hvc1"), *(_META,) * 8)
        for read in (lambda: one_of_each(data, "HEIF"), lambda: rebuild_still(data)):
            tracemalloc.start()
            try:
                read()
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertLess(peak, 4 * len(data))
