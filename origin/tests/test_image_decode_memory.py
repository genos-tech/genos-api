"""What cleaning an uploaded picture decodes, and how much of it is held at once
(MIP-3877).

Every picture here is made up and of one colour, so a large one is quick to make.
"""

import io
import struct
from unittest import mock

from django.test import SimpleTestCase
from PIL import Image

from origin.views.utils import image_sanitize
from origin.views.utils.heif_rebuild import PictureShownInPart, av1_pixels, coded_pixels
from origin.views.utils.image_chunks import strip_jpeg
from origin.views.utils.image_sanitize import strip_image_metadata

from .test_heif_rebuild import _AV1, _still
from .test_image_metadata_frames import _exif, _file, _read, _save, make_heic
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

    def test_a_picture_made_of_others_counts_for_what_it_is_larger(self):
        overlay = bytes(10) + struct.pack(">HHhh", 6000, 5000, 0, 0)
        for label, kind, held, more in (
            ("an overlay", b"iovl", overlay, 6000 * 5000 - 64 * 64),
            ("a grid", b"grid", _grid(6000, 5000), 6000 * 5000 - 64 * 64),
            ("a grid no larger than its tile", b"grid", _grid(60, 50), 0),
        ):
            with self.subTest(label):
                data = _heic(kind, b"hvc1", tiles=(2,), hidden=(2,), held={1: held})
                self.assertEqual(coded_pixels(data), 64 * 64 + more)
        # One made of another that is made counts in full.
        nested = _heic(
            b"grid",
            b"iovl",
            b"hvc1",
            tiles=(2,),
            hidden=(2, 3),
            references=((b"dimg", 2, 3),),
            held={2: overlay},
        )
        self.assertEqual(coded_pixels(nested), 6000 * 5000 + 64 * 64)

    def test_a_small_picture_of_a_large_overlay_is_not_decoded(self):
        settings, coded = _tile(64)
        data = _heic(
            b"grid",
            b"iovl",
            b"hvc1",
            tiles=(2,),
            hidden=(2, 3),
            references=((b"dimg", 2, 3),),
            coding=settings,
            properties=_ispe(6000, 6000),
            held={2: bytes(10) + struct.pack(">HHhh", 6000, 6000, 0, 0), 3: coded},
            has={1: (1,), 2: (3,), 3: (1, 2)},
        )
        with Image.open(io.BytesIO(data)) as im:
            self.assertEqual(im.size, (64, 64), "the fixture")
        with (
            mock.patch.object(
                image_sanitize, "_reencode_heif", side_effect=AssertionError("decoded")
            ) as decoded,
            self.assertRaises(PictureShownInPart),  # the grid shows a part of the overlay
        ):
            strip_image_metadata(_file("a.heic", data))
        decoded.assert_not_called()

    def test_the_pixels_of_every_av1_picture_count(self):
        # The settings of a real picture of 128 by 96.
        real = _flat((128, 96), "AVIF")
        coded = _content(real, b"mdat")
        data = _still(
            "AVIF",
            b"av01",
            picture=coded,
            held={2: coded},
            properties=_ispe(128, 96),
            has={1: (3, 2), 2: (3, 2)},
        )
        self.assertEqual(av1_pixels(data), 2 * 128 * 96)
        # More than its size says, or no settings to read it from.
        self.assertIsNone(av1_pixels(_still("AVIF", picture=coded)))
        self.assertIsNone(av1_pixels(_still("AVIF", picture=_AV1)))
        with (
            _not_all_known(),
            mock.patch.object(image_sanitize, "_MAX_DECODED_BOXED_PIXELS", 128 * 96 - 1),
            mock.patch.object(
                image_sanitize, "_upright", side_effect=AssertionError("decoded")
            ) as decoded,
        ):
            self._strip("a.avif", data)
        decoded.assert_not_called()

    def test_the_pixels_are_not_known_when_they_cannot_be_counted(self):
        plain = _heic(b"hvc1")
        for label, data in (
            ("no size", _heic(b"hvc1", has={1: (2,)})),
            ("a grid that says no size", _heic(b"grid", b"hvc1", tiles=(2,), held={1: bytes(5)})),
            ("no list of items", plain.replace(b"meta", b"free")),
            ("cut off", plain[:40]),
        ):
            with self.subTest(label):
                self.assertIsNone(coded_pixels(data))


class DescribedTwiceTests(SimpleTestCase):
    """A file that has a box of its description more than once is cleaned like any other."""

    def _clean(self, name: str, data: bytes) -> bytes:
        f = _file(name, data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        for secret in (b"SecretPhone", b"SecretPlace", b"SecretNote"):
            self.assertNotIn(secret, out)
        with Image.open(io.BytesIO(out)) as im:
            im.load()
        return out

    def test_a_second_description_of_the_whole_file(self):
        still = _save(Image.new("RGB", (128, 96), (200, 30, 30)), "AVIF", exif=_exif())
        for name, data in (("a.heic", make_heic(2)), ("a.avif", still)):
            meta = _whole(data, b"meta")
            for label, more in (
                ("the same", meta),
                ("one with no picture", _box(b"meta", b"SecretNote")),
            ):
                with self.subTest(label, name=name):
                    self._clean(name, data + more)

    def test_a_second_list_in_the_description(self):
        for kind in (b"iinf", b"iloc", b"pitm", b"iprp"):
            with self.subTest(kind):
                data = make_heic(1, primary=0)
                self._clean("a.heic", _twice(data, kind))

    def test_items_that_name_another_source_or_no_type(self):
        data = bytearray(make_heic(1, primary=0))
        # The data reference of the first item: after its number.
        at = data.index(b"iloc") + 14
        self.assertEqual(data[at : at + 2], bytes(2), "the fixture")
        data[at + 1] = 1
        self._clean("a.heic", bytes(data))
        data = bytearray(make_heic(1, primary=0))
        at = data.index(b"Exif") - 8
        self.assertEqual(data[at], 2, "the fixture")
        data[at] = 0  # a version that has no type
        self._clean("a.heic", bytes(data))


def _whole(data: bytes, kind: bytes) -> bytes:
    at = data.index(kind) - 4
    return data[at : at + int.from_bytes(data[at : at + 4], "big")]


def _twice(data: bytes, kind: bytes) -> bytes:
    """`data` with the box `kind` once more, at the end of a `meta` box after the rest."""
    meta = _whole(data, b"meta")
    longer = meta + _whole(data, kind)
    moved = struct.pack(">I", len(longer)) + longer[4:]
    at = data.index(b"meta") - 4
    return data[: at + 4] + b"free" + data[at + 8 :] + moved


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

    def test_a_number_of_lines_with_text_after_it_is_left_out(self):
        data = _save(Image.new("RGB", (64, 48)), "JPEG", progressive=True)
        at = data.index(b"\xff\xda")
        for payload, kept in ((b"\x00\x30", True), (b"\x00\x30SecretNote", False)):
            with self.subTest(kept=kept):
                lines = b"\xff\xdc" + struct.pack(">H", len(payload) + 2) + payload
                self.assertEqual(lines in strip_jpeg(data[:at] + lines + data[at:]), kept)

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
