"""How many parts (segments of a JPEG, chunks of a PNG or WebP) a picture may have and
still be opened in the server (MIP-3889).

Every picture here is made up.
"""

import io
import os
import shutil
import struct
import tempfile
import zlib
from unittest import mock

from django.test import SimpleTestCase
from PIL import Image

from origin.services import small_pictures
from origin.views.utils import picture_parts
from origin.views.utils.image_sanitize import strip_image_metadata

from .test_image_metadata_frames import _file, _read, _save

_MANY = picture_parts.MOST_PARTS + 1


def _flat(fmt: str, size=(1200, 600), **options) -> bytes:
    return _save(Image.new("RGB", size, (200, 30, 30)), fmt, **options)


def _segment(marker: int, payload: bytes = b"") -> bytes:
    return bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload


def _jpeg(parts: bytes, size=(1200, 600), **options) -> bytes:
    data = _flat("JPEG", size, **options)
    return data[:2] + parts + data[2:]


def _chunk(kind: bytes, payload: bytes = b"") -> bytes:
    crc = zlib.crc32(kind + payload)
    return len(payload).to_bytes(4, "big") + kind + payload + crc.to_bytes(4, "big")


def _png(parts: bytes) -> bytes:
    data = _flat("PNG")
    return data[:33] + parts + data[33:]  # after IHDR


def _webp(extra: int) -> bytes:
    data = _flat("WEBP")
    canvas = (1199).to_bytes(3, "little") + (599).to_bytes(3, "little")
    body = b"VP8X" + struct.pack("<I", 10) + bytes(4) + canvas + data[12:]
    body += b"abcd\0\0\0\0" * extra
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


def _scans(count: int) -> bytes:
    """A progressive JPEG of `count` scans: its own, and its last one again and again."""
    data = _flat("JPEG", progressive=True)
    own, last = data.count(b"\xff\xda"), data[data.rindex(b"\xff\xda") : -2]
    return data[:-2] + last * (count - own) + data[-2:]


def _between_scans(what: bytes) -> bytes:
    """One scan over the limit, with `what` ahead of each scan after the first."""
    first, *rest = _scans(picture_parts.MOST_SCANS + 1).split(b"\xff\xda")
    return first + b"\xff\xda" + (what + b"\xff\xda").join(rest)


def _frame_header(layers: int) -> bytes:
    """A frame header that names `layers` colour layers beyond its three."""
    return _segment(0xC0, bytes((8, 0, 8, 0, 8, 3)) + b"\x01\x11\x00" * (layers + 3))


class _Cases:
    """One file of each kind with more parts than are opened."""

    def over(self) -> dict[str, tuple[str, bytes]]:
        return {
            "JPEG segments": ("JPEG", _jpeg(_segment(0xFE) * _MANY)),
            "JPEG application segments": ("JPEG", _jpeg(_segment(0xEB) * _MANY)),
            "JPEG frame layers": ("JPEG", _jpeg(_frame_header(_MANY))),
            "JPEG EXIF segments": (
                "JPEG",
                _jpeg(_segment(0xE1, b"Exif\x00\x00") * (picture_parts.MOST_EXIF_PARTS + 1)),
            ),
            "JPEG past fill bytes and other markers": (
                "JPEG",
                _jpeg(b"junk\xff\xff\xff\x00\xff\xd9\xff\xd0" + _segment(0xFE) * _MANY),
            ),
            "JPEG scans": ("JPEG", _scans(picture_parts.MOST_SCANS + 1)),
            "JPEG scans with other markers between them": (
                "JPEG",
                _between_scans(_segment(0xFE, b"\xff\xd9") + b"\xff\x01\xff"),
            ),
            "JPEG segments after its first scan": (
                "JPEG",
                _flat("JPEG")[:-2] + _segment(0xFE) * _MANY + b"\xff\xd9",
            ),
            "JPEG lone markers after its first scan": (
                "JPEG",
                _flat("JPEG")[:-2] + b"\xff\x01" * _MANY + b"\xff\xd9",
            ),
            "PNG private chunks": ("PNG", _png(_chunk(b"prVt") * _MANY)),
            "PNG text chunks": ("PNG", _png(_chunk(b"tEXt", b"k\x00") * _MANY)),
            "WebP chunks": ("WEBP", _webp(_MANY)),
        }


