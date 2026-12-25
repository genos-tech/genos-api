"""A still HEIC is cleaned where it is, without being decoded or written anew (MIP-3848).

Every file here is made up; "SecretPhone" stands for a camera.
"""

import io
import struct
from unittest import mock

from django.test import SimpleTestCase
from PIL import Image, ImageFile

from origin.views.utils import image_sanitize
from origin.views.utils.image_heif import blank_heif_metadata
from origin.views.utils.image_sanitize import strip_image_metadata

from .test_image_metadata_frames import (
    _MAKE,
    _SECRETS,
    _exif,
    _file,
    _read,
    _save,
    make_heic,
)

_LOGGER = "origin.views.utils.image_sanitize"
_PICTURE = b"PICTURE."


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + kind + payload


def _heic(
    *kinds: bytes,
    name: bytes = b"",
    text: bytes = b"",
    properties: bytes = b"",
    extra: bytes = b"",
    handler: bytes = b"",
    unused: bytes = b"",
    empty: tuple[int, ...] = (),
    numbers: tuple[int, ...] = (),
    hidden: tuple[int, ...] = (),
    tiles: tuple[int, ...] = (),
) -> bytes:
    """A made-up HEIF with an item of eight bytes for each of `kinds`, the first one the
    primary picture, with `unused` before, between and after their bytes. `name` and
    `text` are written after the type of each item, `extra` beside the boxes of `meta`.
    Items are numbered from 1, or by `numbers`; one in `empty` is listed with no fixed
    place, one in `hidden` is not shown, and the first one is made of those in `tiles`."""
    numbers = numbers or tuple(range(1, len(kinds) + 1))

    def build(start: int) -> bytes:
        infe = b"".join(
            _box(
                b"infe",
                bytes((2, 0, 0, number in hidden))
                + struct.pack(">HH", number, 0)
                + kind
                + name
                + b"\0"
                + (b"application/rdf+xml\0" if kind == b"mime" else b"")
                + text,
            )
            for number, kind in zip(numbers, kinds)
        )
        iinf = _box(b"iinf", bytes(4) + struct.pack(">H", len(kinds)) + infe)
        places = b""
        for index, number in enumerate(numbers):
            at = start + len(unused) + index * (len(_PICTURE) + len(unused))
            length = 0 if number in empty else len(_PICTURE)
            places += struct.pack(">HHHII", number, 0, 1, at, length)
        iloc = _box(b"iloc", bytes(4) + b"\x44\0" + struct.pack(">H", len(kinds)) + places)
        hdlr = _box(b"hdlr", bytes(8) + b"pict" + bytes(12) + handler + b"\0")
        pitm = _box(b"pitm", bytes(4) + struct.pack(">H", numbers[0]))
        iref = b""
        if tiles:
            listed = struct.pack(f">HH{len(tiles)}H", numbers[0], len(tiles), *tiles)
            iref = _box(b"iref", bytes(4) + _box(b"dimg", listed))
        iprp = _box(b"iprp", _box(b"ipco", properties)) if properties else b""
        meta = _box(b"meta", bytes(4) + hdlr + pitm + iinf + iloc + iref + iprp + extra)
        return _box(b"ftyp", b"heic" + bytes(4)) + meta

    head = build(len(build(0)) + 8)
    return head + _box(b"mdat", unused + b"".join(_PICTURE + unused for _ in kinds))


