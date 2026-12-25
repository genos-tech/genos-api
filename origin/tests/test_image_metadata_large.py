"""The upload cleaning on pictures that are not decoded: too large, or damaged.

Every file here is made up; "SecretPhone" and the Tokyo position stand for a
camera and a place. A "very large" picture is a small one whose header claims
more pixels than Pillow decodes.
"""

import io
import struct
import tempfile
import tracemalloc
import zlib
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from PIL import Image, ImageFile, PngImagePlugin

from origin.views.utils import image_chunks, image_sanitize
from origin.views.utils.image_heif import blank_heif_metadata
from origin.views.utils.image_sanitize import detect_format, strip_image_metadata

from .test_base import BaseAPITestCase
from .test_image_metadata_frames import (
    _ICC,
    _MAKE,
    _ORIENTATION,
    _SECRETS,
    _XMP,
    _exif,
    _file,
    _odd_exif,
    _read,
    _save,
    make_heic,
)

_MEDIA_ROOT = tempfile.mkdtemp()
_LOGGER = "origin.views.utils.image_sanitize"
# Above twice Pillow's default, where it refuses to decode.
_LARGE = 16_000


def _segment(marker: int, payload: bytes) -> bytes:
    return bytes((0xFF, marker)) + struct.pack(">H", len(payload) + 2) + payload


def make_jpeg(*, orientation: int | None = None, progressive: bool = False) -> bytes:
    """A 64x48 JPEG with EXIF (and a thumbnail), XMP, IPTC, a comment, a vendor
    block, a second picture and a trailer after its end."""
    picture = Image.effect_noise((64, 48), 80).convert("RGB")
    data = _save(
        picture,
        "JPEG",
        exif=_exif(orientation),
        xmp=_XMP,
        icc_profile=_ICC,
        comment=b"SecretNote",
        progressive=progressive,
    )
    extra = (
        _segment(0xED, b"Photoshop 3.0\x008BIM SecretPlace")
        + _segment(0xE2, b"MPF\x00SecretNote")
        + _segment(0xE4, b"vendor SecretNote")
        + _segment(0xE0, b"JFXX\x00\x10SecretNote")
    )
    # After the JFIF header, which has to come first.
    after_jfif = 4 + int.from_bytes(data[4:6], "big")
    trailer = _save(picture, "JPEG", exif=_exif()) + b"SecretPlace"
    return data[:after_jfif] + extra + data[after_jfif:] + trailer


def claim_jpeg_size(data: bytes, side: int = _LARGE) -> bytes:
    """The JPEG with a frame header that says `side` x `side`."""
    at = 2
    while data[at + 1] not in (0xC0, 0xC1, 0xC2):
        at += 2 + int.from_bytes(data[at + 2 : at + 4], "big")
    return data[: at + 5] + struct.pack(">HH", side, side) + data[at + 9 :]


def _scan(data: bytes) -> bytes:
    """From the first scan header to the end of the first picture."""
    at = 2
    while data[at + 1] != 0xDA:
        at += 2 + int.from_bytes(data[at + 2 : at + 4], "big")
    return data[at : data.index(b"\xff\xd9", at) + 2]


def make_png(*, orientation: int | None = None) -> bytes:
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "SecretNote")
    info.add_itxt("XML:com.adobe.xmp", _XMP.decode())
    return _save(
        Image.new("RGB", (64, 48), (200, 30, 30)),
        "PNG",
        pnginfo=info,
        exif=_exif(orientation),
        icc_profile=_ICC,
    )


def claim_png_size(data: bytes, side: int = _LARGE) -> bytes:
    header = data[12:16] + struct.pack(">II", side, side) + data[24:29]
    return data[:12] + header + struct.pack(">I", zlib.crc32(header)) + data[33:]