class CountTests(_Cases, SimpleTestCase):
    def test_a_file_over_the_limit_is_told(self):
        for name, (fmt, data) in self.over().items():
            with self.subTest(name):
                self.assertTrue(picture_parts.too_many(data, fmt))

    def test_ordinary_pictures_are_under_it(self):
        many_pieces = io.BytesIO()
        with mock.patch("PIL.ImageFile.MAXBLOCK", 16):  # many IDAT chunks
            Image.effect_noise((600, 600), 100).save(many_pieces, "PNG")
        for fmt, data in (
            ("JPEG", _jpeg(_segment(0xE2, b"x" * 100) * 500, progressive=True)),
            ("JPEG", _flat("JPEG", exif=Image.new("RGB", (8, 8)).getexif())),
            ("PNG", many_pieces.getvalue()),
            ("WEBP", _webp(3)),
        ):
            with self.subTest(fmt):
                self.assertFalse(picture_parts.too_many(data, fmt))

    def test_as_many_scans_as_the_limit_are_under_it(self):
        self.assertFalse(picture_parts.too_many(_scans(picture_parts.MOST_SCANS), "JPEG"))

    def test_only_the_scans_of_the_first_picture_count(self):
        # A JPEG may hold further pictures after its end.
        data = _flat("JPEG", progressive=True) * 30
        self.assertGreater(data.count(b"\xff\xda"), picture_parts.MOST_SCANS)
        self.assertFalse(picture_parts.too_many(data, "JPEG"))

    def test_a_file_of_scans_cut_off_anywhere_is_counted(self):
        data = _scans(12)
        for end in range(len(data) - 200, len(data)):
            with self.subTest(end=end):
                self.assertFalse(picture_parts.too_many(data[:end], "JPEG"))

    def test_a_file_cut_off_anywhere_is_counted(self):
        for fmt, data in (
            ("JPEG", _jpeg(_segment(0xFE, b"abc"))),
            ("PNG", _png(_chunk(b"prVt", b"abc"))),
            ("WEBP", _webp(1)),
        ):
            for end in range(80):
                with self.subTest(fmt=fmt, end=end):
                    self.assertFalse(picture_parts.too_many(data[:end], fmt))


class UploadTests(_Cases, SimpleTestCase):
    def test_a_file_over_the_limit_is_not_opened(self):
        for name, (fmt, data) in self.over().items():
            with self.subTest(name), mock.patch.object(Image, "open") as opened:
                strip_image_metadata(_file(f"a.{fmt.lower()}", data))
                opened.assert_not_called()

    def test_its_metadata_is_still_taken_out(self):
        data = _jpeg(_segment(0xFE, b"a note") * _MANY)
        f = _file("a.jpg", data)
        self.assertTrue(strip_image_metadata(f))
        self.assertNotIn(b"a note", _read(f))


class SmallCopyTests(_Cases, SimpleTestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)

    def _keep(self, name: str, data: bytes) -> None:
        with open(os.path.join(self.root, name), "wb") as file:
            file.write(data)

    def test_the_original_is_served_for_a_file_over_the_limit(self):
        for at, (name, (_, data)) in enumerate(self.over().items()):
            with self.subTest(name), mock.patch.object(Image, "open") as opened:
                self._keep(f"{at}", data)
                self.assertIsNone(small_pictures.small_copy(self.root, f"{at}", 800))
                opened.assert_not_called()

    def test_an_ordinary_picture_still_gets_a_copy(self):
        self._keep("a.jpg", _jpeg(_segment(0xFE) * 100, quality=95))
        self.assertIsNotNone(small_pictures.small_copy(self.root, "a.jpg", 800))
