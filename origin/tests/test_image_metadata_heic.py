"""A still HEIC is cleaned where it is, without being decoded or written anew (MIP-3848).

Every file here is made up; "SecretPhone" stands for a camera.
"""

import io
import struct
import tracemalloc
from unittest import mock

from django.test import SimpleTestCase
from PIL import Image, ImageFile

from origin.picture_decode import process
from origin.views.utils import image_sanitize
from origin.views.utils.image_heif import _boxes, blank_heif_metadata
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
# One slice of a picture, with its length before it.
_PICTURE = b"\x00\x00\x00\x04\x28\x01PI"


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + kind + payload


def _ispe(width: int, height: int) -> bytes:
    return _box(b"ispe", bytes(4) + struct.pack(">II", width, height))


def _coding(sets: bytes = b"", arrays: int = 0) -> bytes:
    """An `hvcC` property with `arrays` arrays, which are in `sets`."""
    return _box(b"hvcC", bytes(21) + bytes((3, arrays)) + sets)


def _grid(width: int = 64, height: int = 64, rows: int = 1, columns: int = 1) -> bytes:
    return bytes((0, 0, rows - 1, columns - 1)) + struct.pack(">HH", width, height)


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
    references: tuple[tuple[bytes, int, int | tuple[int, ...]], ...] = (),
    held: dict[int, bytes] | None = None,
    has: dict[int, tuple[int, ...]] | None = None,
    coding: bytes = _coding(),
    places_end: bytes = b"",
) -> bytes:
    """A made-up HEIF with an item for each of `kinds`, the first one the primary
    picture, with `unused` before, between and after their bytes. An item is eight bytes,
    or what `held` has for its number. `name` and `text` are written after the type of
    each item, `extra` beside the boxes of `meta`. Items are numbered from 1, or by
    `numbers`; one in `empty` is listed with no fixed place, one in `hidden` is not shown,
    the first one is made of those in `tiles`, and `references` are `(type, from, to)`.
    Properties 1 and 2 are a size of 64 by 64 and `coding`, then come `properties`; an
    item has the first two, or those that `has` lists for its number."""
    numbers = numbers or tuple(range(1, len(kinds) + 1))
    payloads = [
        (held or {}).get(number, _grid() if kind == b"grid" else _PICTURE)
        for number, kind in zip(numbers, kinds)
    ]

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
        at = start + len(unused)
        for number, payload in zip(numbers, payloads):
            length = 0 if number in empty else len(payload)
            places += struct.pack(">HHHII", number, 0, 1, at, length)
            at += len(payload) + len(unused)
        places += places_end
        iloc = _box(b"iloc", bytes(4) + b"\x44\0" + struct.pack(">H", len(kinds)) + places)
        hdlr = _box(b"hdlr", bytes(8) + b"pict" + bytes(12) + handler + b"\0")
        pitm = _box(b"pitm", bytes(4) + struct.pack(">H", numbers[0]))
        listed = b"".join(
            _box(kind, struct.pack(f">HH{len(to)}H", item, len(to), *to))
            for kind, item, to in (
                *([(b"dimg", numbers[0], tiles)] if tiles else []),
                *(
                    (kind, item, to if isinstance(to, tuple) else (to,))
                    for kind, item, to in references
                ),
            )
        )
        iref = _box(b"iref", bytes(4) + listed) if listed else b""
        ipma = b""
        for number in numbers:
            indexes = (has or {}).get(number, (1, 2))
            ipma += struct.pack(">HB", number, len(indexes)) + bytes(indexes)
        iprp = _box(
            b"iprp",
            _box(b"ipco", _ispe(64, 64) + coding + properties)
            + _box(b"ipma", bytes(4) + struct.pack(">I", len(numbers)) + ipma),
        )
        meta = _box(b"meta", bytes(4) + hdlr + pitm + iinf + iloc + iref + iprp + extra)
        return _box(b"ftyp", b"heic" + bytes(4) + b"mif1heic") + meta

    head = build(len(build(0)) + 8)
    return head + _box(b"mdat", unused + b"".join(payload + unused for payload in payloads))


def _content(data: bytes, *kinds: bytes) -> bytes:
    """What the box at the path `kinds` holds."""
    for kind in kinds:
        data = next(data[at:end] for name, _, at, end in _boxes(data, 0, len(data)) if name == kind)
        if kind == b"meta":
            data = data[4:]
    return data