def make_webp(*, orientation: int | None = None) -> bytes:
    data = _save(
        Image.new("RGB", (64, 48), (200, 30, 30)),
        "WEBP",
        lossless=True,
        exif=_exif(orientation),
        xmp=_XMP,
        icc_profile=_ICC,
    )
    data += b"C2PA" + struct.pack("<I", 10) + b"SecretNote"
    return data[:4] + struct.pack("<I", len(data) - 8) + data[8:]


def claim_webp_size(data: bytes, side: int = _LARGE) -> bytes:
    at = data.index(b"VP8X") + 12
    size = (side - 1).to_bytes(3, "little")
    data = data[:at] + size + size + data[at + 6 :]
    # The lossless header: a signature byte, then two 14-bit sizes less one.
    at = data.index(b"VP8L") + 9
    bits = int.from_bytes(data[at : at + 4], "little")
    bits = (bits & ~0x0FFFFFFF) | (side - 1) | ((side - 1) << 14)
    return data[:at] + bits.to_bytes(4, "little") + data[at + 4 :]


def _tags(data: bytes) -> dict:
    """The EXIF tags in the stored file, read without decoding the picture."""
    with mock.patch.object(Image, "MAX_IMAGE_PIXELS", None):
        with Image.open(io.BytesIO(data)) as im:
            return dict(im.getexif())