class HeicInPlaceTests(SimpleTestCase):
    def _clean_without_decoding(self, data: bytes) -> bytes:
        f = _file("a.heic", data)
        with (
            mock.patch.object(ImageFile.ImageFile, "load", side_effect=AssertionError("decoded")),
            mock.patch.object(
                image_sanitize, "_reencode_heif", side_effect=AssertionError("written anew")
            ),
            self.assertNoLogs(_LOGGER, level="INFO"),
        ):
            self.assertTrue(strip_image_metadata(f))
        self.assertEqual(f.size, len(data))
        return _read(f)

    def _pictures(self, data: bytes):
        with Image.open(io.BytesIO(data)) as im:
            primary = im.tell()
            seen = []
            for index in range(im.n_frames):
                im.seek(index)
                im.load()
                seen.append((im.size, im.tobytes()))
                self.assertEqual(dict(im.getexif()), {})
                self.assertFalse((im.info.get("xmp") or b"").strip())
            return primary, seen

    def test_a_photo_is_neither_decoded_nor_written_anew(self):
        data = make_heic(2, primary=1)
        out = self._clean_without_decoding(data)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        with Image.open(io.BytesIO(data)) as im:
            before = []
            for index in range(im.n_frames):
                im.seek(index)
                im.load()
                before.append((im.size, im.tobytes()))
        primary, pictures = self._pictures(out)
        self.assertEqual(primary, 1)
        self.assertEqual(pictures, before)

    def test_a_turned_photo_is_shown_as_before(self):
        image = Image.new("RGB", (64, 32), (200, 30, 30))
        image.info["exif"] = _exif(6)
        data = _save(image, "HEIF")
        out = self._clean_without_decoding(data)
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.size, (32, 64))
            self.assertNotIn(_MAKE, im.getexif())

    def test_bytes_that_no_picture_uses_are_emptied(self):
        data = _heic(b"hvc1", b"hvc1", unused=b"SecretPhone")
        out = self._clean_without_decoding(data)
        self.assertNotIn(b"SecretPhone", out)
        self.assertEqual(out.count(_PICTURE), 2)

    def test_the_names_of_items_are_emptied(self):
        data = _heic(b"hvc1", name=b"SecretPlace")
        out = self._clean_without_decoding(data)
        self.assertNotIn(b"SecretPlace", out)
        self.assertIn(b"hvc1" + b" " * len(b"SecretPlace") + b"\0", out)

    def test_times_and_descriptions_among_the_properties_are_emptied(self):
        properties = b"".join(
            _box(kind, bytes(4) + b"SecretNote") for kind in (b"altt", b"crtt", b"mdft")
        )
        out = self._clean_without_decoding(_heic(b"hvc1", properties=properties))
        self.assertNotIn(b"SecretNote", out)

    def test_a_handler_name_is_emptied(self):
        out = self._clean_without_decoding(_heic(b"hvc1", handler=b"SecretPhone"))
        self.assertNotIn(b"SecretPhone", out)

    def test_a_hidden_picture_that_another_is_made_of_is_known(self):
        data = _heic(b"grid", b"hvc1", hidden=(2,), tiles=(2,))
        self.assertIsNotNone(blank_heif_metadata(data, known_only=True))

    def test_a_file_with_a_part_that_is_not_known_is_not_taken_as_clean(self):
        self.assertIsNotNone(blank_heif_metadata(_heic(b"hvc1", b"mime"), known_only=True))
        for label, data in (
            ("an item of another type", _heic(b"hvc1", b"abcd")),
            ("an item with an address", _heic(b"hvc1", b"uri ", text=b"SecretPlace\0")),
            ("text after a name", _heic(b"hvc1", text=b"SecretPlace\0")),
            ("a picture with no fixed place", _heic(b"hvc1", b"hvc1", empty=(2,))),
            ("an item number used twice", _heic(b"Exif", b"hvc1", numbers=(1, 1))),
            ("a hidden picture that nothing uses", _heic(b"hvc1", b"hvc1", hidden=(2,))),
            ("another property", _heic(b"hvc1", properties=_box(b"abcd", b"SecretNote"))),
            ("bytes that are no box", _heic(b"hvc1", extra=b"Secret")),
            ("a box of the same type twice", _heic(b"hvc1", extra=_box(b"idat", b"x") * 2)),
            ("an address for the data", _heic(b"hvc1", extra=_box(b"dinf", b"SecretPlace"))),
            ("a second meta box", _heic(b"hvc1") + _box(b"meta", bytes(4))),
        ):
            with self.subTest(label):
                self.assertIsNone(blank_heif_metadata(data, known_only=True))

    def test_such_a_file_is_written_anew(self):
        data = make_heic(1, primary=0)
        f = _file("a.heic", data)
        with (
            mock.patch.object(image_sanitize, "blank_heif_metadata", return_value=None),
            mock.patch.object(
                image_sanitize, "_reencode_heif", wraps=image_sanitize._reencode_heif
            ) as anew,
        ):
            self.assertTrue(strip_image_metadata(f))
        anew.assert_called_once()
        for secret in _SECRETS:
            self.assertNotIn(secret, _read(f))

    def test_such_a_file_that_cannot_be_decoded_is_still_cleaned(self):
        data = _heic(b"hvc1", b"abcd", b"mime")
        f = _file("a.heic", data)
        with self.assertLogs(_LOGGER, level="INFO"):
            self.assertTrue(strip_image_metadata(f))
        self.assertEqual(_read(f).count(_PICTURE), 2)
