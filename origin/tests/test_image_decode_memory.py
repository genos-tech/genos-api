"""What cleaning an uploaded picture decodes, and how much of it is held at once
(MIP-3877).

Every picture here is made up and of one colour, so a large one is quick to make.
"""

import io
from unittest import mock

from django.test import SimpleTestCase
from PIL import Image

from origin.views.utils import image_sanitize
from origin.views.utils.heif_rebuild import coded_pixels
from origin.views.utils.image_sanitize import strip_image_metadata

from .test_image_metadata_frames import _exif, _file, _read, _save
from .test_image_metadata_heic import _box, _content, _grid, _heic, _ispe

_NAMES = {"HEIF": "a.heic", "AVIF": "a.avif"}


def _flat(size: tuple[int, int], fmt: str) -> bytes:
    return _save(Image.new("RGB", size, (200, 30, 30)), fmt, quality=50)


def _not_all_known():
    """As if every file had a part that is not known, so that it is written anew."""
    real = image_sanitize.blank_heif_metadata
    return mock.patch.object(
        image_sanitize,
        "blank_heif_metadata",
        side_effect=lambda data, known_only=False: None if known_only else real(data),
    )


def _tile(side: int) -> tuple[bytes, bytes]:
    """The `hvcC` property and the coded data of a HEVC picture `side` wide and high."""
    data = _flat((side, side), "HEIF")
    at = data.index(b"hvcC")
    settings = data[at - 4 : at - 4 + int.from_bytes(data[at - 4 : at], "big")]
    return settings, _content(data, b"mdat")


class DecodeLimitTests(SimpleTestCase):
    def _strip(self, name: str, data: bytes) -> bytes:
        f = _file(name, data)
        self.assertTrue(strip_image_metadata(f))
        return _read(f)

    def test_a_phone_sized_heic_or_avif_is_still_written_anew(self):
        for fmt, name in _NAMES.items():
            with self.subTest(fmt):
                data = _flat((4032, 3024), fmt)
                with (
                    _not_all_known(),
                    mock.patch.object(
                        image_sanitize, "_upright", wraps=image_sanitize._upright
                    ) as decoded,
                ):
                    self._strip(name, data)
                decoded.assert_called_once()

    def test_the_transparency_of_a_heic_counts_too(self):
        # 6.5 million pixels, and as many of transparency.
        data = _save(Image.new("RGBA", (2560, 2560), (200, 30, 30, 90)), "HEIF", quality=50)
        with (
            _not_all_known(),
            mock.patch.object(
                image_sanitize, "_upright", side_effect=AssertionError("decoded")
            ) as decoded,
        ):
            out = self._strip("a.heic", data)
        decoded.assert_not_called()
        self.assertIn(_content(data, b"mdat")[:64], out)

    def test_a_larger_heic_or_avif_is_built_again_without_decoding(self):
        for fmt, name in _NAMES.items():
            with self.subTest(fmt):
                data = _flat((4100, 3100), fmt)
                with (
                    _not_all_known(),
                    mock.patch.object(
                        image_sanitize, "_upright", side_effect=AssertionError("decoded")
                    ) as decoded,
                ):
                    out = self._strip(name, data)
                decoded.assert_not_called()
                self.assertIn(_content(data, b"mdat"), out)

    def test_a_small_grid_of_large_tiles_is_not_decoded(self):
        settings, coded = _tile(6000)
        data = _heic(
            b"grid",
            b"hvc1",
            tiles=(2,),
            hidden=(2,),
            coding=settings,
            properties=_ispe(6000, 6000) + _ispe(5000, 5000),
            held={1: _grid(5000, 5000), 2: coded},
            has={1: (4,), 2: (3, 2)},
        )
        with Image.open(io.BytesIO(data)) as im:
            self.assertEqual(im.size, (5000, 5000), "the fixture")
        with mock.patch.object(
            image_sanitize, "_reencode_heif", side_effect=AssertionError("decoded")
        ) as decoded:
            out = self._strip("a.heic", data)
        decoded.assert_not_called()
        self.assertIn(coded, out)

    def test_a_large_heic_that_also_moves_keeps_its_still_picture(self):
        data = _flat((4100, 3100), "HEIF")
        moving = data + _box(b"moov", b"SecretNote")
        out = self._strip("a.heic", moving)
        self.assertNotIn(b"Secret", out)
        self.assertIn(_content(data, b"mdat"), out)

    def test_the_decoder_refuses_a_picture_coded_larger_than_it_says(self):
        data = bytearray(_flat((4000, 4000), "HEIF"))
        at = data.index(b"ispe") + 8
        data[at : at + 8] = bytes((0, 0, 0, 64, 0, 0, 0, 64))
        with self.assertRaisesRegex(RuntimeError, "limit"):
            with Image.open(io.BytesIO(bytes(data))) as im:
                im.load()

    def test_the_pixels_of_every_coded_picture_count(self):
        data = _heic(
            b"grid",
            b"hvc1",
            b"hvc1",
            b"Exif",
            tiles=(2, 3),
            properties=_ispe(512, 256),
            has={2: (3, 2), 3: (3, 2), 4: ()},
        )
        self.assertEqual(coded_pixels(data), 2 * 512 * 256)
        # A picture with two sizes counts as the larger one.
        twice = _heic(b"hvc1", properties=_ispe(512, 256), has={1: (1, 3, 2)})
        self.assertEqual(coded_pixels(twice), 512 * 256)

    def test_the_pixels_are_not_known_when_they_cannot_be_counted(self):
        plain = _heic(b"hvc1")
        meta = _box(b"meta", _content_of_meta(plain))
        for label, data in (
            ("no size", _heic(b"hvc1", has={1: (2,)})),
            ("a second list of items", plain + meta),
            ("no list of items", plain.replace(b"meta", b"free")),
            ("cut off", plain[:40]),
        ):
            with self.subTest(label):
                self.assertIsNone(coded_pixels(data))