class HeicInPlaceTests(SimpleTestCase):
    def _clean_without_decoding(self, data: bytes) -> bytes:
        f = _file("a.heic", data)
        with (
            mock.patch.object(ImageFile.ImageFile, "load", side_effect=AssertionError("decoded")),
            mock.patch.object(process, "decode", side_effect=AssertionError("written anew")),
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
            ("a second ftyp box", _heic(b"hvc1") + _box(b"ftyp", b"SecretNote")),
            ("bytes after the places", _heic(b"hvc1", places_end=b"SecretNote")),
            ("another kind of group", _heic(b"hvc1", extra=_box(b"grpl", b"SecretNote"))),
            (
                "bytes after a group",
                _heic(b"hvc1", extra=_box(b"grpl", _box(b"altr", bytes(12) + b"SecretNote"))),
            ),
        ):
            with self.subTest(label):
                self.assertIsNone(blank_heif_metadata(data, known_only=True))

    def test_a_property_holds_only_what_it_is_for(self):
        for label, one in (
            ("a size", _box(b"ispe", bytes(12) + b"SecretNote")),
            ("a turn", _box(b"irot", b"\x01SecretNote")),
            ("bits", _box(b"pixi", bytes(4) + b"\x01\x08SecretNote")),
            ("a colour type", _box(b"colr", b"textSecretNote")),
            ("colour numbers", _box(b"colr", b"nclx" + bytes(7) + b"SecretNote")),
            ("a use", _box(b"auxC", bytes(4) + b"urn:a\0SecretNote")),
            ("a unit that is no parameter set", _coding(b"\x27\0\x01\0\x04\x4e\x01\x05S", 1)),
            ("bytes after the parameter sets", _coding(b"SecretNote")),
        ):
            with self.subTest(label):
                data = _heic(b"hvc1", properties=one)
                self.assertIsNone(blank_heif_metadata(data, known_only=True))
        for label, one in (
            ("a size", _ispe(64, 64)),
            ("a turn", _box(b"irot", b"\x01")),
            ("bits", _box(b"pixi", bytes(4) + b"\x03\x08\x08\x08")),
            ("a colour profile", _box(b"colr", b"profPROFILE")),
            ("colour numbers", _box(b"colr", b"nclx" + bytes(7))),
            ("a use", _box(b"auxC", bytes(4) + b"urn:a\0")),
            ("a parameter set", _coding(b"\x20\0\x01\0\x02\x40\x01", 1)),
        ):
            with self.subTest(f"{label} alone"):
                data = _heic(b"hvc1", properties=one)
                self.assertIsNotNone(blank_heif_metadata(data, known_only=True))

    def test_a_picture_holds_only_its_slices(self):
        note = b"\0\0\0\x0d\x4e\x01\x05SecretNote"
        two = _heic(b"hvc1", held={1: _PICTURE * 2})
        self.assertIsNotNone(blank_heif_metadata(two, known_only=True))
        for label, data in (
            ("a message before", _heic(b"hvc1", held={1: note + _PICTURE})),
            ("a message after", _heic(b"hvc1", held={1: _PICTURE + note})),
            ("bytes after", _heic(b"hvc1", held={1: _PICTURE + b"abc"})),
            ("an empty unit", _heic(b"hvc1", held={1: _PICTURE + bytes(4)})),
            ("no coding", _heic(b"hvc1", has={1: (1,)})),
            ("a JPEG", _heic(b"hvc1", b"jpeg")),
        ):
            with self.subTest(label):
                self.assertIsNone(blank_heif_metadata(data, known_only=True))

    def test_a_grid_is_made_of_exactly_the_tiles_it_shows(self):
        wide = {"properties": _ispe(100, 64), "has": {1: (3,)}, "hidden": (2, 3)}
        shown = _heic(
            b"grid", b"hvc1", b"hvc1", tiles=(2, 3), held={1: _grid(100, 64, columns=2)}, **wide
        )
        self.assertIsNotNone(blank_heif_metadata(shown, known_only=True))
        for label, data in (
            ("bytes after", _heic(b"grid", b"hvc1", tiles=(2,), held={1: _grid() + b"Secret"})),
            ("a tile too many", _heic(b"grid", b"hvc1", b"hvc1", tiles=(2, 3))),
            (
                "a tile outside",
                _heic(b"grid", b"hvc1", b"hvc1", tiles=(2, 3), held={1: _grid(columns=2)}),
            ),
            ("a tile that is not there", _heic(b"grid", tiles=(9,))),
        ):
            with self.subTest(label):
                self.assertIsNone(blank_heif_metadata(data, known_only=True))

    def test_a_hidden_picture_belongs_to_one_that_is_shown(self):
        for kind in (b"thmb", b"auxl"):
            data = _heic(b"hvc1", b"hvc1", hidden=(2,), references=((kind, 2, 1),))
            self.assertIsNotNone(blank_heif_metadata(data, known_only=True))
        for label, data in (
            (
                "of another hidden one",
                _heic(
                    *(b"hvc1",) * 3,
                    hidden=(2, 3),
                    references=((b"thmb", 2, 3), (b"thmb", 3, 2)),
                ),
            ),
            (
                "the source of a coded one",
                _heic(b"hvc1", b"hvc1", hidden=(2,), references=((b"dimg", 1, 2),)),
            ),
            (
                "of another shape",
                _heic(
                    b"hvc1",
                    b"hvc1",
                    properties=_ispe(64, 32),
                    has={2: (3, 2)},
                    references=((b"thmb", 2, 1),),
                ),
            ),
        ):
            with self.subTest(label):
                self.assertIsNone(blank_heif_metadata(data, known_only=True))

    def test_a_cropped_photo_is_stored_as_it_is_shown(self):
        plain = _save(Image.effect_noise((256, 256), 80).convert("RGB"), "HEIF")
        picture = _content(plain, b"mdat")
        coding = _content(plain, b"meta", b"iprp", b"ipco", b"hvcC")
        crop = _box(b"clap", struct.pack(">8I", 32, 1, 16, 1, 0, 1, 0, 1))
        data = _heic(
            b"hvc1",
            held={1: picture},
            coding=_box(b"hvcC", coding),
            properties=_ispe(256, 256) + crop,
            has={1: (3, 2, 4)},
        )
        f = _file("a.heic", data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.size, (32, 16))
        self.assertNotIn(picture, out)

    def test_the_padding_of_an_encoder_is_known(self):
        for size in ((64, 32), (131, 97), (20, 300), (132, 98)):
            with self.subTest(size):
                data = _save(Image.new("RGB", size, (9, 99, 9)), "HEIF")
                self.assertIsNotNone(blank_heif_metadata(data, known_only=True))
        for label, crop in (
            ("two pixels", struct.pack(">8I", 98, 1, 100, 1, 0, 1, 0, 1)),
            ("a height", struct.pack(">8I", 100, 1, 50, 1, 0, 1, 0, 1)),
            ("a fraction", struct.pack(">8I", 100, 2, 100, 1, 0, 1, 0, 1)),
        ):
            with self.subTest(label):
                data = _heic(
                    b"hvc1",
                    properties=_ispe(100, 100) + _box(b"clap", crop),
                    has={1: (3, 2, 4)},
                )
                self.assertIsNone(blank_heif_metadata(data, known_only=True))

    def test_lists_that_are_very_long_or_cut_off_are_not_known(self):
        many = struct.pack(">HH", 1, 60_000) + bytes(120_000)
        for label, extra in (
            ("references", _box(b"iref", bytes(4) + _box(b"cdsc", many) * 2)),
            ("a group", _box(b"grpl", _box(b"altr", bytes(8) + b"\xff" * 4))),
        ):
            with self.subTest(label):
                data = _heic(b"hvc1", extra=extra)
                self.assertIsNone(blank_heif_metadata(data, known_only=True))
        numbers = tuple(range(1, 1001))
        data = _heic(*(b"hvc1",) * 1000, numbers=numbers, has=dict.fromkeys(numbers, (1, 2) * 60))
        self.assertIsNone(blank_heif_metadata(data, known_only=True))
        data = _heic(b"hvc1", properties=_box(b"irot", b"\0") * 2000)
        self.assertIsNone(blank_heif_metadata(data, known_only=True))
        for label, coding in (
            ("parameter sets", _coding(b"\x20\x01\0" + b"\0\x02\x40\x01" * 256, 1)),
            ("arrays of them", _coding(b"\x20\0\x01\0\x02\x40\x01" * 9, 9)),
        ):
            with self.subTest(label):
                data = _heic(b"hvc1", properties=coding)
                self.assertIsNone(blank_heif_metadata(data, known_only=True))
        empty = _box(b"pitm", bytes(6)) + _box(b"iloc", bytes(8)) + _box(b"iinf", b"")
        data = _box(b"ftyp", b"heic" + bytes(4)) + _box(b"meta", bytes(4) + empty)
        self.assertIsNone(blank_heif_metadata(data, known_only=True))

    def test_an_item_with_many_empty_strings_is_read_at_once(self):
        data = _heic(b"hvc1", text=bytes(8_000_000))
        tracemalloc.start()
        try:
            self.assertIsNotNone(blank_heif_metadata(data, known_only=True))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 5 * len(data))

    def test_boxes_beside_the_known_ones_do_not_count(self):
        for label, data in (
            ("a box in the meta box", _heic(b"hvc1", extra=_box(b"abcd", b"SecretNote"))),
            ("a box beside it", _heic(b"hvc1") + _box(b"abcd", b"SecretNote")),
            ("bytes after the last box", _heic(b"hvc1") + b"Secret"),
        ):
            with self.subTest(label):
                out = blank_heif_metadata(data, known_only=True)
                self.assertNotIn(b"Secret", out)
                self.assertEqual(out.count(_PICTURE), 1)

    def test_such_a_file_is_written_anew(self):
        data = make_heic(1, primary=0)
        f = _file("a.heic", data)
        with (
            mock.patch.object(image_sanitize, "blank_heif_metadata", return_value=None),
            mock.patch.object(process, "decode", wraps=process.decode) as anew,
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
        self.assertEqual(_read(f).count(_PICTURE), 1)