def _pixels(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as im:
        return im.convert("RGB").tobytes()


class _Case(SimpleTestCase):
    def _strip(self, data: bytes, name: str, *, logged: bool = True) -> bytes:
        f = _file(name, data)
        said = self.assertLogs if logged else self.assertNoLogs
        with said(_LOGGER, level="INFO"):
            self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        self.assertEqual(f.size, len(out))
        return out


class LargeJpegTests(_Case):
    def test_the_fixture_is_refused_by_the_decoder(self):
        for data in (
            claim_jpeg_size(make_jpeg()),
            claim_png_size(make_png()),
            claim_webp_size(make_webp()),
        ):
            with self.assertRaises(Image.DecompressionBombError):
                Image.open(io.BytesIO(data))

    def test_metadata_goes_and_the_picture_data_is_untouched(self):
        for progressive in (False, True):
            with self.subTest(progressive=progressive):
                data = claim_jpeg_size(make_jpeg(progressive=progressive))
                for secret in _SECRETS:
                    self.assertIn(secret, data, "the fixture")
                out = self._strip(data, "a.jpg")
                self.assertEqual(_scan(out), _scan(data))
                self.assertTrue(out.endswith(b"\xff\xd9"), "nothing after the picture")
                self.assertEqual(_tags(out), {})
                for gone in (b"Exif", b"JFXX", b"MPF\x00", b"Photoshop", b"xmpmeta", b"vendor"):
                    self.assertNotIn(gone, out)
                self.assertIn(b"ICC_PROFILE", out)
                self.assertTrue(out.startswith(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00"))

    def test_the_picture_looks_the_same(self):
        # The real size again, so it can be decoded and compared.
        data = make_jpeg()
        out = self._strip(claim_jpeg_size(data), "a.jpg")
        at = out.index(b"\xff\xc0") + 5
        restored = out[:at] + struct.pack(">HH", 48, 64) + out[at + 4 :]
        self.assertEqual(_pixels(restored), _pixels(data))

    def test_the_orientation_tag_alone_is_kept(self):
        for orientation in range(2, 9):
            with self.subTest(orientation):
                data = claim_jpeg_size(make_jpeg(orientation=orientation))
                out = self._strip(data, "a.jpg")
                self.assertEqual(_tags(out), {_ORIENTATION: orientation})

    def test_an_oddly_typed_tag_goes_with_the_rest(self):
        picture = Image.new("RGB", (16, 8), (200, 30, 30))
        data = _save(picture, "JPEG", exif=b"Exif\x00\x00" + _odd_exif())
        out = self._strip(claim_jpeg_size(data), "a.jpg")
        self.assertEqual(_tags(out), {_ORIENTATION: 6})

    def test_a_thumbnail_in_the_jfif_header_goes(self):
        data = make_jpeg()
        jfif = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x02\x02" + b"SecretNote\x00\x00"
        data = data[:2] + _segment(0xE0, jfif) + data[4 + int.from_bytes(data[4:6], "big") :]
        out = self._strip(claim_jpeg_size(data), "a.jpg")
        self.assertEqual(out[2:20], _segment(0xE0, jfif[:12] + b"\x00\x00"))

    def test_a_second_pass_changes_nothing(self):
        out = self._strip(claim_jpeg_size(make_jpeg(orientation=6)), "a.jpg")
        f = _file("a.jpg", out)
        self.assertFalse(strip_image_metadata(f))
        self.assertEqual(_read(f), out)

    def test_an_upload_held_on_disk_is_rewritten_too(self):
        data = claim_jpeg_size(make_jpeg())
        upload = TemporaryUploadedFile("a.jpg", "image/jpeg", len(data), None)
        self.addCleanup(upload.close)
        upload.write(data)
        self.assertTrue(strip_image_metadata(upload))
        self.assertNotIn(b"SecretPhone", _read(upload))
        self.assertEqual(upload.size, len(_read(upload)))

    def test_memory_stays_in_step_with_the_file(self):
        data = claim_jpeg_size(make_jpeg())
        start = data.index(b"\xff\xda")
        end = data.index(b"\xff\xd9", start)
        # Many megabytes of picture data, with the marks a real scan has in it.
        data = data[:end] + (b"\x12\x34\xff\x00\xff\xd0" * 1_000_000) + data[end:]
        f = _file("a.jpg", data)
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertTrue(strip_image_metadata(f))
        _, peak = tracemalloc.get_traced_memory()
        self.assertLess(peak, 4 * len(data))
        self.assertNotIn(b"SecretPhone", _read(f))


class LargePngAndWebpTests(_Case):
    def test_png(self):
        data = claim_png_size(make_png())
        out = self._strip(data, "a.png")
        kept = [bytes(c) for k, c in image_chunks._png_chunks(data) if k in (b"IHDR", b"IDAT")]
        for chunk in kept:
            self.assertIn(chunk, out)
        self.assertIn(b"iCCP", out)
        for kind in (b"eXIf", b"tEXt", b"iTXt"):
            self.assertNotIn(kind, out)

    def test_webp(self):
        data = claim_webp_size(make_webp())
        out = self._strip(data, "a.webp", logged=False)
        for kind in (b"EXIF", b"XMP ", b"C2PA"):
            self.assertNotIn(kind, out)
        self.assertIn(b"ICCP", out)
        self.assertEqual(out[20] & 0x0C, 0, "the EXIF and XMP flags")
        self.assertEqual(int.from_bytes(out[4:8], "little"), len(out) - 8)

    def test_the_orientation_tag_alone_is_kept(self):
        for name, data in (
            ("a.png", claim_png_size(make_png(orientation=6))),
            ("a.webp", claim_webp_size(make_webp(orientation=6))),
        ):
            with self.subTest(name):
                self.assertEqual(_tags(self._strip(data, name)), {_ORIENTATION: 6})


class LargeHeicTests(_Case):
    def _pictures(self, data: bytes):
        with Image.open(io.BytesIO(data)) as im:
            seen = []
            for index in range(im.n_frames):
                im.seek(index)
                im.load()
                seen.append((im.size, im.tobytes(), dict(im.getexif()), im.info.get("xmp")))
            return im.tell(), seen

    def test_metadata_is_blanked_in_place(self):
        data = make_heic(2, primary=1)
        for secret in _SECRETS:
            self.assertIn(secret, data, "the fixture")
        with mock.patch.object(Image, "MAX_IMAGE_PIXELS", 100):
            out = self._strip(data, "a.heic", logged=False)
        # Nothing moved, so every offset in the file still points where it did.
        self.assertEqual(len(out), len(data))
        with Image.open(io.BytesIO(data)) as im:
            icc = im.info.get("icc_profile")
        primary, pictures = self._pictures(out)
        self.assertEqual([p[:2] for p in pictures], [p[:2] for p in self._pictures(data)[1]])
        for _, _, exif, xmp in pictures:
            self.assertEqual(exif, {})
            self.assertFalse((xmp or b"").strip())
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.info.get("icc_profile"), icc)
            self.assertFalse([m for m in im.info.get("metadata", []) if m["data"].strip(b"\x00 ")])

    def test_the_turn_of_the_picture_stays(self):
        image = Image.new("RGB", (64, 32), (200, 30, 30))
        image.info["exif"] = _exif(6)
        data = _save(image, "HEIF")
        with Image.open(io.BytesIO(data)) as im:
            shown = im.size
        self.assertEqual(shown, (32, 64), "the fixture")
        with mock.patch.object(Image, "MAX_IMAGE_PIXELS", 100):
            out = self._strip(data, "a.heic", logged=False)
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.size, shown)
            self.assertNotIn(_MAKE, im.getexif())

    def test_blocks_outside_the_picture_are_blanked(self):
        data = make_heic(1, primary=0)
        note = b"SecretNote SecretPlace"
        box = struct.pack(">I", len(note) + 8) + b"mpvd" + note
        with mock.patch.object(Image, "MAX_IMAGE_PIXELS", 100):
            out = self._strip(data + box + b"SecretPhone trailer", "a.heic", logged=False)
        self.assertEqual(len(out), len(data) + len(box))
        self.assertEqual(out[len(data) + 4 : len(data) + 8], b"free")
        self.assertEqual(self._pictures(out)[1][0][0], (64, 32))


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + kind + payload


def _crafted_heic(
    items: list[tuple[bytes, list[tuple[int, int]]]], *, width: int = 4, properties: bytes = b""
) -> bytes:
    """A HEIF holding the given items: `(type, [(offset, length), ...])`."""
    infe = b"".join(
        _box(b"infe", b"\x02\x00\x00\x00" + struct.pack(">HH", number, 0) + kind + b"\x00")
        for number, (kind, _) in enumerate(items, 1)
    )
    iinf = _box(b"iinf", bytes(4) + struct.pack(">H", len(items)) + infe)
    places = b""
    for number, (_, extents) in enumerate(items, 1):
        places += struct.pack(">HHH", number, 0, len(extents))
        places += b"".join(
            offset.to_bytes(width, "big") + length.to_bytes(width, "big")
            for offset, length in extents
        )
    sizes = bytes((width << 4 | width, 0))
    iloc = _box(b"iloc", bytes(4) + sizes + struct.pack(">H", len(items)) + places)
    iprp = _box(b"iprp", _box(b"ipco", properties)) if properties else b""
    head = _box(b"ftyp", b"heic" + bytes(4)) + _box(b"meta", bytes(4) + iinf + iloc + iprp)
    return head + _box(b"mdat", b"SecretPhone" * 100)


class HeifLimitTests(SimpleTestCase):
    def test_the_crafted_file_is_read(self):
        data = _crafted_heic([(b"hvc1", [(0, 8)]), (b"mime", [(0, 0)])])
        self.assertIsNone(blank_heif_metadata(data))  # that item has no fixed place
        start = len(_crafted_heic([(b"hvc1", [(0, 8)]), (b"mime", [(0, 11)])])) - 1100
        data = _crafted_heic([(b"hvc1", [(start + 500, 8)]), (b"mime", [(start, 11)])])
        out = blank_heif_metadata(data)
        self.assertEqual(out[start : start + 22], b" " * 11 + b"SecretPhone")

    def test_more_extents_than_a_picture_has_are_not_walked(self):
        start = len(_crafted_heic([(b"hvc1", [(0, 1)] * 40)] * 2)) - 1100
        data = _crafted_heic([(b"hvc1", [(start, 1)] * 40)] * 2)
        self.assertIsNotNone(blank_heif_metadata(data))
        # Extents can cost the file nothing to list, so the count is what is limited.
        with mock.patch("origin.views.utils.image_heif._MAX_CHUNKS", 50):
            self.assertIsNone(blank_heif_metadata(data))

    def test_metadata_listed_many_times_over_is_not_gathered(self):
        data = _crafted_heic([(b"mime", [(0, 1000)] * 60_000)])
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertIsNone(blank_heif_metadata(data))
        _, peak = tracemalloc.get_traced_memory()
        self.assertLess(peak, 20 * len(data))

    def test_what_a_person_wrote_about_the_picture_is_blanked(self):
        size = _box(b"ispe", bytes(4) + struct.pack(">II", 64, 48))
        words = _box(b"udes", bytes(4) + b"en\x00SecretNote\x00SecretPlace\x00\x00")
        own = _box(b"uuid", bytes(range(16)) + b"SecretPhone")
        data = _crafted_heic([(b"hvc1", [(20, 8)])], properties=size + words + own)
        out = blank_heif_metadata(data)
        self.assertEqual(len(out), len(data))
        for secret in (b"SecretNote", b"SecretPlace"):
            self.assertNotIn(secret, out)
        self.assertEqual(out.count(b"SecretPhone"), data.count(b"SecretPhone") - 1)
        # The properties keep their places: items name them by number.
        self.assertIn(size, out)
        self.assertIn(_box(b"udes", bytes(len(words) - 8)), out)
        self.assertIn(_box(b"uuid", bytes(len(own) - 8)), out)

    def test_metadata_on_top_of_the_picture_is_not_written(self):
        data = _crafted_heic([(b"hvc1", [(100, 8)]), (b"mime", [(104, 8)])])
        self.assertIsNone(blank_heif_metadata(data))


def make_avif(*, orientation: int | None = None) -> bytes:
    picture = Image.new("RGB", (64, 48), (200, 30, 30))
    return _save(picture, "AVIF", exif=_exif(orientation), xmp=_XMP, icc_profile=_ICC)


class AvifTests(_Case):
    def test_metadata_is_blanked_and_the_picture_is_not_written_anew(self):
        data = make_avif()
        for secret in (b"SecretPhone", b"SecretPlace"):
            self.assertIn(secret, data, "the fixture")
        f = _file("a.avif", data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        self.assertEqual(len(out), len(data))
        self.assertEqual(_pixels(out), _pixels(data))
        self.assertEqual(_tags(out), {})

    def test_the_picture_is_shown_turned_as_before(self):
        data = make_avif(orientation=6)
        f = _file("a.avif", data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertNotIn(b"SecretPhone", out)
        with Image.open(io.BytesIO(data)) as before, Image.open(io.BytesIO(out)) as after:
            self.assertEqual(after.size, before.size)
            self.assertEqual(after.getexif().get(_ORIENTATION), before.getexif().get(_ORIENTATION))
            self.assertEqual(after.tobytes(), before.tobytes())

    def test_one_named_as_a_heif_stays_an_avif(self):
        data = make_avif()
        renamed = data[:8] + b"mif1" + data[12:]
        # `avif` among the brands it says it is compatible with.
        self.assertEqual(detect_format(renamed[:256]), "AVIF")
        f = _file("a.avif", renamed)
        with mock.patch.object(Image, "open", side_effect=AssertionError("decoded")):
            self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        self.assertEqual(out[4:12], b"ftypmif1")
        self.assertEqual(_pixels(out[:8] + b"avif" + out[12:]), _pixels(data))

    def test_one_that_does_not_parse_is_kept_and_logged(self):
        data = make_avif()[:200]
        f = _file("a.avif", data)
        with self.assertLogs(_LOGGER, level="WARNING"):
            self.assertFalse(strip_image_metadata(f))
        self.assertEqual(_read(f), data)


class DamagedPictureTests(_Case):
    def test_a_cut_off_jpeg_keeps_what_can_be_seen(self):
        data = make_jpeg(orientation=3)
        cut = data[: data.index(b"\xff\xda") + 200]
        out = self._strip(cut, "a.jpg")
        self.assertEqual(out[out.index(b"\xff\xda") :], cut[cut.index(b"\xff\xda") :])
        self.assertEqual(_tags(out), {_ORIENTATION: 3})

    def test_damaged_picture_data_is_cleaned_around(self):
        png = make_png()
        webp = make_webp()
        for name, data, kind in (("a.png", png, b"IDAT"), ("a.webp", webp, b"VP8L")):
            with self.subTest(name):
                at = data.index(kind) + (4 if kind == b"IDAT" else 13)
                data = data[:at] + b"\xff" * 16 + data[at + 16 :]
                with self.assertRaises((OSError, SyntaxError, ValueError)):
                    _pixels(data)
                out = self._strip(data, name, logged=name != "a.webp")
                self.assertIn(data[at : at + 16], out)

    def test_a_file_without_a_picture_is_kept_and_logged(self):
        for label, name, data in (
            ("JPEG with no scan", "a.jpg", claim_jpeg_size(make_jpeg()).split(b"\xff\xda")[0]),
            ("PNG with no end", "a.png", claim_png_size(make_png())[:-20]),
            ("WebP cut short", "a.webp", claim_webp_size(make_webp())[:-30]),
            ("HEIC cut short", "a.heic", make_heic(1, primary=0)[:200]),
        ):
            with self.subTest(label):
                f = _file(name, data)
                with self.assertLogs(_LOGGER, level="WARNING"):
                    self.assertFalse(strip_image_metadata(f))
                self.assertEqual(_read(f), data)

    def test_a_flood_of_tiny_segments_is_not_walked_to_the_end(self):
        data = claim_jpeg_size(make_jpeg())
        flooded = data[:2] + b"\xff\xfe\x00\x02" * image_chunks._MAX_CHUNKS + data[2:]
        self.assertIsNone(image_chunks.strip_jpeg(flooded))

    def test_an_error_while_cleaning_keeps_the_upload(self):
        data = claim_jpeg_size(make_jpeg())
        f = _file("a.jpg", data)
        with mock.patch.dict(
            "origin.views.utils.image_sanitize._WITHOUT_DECODING",
            {"JPEG": mock.Mock(side_effect=ValueError("broken"))},
        ):
            with self.assertLogs(_LOGGER, level="WARNING"):
                self.assertFalse(strip_image_metadata(f))
        self.assertEqual(_read(f), data)


class AboveTheDecodingSizeTests(_Case):
    """A picture Pillow would decode, but too large to hold twice, is not decoded."""

    def _not_decoded(self, data: bytes, name: str, *, logged: bool = True) -> bytes:
        load = ImageFile.ImageFile.load
        with mock.patch.object(
            ImageFile.ImageFile, "load", autospec=True, side_effect=load
        ) as seen:
            out = self._strip(data, name, logged=logged)
        seen.assert_not_called()
        return out

    def test_a_108_megapixel_photo(self):
        # 10400 x 10400: under the size Pillow refuses, over the size decoded here.
        data = claim_jpeg_size(make_jpeg(orientation=6), side=10_400)
        out = self._not_decoded(data, "a.jpg")
        self.assertEqual(_scan(out), _scan(data))
        self.assertEqual(_tags(out), {_ORIENTATION: 6})

    def test_every_format_just_over_the_size(self):
        heic = make_heic(1, primary=0)
        with mock.patch.multiple(
            image_sanitize,
            _MAX_DECODED_PIXELS=64 * 48 - 1,
            _MAX_DECODED_BOXED_PIXELS=64 * 48 - 1,
        ):
            for name, data, kind in (
                ("a.jpg", make_jpeg(), b"\xff\xda"),
                ("a.png", make_png(), b"IDAT"),
                ("a.webp", make_webp(), b"VP8L"),
            ):
                with self.subTest(name):
                    out = self._not_decoded(data, name, logged=name != "a.webp")
                    # The picture data is the one that came in: not written again.
                    start = data.index(kind)
                    self.assertIn(data[start : start + 24], out)
            f = _file("a.heic", heic)
            with mock.patch(
                "origin.views.utils.image_sanitize._clean_heif_picture",
                side_effect=AssertionError("decoded"),
            ):
                self.assertTrue(strip_image_metadata(f))
            self.assertEqual(len(_read(f)), len(heic))

    def test_a_picture_of_that_size_exactly_is_written_again(self):
        data = make_jpeg(orientation=6)
        with mock.patch("origin.views.utils.image_sanitize._MAX_DECODED_PIXELS", 64 * 48):
            f = _file("a.jpg", data)
            self.assertTrue(strip_image_metadata(f))
        with Image.open(io.BytesIO(_read(f))) as im:
            self.assertEqual(im.size, (48, 64))  # the pixels are turned

    def test_one_whose_blocks_cannot_be_taken_out_is_kept_as_uploaded(self):
        flood = b"\xff\xfe\x00\x02" * image_chunks._MAX_CHUNKS
        jpeg = make_jpeg()
        side = 10_400
        for label, name, data in (
            # More segments than are read.
            ("JPEG", "a.jpg", claim_jpeg_size(jpeg[:2] + flood + jpeg[2:], side=side)),
            # No end chunk.
            ("PNG", "a.png", claim_png_size(make_png(), side=side)[:-12]),
        ):
            with self.subTest(label):
                self.assertIsNone(image_sanitize._WITHOUT_DECODING[label](data))
                self._kept_without_decoding(data, name)

    def test_a_heic_whose_blocks_cannot_be_taken_out_is_kept_as_uploaded(self):
        data = make_heic(1, primary=0)
        with (
            mock.patch("origin.views.utils.image_sanitize._MAX_DECODED_BOXED_PIXELS", 1),
            mock.patch("origin.views.utils.image_sanitize.blank_heif_metadata", return_value=None),
        ):
            with mock.patch.dict(
                "origin.views.utils.image_sanitize._WITHOUT_DECODING",
                {"HEIF": mock.Mock(return_value=None)},
            ):
                with mock.patch(
                    "origin.views.utils.image_sanitize._clean_heif_picture",
                    side_effect=AssertionError("decoded"),
                ) as decode:
                    self._kept_without_decoding(data, "a.heic")
        decode.assert_not_called()

    def _kept_without_decoding(self, data: bytes, name: str) -> None:
        f = _file(name, data)
        load = ImageFile.ImageFile.load
        with mock.patch.object(
            ImageFile.ImageFile, "load", autospec=True, side_effect=load
        ) as seen:
            with self.assertLogs(_LOGGER, level="WARNING") as said:
                self.assertFalse(strip_image_metadata(f))
        seen.assert_not_called()
        self.assertIn("_TooLargeToDecode", said.output[0])
        self.assertEqual(_read(f), data)


def _two_colours(orientation: int | None = None, **kwargs) -> bytes:
    """A 64x32 WebP, red on the left and blue on the right."""
    picture = Image.new("RGB", (64, 32), (220, 0, 0))
    picture.paste((0, 0, 220), (32, 0, 64, 32))
    return _save(picture, "WEBP", exif=_exif(orientation), xmp=_XMP, **kwargs)


def _picture_chunks(data: bytes) -> list[bytes]:
    chunks = image_chunks._webp_file_chunks(data)
    return [bytes(c) for kind, c in chunks if kind in (b"VP8 ", b"VP8L", b"ALPH")]


class WebpTests(SimpleTestCase):
    """A WebP takes far more memory to decode than the other formats."""

    def _clean(self, data: bytes) -> bytes:
        f = _file("a.webp", data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        self.assertEqual(f.size, len(out))
        return out

    def _not_decoded(self, data: bytes) -> bytes:
        with mock.patch.object(Image, "open", side_effect=AssertionError("decoded")):
            return self._clean(data)

    def test_an_upright_one_is_not_decoded(self):
        see_through = Image.new("RGBA", (64, 32), (220, 0, 0, 90))
        for label, data in (
            ("lossy", _two_colours()),
            ("lossless", _two_colours(lossless=True)),
            ("tagged upright", _two_colours(1)),
            ("with alpha", _save(see_through, "WEBP", exif=_exif(), xmp=_XMP)),
            ("large", claim_webp_size(make_webp(), side=7_000)),
        ):
            with self.subTest(label):
                out = self._not_decoded(data)
                self.assertEqual(_picture_chunks(out), _picture_chunks(data))
                self.assertNotIn(b"EXIF", out)
                self.assertNotIn(b"XMP ", out)

    def test_a_turned_one_is_written_upright(self):
        # Browsers do not apply the orientation tag of a WebP.
        out = self._clean(_two_colours(6, lossless=True))
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.size, (32, 64))
            self.assertNotIn(_ORIENTATION, im.getexif())
            red, _, blue = im.convert("RGB").getpixel((16, 4))
            self.assertGreater(red, 150)
            self.assertLess(blue, 100)

    def test_a_large_turned_one_is_not_decoded_and_keeps_the_tag(self):
        data = _two_colours(6)
        with mock.patch("origin.views.utils.image_sanitize._MAX_DECODED_WEBP_PIXELS", 64 * 32 - 1):
            with mock.patch.object(
                ImageFile.ImageFile, "load", side_effect=AssertionError("decoded")
            ):
                with self.assertLogs(_LOGGER, level="INFO"):
                    out = self._clean(data)
        self.assertEqual(_picture_chunks(out), _picture_chunks(data))
        self.assertEqual(_tags(out), {_ORIENTATION: 6})

    def test_the_size_that_is_still_written_anew(self):
        # A 12 megapixel camera picture is, one of 16 megapixels is not.
        self.assertGreaterEqual(image_sanitize._MAX_DECODED_WEBP_PIXELS, 4096 * 3072)
        self.assertLess(image_sanitize._MAX_DECODED_WEBP_PIXELS, 4608 * 3456)

    def test_one_whose_chunks_do_not_parse_is_written_anew(self):
        with mock.patch("origin.views.utils.image_sanitize.strip_webp", return_value=None):
            out = self._clean(_two_colours())
        self.assertNotIn(b"EXIF", out)

    def test_a_large_one_whose_chunks_do_not_parse_is_not_decoded(self):
        data = _two_colours()
        f = _file("a.webp", data)
        with mock.patch("origin.views.utils.image_sanitize.strip_webp", return_value=None):
            with mock.patch(
                "origin.views.utils.image_sanitize._MAX_DECODED_WEBP_PIXELS", 64 * 32 - 1
            ):
                with mock.patch.object(
                    ImageFile.ImageFile, "load", side_effect=AssertionError("decoded")
                ):
                    with self.assertLogs(_LOGGER, level="WARNING") as said:
                        self.assertFalse(strip_image_metadata(f))
        self.assertIn("_TooLargeToDecode", said.output[0])
        self.assertEqual(_read(f), data)


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class LargeUploadTests(BaseAPITestCase):
    def test_a_very_large_photo_as_an_avatar_is_stored_clean(self):
        self.authenticate(self.user)
        data = claim_jpeg_size(make_jpeg(orientation=6))
        res = self.client.put(
            reverse("update_user_profile_image"),
            {"user_profile_image": SimpleUploadedFile("me.jpg", data, "image/jpeg")},
            format="multipart",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.user.refresh_from_db()
        with self.user.profile_image_url.open("rb") as stored:
            out = stored.read()
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        self.assertEqual(_tags(out), {_ORIENTATION: 6})