def _content_of_meta(data: bytes) -> bytes:
    """The content of the `meta` box, with its version and flags."""
    at = data.index(b"meta")
    return data[at + 4 : at - 4 + int.from_bytes(data[at - 4 : at], "big")]


class HeldAtOnceTests(SimpleTestCase):
    def test_a_jpeg_or_png_is_not_copied_before_it_is_written(self):
        picture = Image.new("RGB", (64, 48), (200, 30, 30))
        for fmt, name in (("JPEG", "a.jpg"), ("PNG", "a.png")):
            for turn, size in ((None, (64, 48)), (6, (48, 64))):
                with self.subTest(fmt, turn=turn):
                    data = _save(picture, fmt, exif=_exif(turn))
                    f = _file(name, data)
                    with mock.patch.object(
                        Image.Image, "copy", side_effect=AssertionError("copied")
                    ) as copied:
                        self.assertTrue(strip_image_metadata(f))
                    copied.assert_not_called()
                    out = _read(f)
                    self.assertNotIn(b"SecretPhone", out)
                    with Image.open(io.BytesIO(out)) as im:
                        self.assertEqual(im.size, size)

    def test_a_large_progressive_or_cmyk_jpeg_is_not_decoded(self):
        plain = Image.new("RGB", (64, 48), (200, 30, 30))
        for label, picture, progressive, decoded in (
            ("plain", plain, False, True),
            ("progressive", plain, True, False),
            ("CMYK", plain.convert("CMYK"), False, False),
        ):
            with self.subTest(label):
                data = _save(picture, "JPEG", exif=_exif(6), progressive=progressive)
                f = _file("a.jpg", data)
                with mock.patch.object(
                    image_sanitize, "_MAX_DECODED_HEAVY_JPEG_PIXELS", 64 * 48 - 1
                ):
                    self.assertTrue(strip_image_metadata(f))
                out = _read(f)
                self.assertNotIn(b"SecretPhone", out)
                with Image.open(io.BytesIO(out)) as im:
                    # Decoded, the pixels are turned. Otherwise the tag says to turn them.
                    self.assertEqual(im.size, (48, 64) if decoded else (64, 48))

    def test_a_large_jpeg_is_packed_the_quick_way(self):
        data = _save(Image.new("RGB", (64, 48)), "JPEG", exif=_exif())
        real = Image.Image.save
        for most, optimize in ((64 * 48 - 1, False), (64 * 48, True)):
            with self.subTest(optimize=optimize):
                said = []

                def save(im, fp, fmt=None, **kwargs):
                    said.append(kwargs.get("optimize", False))
                    return real(im, fp, fmt, **kwargs)

                f = _file("a.jpg", data)
                with (
                    mock.patch.object(image_sanitize, "_MOST_PIXELS_PACKED_WELL", most),
                    mock.patch.object(Image.Image, "save", save),
                ):
                    self.assertTrue(strip_image_metadata(f))
                self.assertEqual(said, [optimize])
