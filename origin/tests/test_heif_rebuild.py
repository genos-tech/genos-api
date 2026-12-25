"""What a stored AVIF or HEIC holds: its pictures as they are shown, and nothing else
(MIP-3876).

Every file here is made up; "Secret" stands for what a person did not mean to share.
"""

import io
import struct
import time
import tracemalloc
from unittest import mock

from django.test import SimpleTestCase
from PIL import Image

from origin.views.utils import image_sanitize
from origin.views.utils.heif_rebuild import (
    PictureShownInPart,
    _File,
    coded_size,
    rebuild_still,
    shown_part,
)
from origin.views.utils.image_heif import _boxes, blank_heif_metadata
from origin.views.utils.image_sanitize import detect_format, strip_image_metadata

from .test_image_metadata_frames import _file, _read, _save
from .test_image_metadata_heic import _PICTURE, _box, _coding, _grid, _heic, _ispe
from .test_image_metadata_large import _scan, make_avif, make_jpeg

# AV1 units, each with its length: settings, a picture, and a message.
_SETTINGS = b"\x0a\x01S"
_AV1 = b"\x12\0" + _SETTINGS + b"\x32\x04AV1P"
_AV1_NOTE = b"\x2a\x0a" + b"SecretNote"
_HEVC_NOTE = b"\0\0\0\x0d\x4e\x01\x05SecretNote"
_HALF = _box(b"clap", struct.pack(">IIIIiIiI", 32, 1, 64, 1, -16, 1, 0, 1))
_JPEG = make_jpeg()


def _av1_coding(units: bytes = b"") -> bytes:
    return _box(b"av1C", b"\x81\0\x0c\0" + units)


def _still(kind: str, *others: bytes, picture: bytes | None = None, **kwargs) -> bytes:
    """A made-up file of the `kind` whose first item is a coded picture."""
    if kind == "HEIF":
        held = {1: picture or _PICTURE, **kwargs.pop("held", {})}
        return _heic(b"hvc1", *others, held=held, **kwargs)
    kwargs.setdefault("coding", _av1_coding())
    held = {number: _AV1 for number, other in enumerate(others, 2) if other == b"av01"}
    held |= {1: picture or _AV1, **kwargs.pop("held", {})}
    data = _heic(b"av01", *others, held=held, **kwargs)
    return data[:8] + b"avif" + data[12:16] + b"mif1avif" + data[24:]


def _coded(kind: str) -> bytes:
    return b"hvc1" if kind == "HEIF" else b"av01"


def _bytes(kind: str) -> bytes:
    return _PICTURE if kind == "HEIF" else _AV1


class ShownPicturesOnlyTests(SimpleTestCase):
    """Files that no decoder here reads."""

    def _clean(self, kind: str, data: bytes) -> bytes:
        self.assertEqual(detect_format(data[:256]), kind)
        f = _file("a.heic" if kind == "HEIF" else "a.avif", data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertEqual(f.size, len(out))
        self.assertEqual(detect_format(out[:256]), kind)
        self.assertNotIn(b"Secret", out)
        _File(out).build()  # it can be read
        return out

    def _each(self, *cases):
        for kind in ("HEIF", "AVIF"):
            for label, make in cases:
                with self.subTest(label, kind=kind):
                    yield kind, make

    def test_a_small_jpeg_inside_is_not_stored(self):
        self.assertIn(b"SecretPhone", _JPEG, "the fixture")
        for kind, _ in self._each(("a thumbnail", None)):
            data = _still(
                kind, b"jpeg", held={2: _JPEG}, hidden=(2,), references=((b"thmb", 2, 1),)
            )
            out = self._clean(kind, data)
            self.assertIn(_bytes(kind), out)
            self.assertNotIn(b"\xff\xd8\xff", out)

    def test_a_main_picture_that_is_a_jpeg_keeps_its_picture_data(self):
        out = rebuild_still(_heic(b"jpeg", held={1: _JPEG}))
        self.assertNotIn(b"Secret", out)
        self.assertIn(_scan(_JPEG), out)

    def test_a_picture_shown_in_part_is_refused(self):
        for kind, _ in self._each(("half", None)):
            data = _still(kind, properties=_ispe(128, 64) + _HALF, has={1: (3, 2, 4)})
            f = _file("a.heic" if kind == "HEIF" else "a.avif", data)
            with self.assertRaises(PictureShownInPart):
                strip_image_metadata(f)

    def test_the_parts_of_a_picture_shown_in_part_are_left_out(self):
        for kind, _ in self._each(("tiles", None)):
            coding = _coding() if kind == "HEIF" else _av1_coding()
            for hidden in ((), (2,)):
                data = _heic(
                    b"grid",
                    _coded(kind),
                    coding=coding,
                    held={1: _grid(128, 64), 2: _bytes(kind)},
                    hidden=hidden,
                    tiles=(2,),
                    properties=_ispe(128, 64) + _HALF,
                    has={1: (3, 4), 2: (3, 2)},
                )
                with self.assertRaises(PictureShownInPart):
                    rebuild_still(data)

    def test_a_few_pixels_that_an_encoder_adds_are_no_crop(self):
        clap = _box(b"clap", struct.pack(">IIIIiIiI", 124, 1, 120, 1, -2, 1, -4, 1))
        for kind, _ in self._each(("padding", None)):
            data = _still(kind, properties=_ispe(128, 128) + clap, has={1: (3, 2, 4)})
            out = self._clean(kind, data)
            self.assertIn(_bytes(kind), out)
            self.assertIn(clap, out)

    def test_the_picture_data_holds_only_the_picture(self):
        for kind, note, coding in (
            ("HEIF", _HEVC_NOTE, _coding(b"\x27\0\x01\0\x0d\x4e\x01\x05SecretNote", 1)),
            ("HEIF", _HEVC_NOTE, _coding(b"\x20\0\x01\0\x0d\x4e\x01\x05SecretNote", 1)),
            ("AVIF", _AV1_NOTE, _av1_coding(_SETTINGS + _AV1_NOTE)),
            ("AVIF", b"\x7a\x0a" + b"SecretNote", _av1_coding(_SETTINGS + b"\x7a\x06Secret")),
        ):
            with self.subTest(kind):
                picture = _bytes(kind)
                out = self._clean(kind, _still(kind, picture=picture + note))
                self.assertIn(picture, out)
                out = self._clean(kind, _still(kind, picture=note + picture))
                self.assertIn(picture, out)
                out = self._clean(kind, _still(kind, coding=coding))
                self.assertIn(picture, out)

    def test_pictures_that_are_not_shown_are_not_stored(self):
        for kind, make in self._each(
            ("nothing uses it", {"hidden": (2,)}),
            ("a source", {"hidden": (2,), "references": ((b"dimg", 1, 2),)}),
            (
                "a thumbnail of another shape",
                {
                    "references": ((b"thmb", 2, 1),),
                    "properties": _ispe(64, 32),
                    "has": {2: (3, 2)},
                },
            ),
        ):
            note = _PICTURE[:-2] + b"!!" if kind == "HEIF" else _AV1[:-2] + b"!!"
            data = _still(kind, _coded(kind), held={2: note}, **make)
            out = self._clean(kind, data)
            self.assertIn(_bytes(kind), out)
            self.assertNotIn(note, out)

    def test_a_grid_keeps_only_the_tiles_it_shows(self):
        for kind, _ in self._each(("tiles", None)):
            coded = _coded(kind)
            tiles = {n: _bytes(kind)[:-1] + bytes((n,)) for n in range(2, 7)}
            for label, columns, kept in (("too many", 2, (2, 3)), ("outside", 4, (2, 3))):
                with self.subTest(label):
                    data = _heic(
                        b"grid",
                        *(coded,) * 5,
                        coding=_coding() if kind == "HEIF" else _av1_coding(),
                        properties=_ispe(100, 64),
                        has={1: (3,)},
                        hidden=(2, 3, 4, 5, 6),
                        tiles=(2, 3, 4, 5, 6),
                        held={1: _grid(100, 64, columns=columns) + b"Secret", **tiles},
                    )
                    out = rebuild_still(data)
                    self.assertNotIn(b"Secret", out)
                    for number, tile in tiles.items():
                        self.assertEqual(tile in out, number in kept)
                    self.assertIn(_grid(100, 64, columns=2), out)
                    self.assertIsNotNone(blank_heif_metadata(out, known_only=True))

    def test_nothing_is_stored_beside_what_is_known(self):
        note = b"SecretNote"
        for kind, make in self._each(
            ("after a size", {"properties": _box(b"ispe", _ispe(64, 64)[8:] + note)}),
            ("after a turn", {"properties": _box(b"irot", b"\x01" + note)}),
            ("after bits", {"properties": _box(b"pixi", bytes(4) + b"\x01\x08" + note)}),
            ("after colours", {"properties": _box(b"colr", b"nclx" + bytes(7) + note)}),
            ("in a colour type", {"properties": _box(b"colr", b"text" + note)}),
            ("after a use", {"properties": _box(b"auxC", bytes(4) + b"urn:a\0" + note)}),
            ("in another property", {"properties": _box(b"abcd", note)}),
            ("in a name", {"name": note}),
            ("after a name", {"text": note + b"\0"}),
            ("after the places", {"places_end": note}),
            ("in a group", {"extra": _box(b"grpl", _box(b"altr", bytes(12) + note))}),
            ("in an address", {"extra": _box(b"dinf", note)}),
            ("in no box", {"extra": note}),
            ("in the handler", {"handler": note, "extra": note}),
            ("in unused bytes", {"unused": note, "extra": note}),
        ):
            has = {1: (1, 2, 3)} if "properties" in make else None
            out = self._clean(kind, _still(kind, has=has, **make))
            self.assertIn(_bytes(kind), out)
        for kind, _ in self._each(("boxes", None)):
            data = _still(kind, b"abcd", b"mime", held={2: note, 3: note})
            data += _box(b"ftyp", note) + _box(b"abcd", note) + note
            self.assertIn(_bytes(kind), self._clean(kind, data))

    def test_a_file_that_is_cut_off_keeps_what_there_is_of_its_picture(self):
        note = b"SecretNote" * 3
        for kind, _ in self._each(("cut off", None)):
            data = _still(kind, b"mime", numbers=(2, 1), held={2: _bytes(kind) * 2, 1: note})
            start = data.index(_bytes(kind))
            f = _file("a.heic", data[: start + len(_bytes(kind)) * 2 + 12])
            self.assertTrue(strip_image_metadata(f))
            self.assertNotIn(b"Secret", _read(f))
            self.assertIn(_bytes(kind), _read(f))

    def test_what_belongs_to_the_picture_stays(self):
        for kind, _ in self._each(("a map", None)):
            coded = _coded(kind)
            use = _box(b"auxC", bytes(4) + b"urn:mpeg:mpegB:cicp:systems:auxiliary:alpha\0")
            other = _bytes(kind)[:-1] + b"!"
            data = _still(
                kind,
                coded,
                hidden=(2,),
                held={2: other},
                references=((b"auxl", 2, 1), (b"prem", 1, 2)),
                properties=use + _box(b"irot", b"\x01") + _box(b"colr", b"profPROFILE"),
                has={1: (1, 2, 4, 5), 2: (1, 2, 3)},
                extra=b"Secret",
            )
            out = self._clean(kind, data)
            for part in (_bytes(kind), other, use, b"profPROFILE", b"auxl", b"prem"):
                self.assertIn(part, out)
            # Everything in it is known now.
            self.assertIsNotNone(blank_heif_metadata(out, known_only=True))

    def test_an_item_holds_one_picture(self):
        """The first one, without those after it or of another layer."""
        first, other = b"\0\0\0\x06\x28\x01\x80PIC", b"\x80Secret"
        layers = b"\0\0\0\x09\x28\x09" + other
        for label, kind, picture, more in (
            ("another", "HEIF", first, b"\0\0\0\x09\x28\x01" + other),
            ("a layer", "HEIF", first, layers),
            ("another", "AVIF", _AV1, b"\x12\0" + _SETTINGS + b"\x32\x06Secret"),
        ):
            with self.subTest(label, kind=kind):
                data = _still(kind, picture=picture + more)
                self.assertIsNone(blank_heif_metadata(data, known_only=True))
                self.assertIn(picture, self._clean(kind, data))
        slices = first + b"\0\0\0\x05\x28\x01\x01PI"
        data = _still("HEIF", picture=slices)
        self.assertIsNotNone(blank_heif_metadata(data, known_only=True))
        self.assertIn(slices, rebuild_still(data))
        coding = _box(b"avcC", b"\x01\x42\0\x28\xff\xe1\0\x02\x67S\x01\0\x02\x68P")
        picture = b"\0\0\0\x04\x65\x80PI"
        data = _heic(b"avc1", coding=coding, held={1: picture + b"\0\0\0\x08\x65" + other})
        out = rebuild_still(data)
        self.assertIn(picture, out)
        self.assertNotIn(b"Secret", out)

    def test_an_overlay_that_shows_a_part_of_a_picture_is_refused(self):
        for left, shown in ((0, True), (-32, False), (32, False)):
            with self.subTest(left):
                overlay = bytes(10) + struct.pack(">HHhh", 64, 64, left, 0)
                data = _heic(b"iovl", b"hvc1", held={1: overlay}, hidden=(2,), tiles=(2,))
                if shown:
                    self.assertIn(_PICTURE, rebuild_still(data))
                else:
                    with self.assertRaises(PictureShownInPart):
                        rebuild_still(data)

    def test_a_grid_much_smaller_than_its_tiles(self):
        for kind, _ in self._each(("one tile", None)):
            for side, known, shown in (
                (500, True, True),
                (1000, False, True),
                (4000, False, False),
            ):
                with self.subTest(side=side):
                    data = _heic(
                        b"grid",
                        _coded(kind),
                        coding=_coding() if kind == "HEIF" else _av1_coding(),
                        properties=_ispe(side, 64),
                        has={2: (3, 2)},
                        hidden=(2,),
                        tiles=(2,),
                        held={2: _bytes(kind)},
                    )
                    self.assertEqual(blank_heif_metadata(data, known_only=True) is not None, known)
                    if shown:
                        self.assertIn(_bytes(kind), rebuild_still(data))
                    else:
                        with self.assertRaises(PictureShownInPart):
                            rebuild_still(data)

    def test_a_crop_that_says_nothing_is_no_crop(self):
        for clap in ((64, 1, 64, 1, 0, 0, 0, 1), (0, 1, 64, 1, 0, 1, 0, 1)):
            data = _with_property(
                _save(_two_halves(), "AVIF"), _box(b"clap", struct.pack(">IIIIiIiI", *clap))
            )
            f = _file("a.avif", data)
            self.assertTrue(strip_image_metadata(f))
            with Image.open(io.BytesIO(_read(f))) as im:
                self.assertEqual(im.size, (128, 96))
                self.assertGreater(im.convert("RGB").getpixel((120, 10))[2], 150)

    def test_an_avc_picture_stays_without_its_messages(self):
        sets = b"\x01\x64\0\x28\xff\xe1\0\x02\x67S\x01\0\x02\x68P"
        coding = _box(b"avcC", sets + b"\xfd\xf8\xf8\0")
        note = b"\0\0\0\x0b\x06SecretNote"
        data = _heic(b"avc1", coding=coding, held={1: note + b"\0\0\0\x03\x65PI"})
        out = rebuild_still(data)
        self.assertNotIn(b"Secret", out)
        self.assertIn(b"\0\0\0\x03\x65PI", out)
        self.assertIn(coding, out)

    def test_crafted_files_cost_little(self):
        big = bytes(5_000_000)
        many = tuple(range(1, 3001))
        cases = {
            "one range for many": _heic(*(b"grid",) * 3000, numbers=many, held={1: big}),
            "many pictures": _heic(*(b"hvc1",) * 3000, numbers=many),
            "tiny units": _still("AVIF", picture=b"\x12\0" * 1_000_000),
            "empty units": _still("HEIF", picture=b"\0\0\0\x02\x4e\x01" * 500_000),
        }
        for label, data in cases.items():
            with self.subTest(label):
                tracemalloc.start()
                started = time.process_time()
                try:
                    rebuild_still(data)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLess(time.process_time() - started, 5)
                self.assertLess(peak, 5 * len(data) + 50_000_000)

    def test_a_file_that_does_not_parse_gives_nothing(self):
        data = _still("AVIF")
        for end in range(0, data.index(b"mdat"), 7):
            self.assertIsNone(rebuild_still(data[:end]))
        self.assertIsNone(rebuild_still(data + _box(b"moov", b"")))


def _two_halves() -> Image.Image:
    picture = Image.new("RGB", (128, 96), (200, 30, 30))
    picture.paste((20, 40, 220), (64, 0, 128, 96))
    return picture


def _with_property(data: bytes, one: bytes, needed: bool = True) -> bytes:
    """`data`, a file with one item from Pillow, with `one` as the last property,
    which a reader must know if it is `needed`."""
    ipco, ipma = data.index(b"ipco") - 4, data.index(b"ipma") - 4
    count = 0
    pos = ipco + 8
    while pos < ipma:
        pos += int.from_bytes(data[pos : pos + 4], "big")
        count += 1
    held = data[ipma + 18]
    after = ipma + 19 + held
    out = bytearray(
        data[:ipma]
        + one
        + data[ipma : ipma + 18]
        + bytes((held + 1,))
        + data[ipma + 19 : after]
        + bytes((needed << 7 | count + 1,))
        + data[after:]
    )
    more = len(one) + 1
    for at, by in (
        (data.index(b"meta") - 4, more),
        (data.index(b"iprp") - 4, more),
        (ipco, len(one)),
        (ipma + len(one), 1),
        (data.index(b"iloc") + 18, more),
    ):
        out[at : at + 4] = (int.from_bytes(out[at : at + 4], "big") + by).to_bytes(4, "big")
    return bytes(out)


class RealPictureTests(SimpleTestCase):
    """Files that Pillow makes and reads."""

    def _open(self, data: bytes) -> Image.Image:
        im = Image.open(io.BytesIO(data))
        im.load()
        return im

    def test_a_plain_avif_is_not_decoded(self):
        noise = Image.effect_noise((640, 480), 40).convert("RGB")
        alpha = noise.convert("RGBA")
        alpha.putalpha(Image.linear_gradient("L").resize(alpha.size))
        for label, picture in (("opaque", noise), ("transparent", alpha)):
            with self.subTest(label):
                data = _save(picture, "AVIF", exif=b"Exif\0\0MM\0*SecretPhone", quality=80)
                f = _file("a.avif", data)
                with mock.patch.object(Image, "open", side_effect=AssertionError("decoded")):
                    self.assertTrue(strip_image_metadata(f))
                out = _read(f)
                self.assertEqual(len(out), len(data))
                self.assertNotIn(b"Secret", out)
                self.assertEqual(self._open(out).tobytes(), self._open(data).tobytes())

    def test_a_rebuilt_picture_looks_the_same(self):
        alpha = _two_halves().convert("RGBA")
        alpha.putalpha(Image.linear_gradient("L").resize(alpha.size))
        cases = [make_avif(), make_avif(orientation=6), _save(alpha, "AVIF")]
        cases += [_save(alpha, "HEIF"), _save(_two_halves(), "HEIF")]
        for number, data in enumerate(cases):
            with self.subTest(number):
                out = rebuild_still(data)
                self.assertNotIn(b"Secret", out)
                before, after = self._open(data), self._open(out)
                self.assertEqual((after.mode, after.size), (before.mode, before.size))
                self.assertEqual(after.tobytes(), before.tobytes())
                self.assertEqual(after.info.get("icc_profile"), before.info.get("icc_profile"))

    def test_an_avif_with_another_part_is_written_anew(self):
        data = _with_property(
            _save(_two_halves(), "AVIF"), _box(b"abcd", b"SecretNote"), needed=False
        )
        f = _file("a.avif", data)
        with mock.patch.object(image_sanitize, "reencode", wraps=image_sanitize.reencode) as anew:
            self.assertTrue(strip_image_metadata(f))
        anew.assert_called_once()
        out = _read(f)
        self.assertNotIn(b"Secret", out)
        self.assertEqual(detect_format(out[:256]), "AVIF")
        with self._open(out) as im:
            self.assertEqual(im.size, (128, 96))
            self.assertGreater(im.getpixel((10, 10))[0], 150)
            self.assertGreater(im.getpixel((120, 10))[2], 150)

    def test_a_cropped_avif_is_stored_as_it_is_shown(self):
        # The left half, then turned a quarter.
        clap = _box(b"clap", struct.pack(">IIIIiIiI", 64, 1, 96, 1, -32, 1, 0, 1))
        data = _with_property(_save(_two_halves(), "AVIF"), clap)
        self.assertEqual(shown_part(data), (0, 0, 64, 96))
        for turn, size in ((b"", (64, 96)), (_box(b"irot", b"\x01"), (96, 64))):
            with self.subTest(size=size):
                f = _file("a.avif", _with_property(data, turn) if turn else data)
                self.assertTrue(strip_image_metadata(f))
                with self._open(_read(f)) as im:
                    self.assertEqual(im.size, size)
                    self.assertLess(max(p[2] for p in im.convert("RGB").getdata()), 100)

    def test_a_small_cropped_avif_is_stored_as_it_is_shown(self):
        picture = _two_halves().resize((64, 48))
        clap = _box(b"clap", struct.pack(">IIIIiIiI", 32, 1, 48, 1, -16, 1, 0, 1))
        f = _file("a.avif", _with_property(_save(picture, "AVIF"), clap))
        self.assertTrue(strip_image_metadata(f))
        with self._open(_read(f)) as im:
            self.assertEqual(im.size, (32, 48))

    def test_a_large_picture_with_another_part_is_built_again(self):
        for name, fmt in (("a.avif", "AVIF"), ("a.heic", "HEIF")):
            with self.subTest(fmt):
                data = _save(_two_halves(), fmt)
                before = self._open(data)
                start = data.index(b"ipco")
                extra = data[:start] + data[start:].replace(b"pixi", b"abcd", 1)
                f = _file(name, extra)
                with mock.patch.object(image_sanitize, "_MAX_DECODED_BOXED_PIXELS", 100):
                    with self.assertLogs(image_sanitize.logger, level="INFO"):
                        self.assertTrue(strip_image_metadata(f))
                out = _read(f)
                self.assertNotIn(b"abcd", out)
                self.assertEqual(self._open(out).tobytes(), before.tobytes())

    def test_transparency_without_a_size_stays(self):
        alpha = _two_halves().convert("RGBA")
        alpha.putalpha(Image.linear_gradient("L").resize(alpha.size))
        data = _save(alpha, "AVIF")
        # The size of the second picture gets a type that nobody knows.
        size = _ispe(128, 96)
        start = data.index(b"ipma") + 12
        count = data[start + 2]
        second = start + 3 + count  # its number, then how many properties it has
        listed = data[data.index(b"ipco") + 4 : data.index(b"ipma") - 4]
        kinds = [kind for kind, *_ in _boxes(listed, 0, len(listed))]
        data = bytearray(data)
        for at in range(second + 3, second + 3 + data[second + 2]):
            if data[at] & 0x7F == kinds.index(b"ispe") + 1:
                data[at] = 0
        self.assertIn(size, data)
        f = _file("a.avif", bytes(data))
        self.assertTrue(strip_image_metadata(f))
        after = self._open(_read(f))
        self.assertEqual(after.mode, "RGBA")
        self.assertEqual(after.tobytes(), self._open(_save(alpha, "AVIF")).tobytes())

    def test_an_avif_written_anew_says_the_same_colours(self):
        data = _save(_two_halves(), "AVIF")
        at = data.index(b"colrnclx") + 8
        wide = data[:at] + struct.pack(">HH", 9, 16) + data[at + 4 :]  # BT.2020, PQ
        f = _file("a.avif", _with_property(wide, _box(b"abcd", b"SecretNote"), needed=False))
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertNotIn(b"Secret", out)
        self.assertIn(b"colrnclx" + struct.pack(">HH", 9, 16), out)
        with Image.open(io.BytesIO(wide)) as before:
            for x in (10, 120):
                for a, b in zip(before.getpixel((x, 10)), self._open(out).getpixel((x, 10))):
                    self.assertAlmostEqual(a, b, delta=6)

    def test_an_avif_larger_than_it_says_is_not_decoded(self):
        data = _save(Image.new("RGB", (640, 480), (90, 90, 90)), "AVIF")
        at = data.index(b"ispe") + 8
        data = data[:at] + struct.pack(">II", 64, 48) + data[at + 8 :]
        f = _file("a.avif", _with_property(data, _box(b"abcd", b"SecretNote"), needed=False))
        with mock.patch.object(Image, "open", side_effect=AssertionError("decoded")):
            self.assertTrue(strip_image_metadata(f))
        self.assertNotIn(b"Secret", _read(f))

    def test_the_size_in_the_settings_of_an_av1_picture(self):
        for size in ((1, 1), (128, 96), (333, 77), (4000, 40)):
            data = _save(Image.new("RGB", size, (90, 90, 90)), "AVIF")
            file = _File(data)
            self.assertEqual(coded_size(file._held(file.primary)), size)
        # With timing, two operating points and a display delay, then 640 by 480.
        bits = "000001" + "0" * 31 + "1" + "0" * 31 + "110100100001"
        bits += ("0" * 12 + "01000" + "0" + "1" + "0001") + ("0" * 12 + "00001" + "0")
        bits += "10011001" + f"{639:010b}{479:010b}"
        held = int(bits.ljust(-(-len(bits) // 8) * 8, "0"), 2).to_bytes(-(-len(bits) // 8), "big")
        self.assertEqual(coded_size(b"\x0a" + bytes((len(held),)) + held), (640, 480))
