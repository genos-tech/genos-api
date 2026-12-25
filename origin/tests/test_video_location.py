"""Only the place a video was filmed is taken out of it (MIP-3678).

Every file here is made up; "+35.6895+139.6917/" stands for where it was filmed. The
boxes are built by hand, so no encoder is needed.
"""

import contextlib
import io
import struct
import tempfile
import time
import tracemalloc
import xml.etree.ElementTree as ElementTree
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.test import SimpleTestCase, override_settings
from PIL import Image

from origin.models.task.task_models import TaskAttachments
from origin.views.utils import in_place
from origin.views.utils.image_sanitize import strip_image_metadata
from origin.views.utils.in_place import DoesNotParse, Patches
from origin.views.utils.location_tiff import _MAX_ALL_TEXT, blank_tiff_position
from origin.views.utils.location_xmp import blank_xmp_position

from .test_agent_parity_attachments import URL, AttachmentsBase

_MEDIA_ROOT = tempfile.mkdtemp()
_LOGGER = "origin.views.utils.image_sanitize"
_PLACE = b"+35.6895+139.6917+040.000/"
_SPOT = b"SecretStation"
_XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")
# The pictures and sound of the video: never read for a position, never changed.
_FRAMES = bytes(range(256)) * 16


def box(kind: bytes, *parts: bytes) -> bytes:
    payload = b"".join(parts)
    return struct.pack(">I", len(payload) + 8) + kind + payload


def full(kind: bytes, *parts: bytes) -> bytes:
    return box(kind, bytes(4), *parts)


def quicktime_text(kind: bytes, text: bytes) -> bytes:
    return box(kind, struct.pack(">HH", len(text), 0x15C7), text)


def loci() -> bytes:
    return full(
        b"loci",
        struct.pack(">H", 0x55C4),
        _SPOT + b"\x00",
        struct.pack(">BiiI", 0, 0x008BB113, 0x0023B083, 0x00280000),
        b"earth\x00\x00",
    )


def hdlr(kind: bytes) -> bytes:
    return full(b"hdlr", bytes(4), kind, bytes(13))


def data_box(value: bytes) -> bytes:
    return box(b"data", struct.pack(">II", 1, 0), value)


def keys_meta(values: dict[bytes, bytes], *, quicktime: bool) -> bytes:
    """A `meta` box of Apple's kind: names in `keys`, values in `ilst` by number."""
    keys = full(
        b"keys",
        struct.pack(">I", len(values)),
        *[struct.pack(">I", 8 + len(name)) + b"mdta" + name for name in values],
    )
    ilst = box(
        b"ilst",
        *[
            box(struct.pack(">I", number), data_box(value))
            for number, value in enumerate(values.values(), 1)
        ],
    )
    return (box if quicktime else full)(b"meta", hdlr(b"mdta"), keys, ilst)


_APPLE = {
    b"com.apple.quicktime.make": b"KeepMake",
    b"com.apple.quicktime.location.ISO6709": _PLACE,
    b"com.apple.quicktime.location.name": _SPOT,
    b"com.apple.quicktime.creationdate": b"2026-12-24T10:00:00+0900",
}


def itunes_meta() -> bytes:
    free_form = box(
        b"----",
        full(b"mean", b"com.apple.iTunes"),
        full(b"name", b"LOCATION"),
        data_box(_SPOT),
    )
    other = box(
        b"----",
        full(b"mean", b"com.apple.iTunes"),
        full(b"name", b"MOOD"),
        data_box(b"KeepMood"),
    )
    return full(
        b"meta",
        hdlr(b"mdir"),
        box(
            b"ilst",
            box(b"\xa9nam", data_box(b"KeepTitle")),
            box(b"\xa9xyz", data_box(_PLACE)),
            free_form,
            other,
        ),
    )


def movie(*inside_moov: bytes, brand: bytes = b"isom", moov_first: bool = False) -> bytes:
    ftyp = box(b"ftyp", brand, bytes(4), brand, b"mp41")
    moov = box(b"moov", full(b"mvhd", bytes(96)), *inside_moov)
    mdat = box(b"mdat", _FRAMES)
    return ftyp + (moov + mdat if moov_first else mdat + moov)


def track(*inside: bytes) -> bytes:
    return box(b"trak", full(b"tkhd", bytes(80)), *inside)


def _file(data: bytes, name: str = "a.mp4") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, data)


def _read(f) -> bytes:
    f.seek(0)
    return f.read()


class _Case(SimpleTestCase):
    def _strip(self, data: bytes, name: str = "a.mp4") -> bytes:
        f = _file(data, name)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertEqual(len(out), len(data))
        self.assertEqual(f.size, len(data))
        for secret in (b"35.6895", b"139.6917", _SPOT, b"\x00\x8b\xb1\x13"):
            self.assertNotIn(secret, out)
        return out

    def _kept(self, data: bytes, name: str = "a.mp4") -> None:
        """Stored as it came, and said so in the log."""
        f = _file(data, name)
        with self.assertLogs(_LOGGER, level="WARNING"):
            self.assertFalse(strip_image_metadata(f))
        self.assertEqual(_read(f), data)


class UserDataTests(_Case):
    def test_the_location_boxes_become_empty_boxes(self):
        title = quicktime_text(b"\xa9nam", b"KeepTitle")
        place = quicktime_text(b"\xa9xyz", _PLACE)
        udta = box(b"udta", title, place, loci(), bytes(4))  # QuickTime ends a list with a zero
        for brand, moov_first in ((b"isom", False), (b"qt  ", True)):
            with self.subTest(brand):
                data = movie(udta, brand=brand, moov_first=moov_first)
                out = self._strip(data)
                expected = data
                for field in (place, loci()):
                    expected = expected.replace(field, box(b"free", bytes(len(field) - 8)))
                self.assertEqual(out, expected)
                self.assertIn(b"KeepTitle", out)

    def test_in_a_track_and_beside_the_movie(self):
        udta = box(b"udta", quicktime_text(b"\xa9xyz", _PLACE))
        data = movie(track(udta)) + udta
        self._strip(data)

    def test_a_quicktime_file_without_a_type_box(self):
        moov = box(b"moov", box(b"udta", quicktime_text(b"\xa9xyz", _PLACE)))
        for first in (box(b"wide"), b""):
            with self.subTest(first):
                self._strip(first + box(b"mdat", _FRAMES) + moov, "a.mov")

    def test_boxes_with_a_long_size(self):
        place = quicktime_text(b"\xa9xyz", _PLACE)
        long_box = struct.pack(">I4sQ", 1, b"\xa9xyz", len(place) + 8) + place[8:]
        frames = struct.pack(">I4sQ", 1, b"mdat", len(_FRAMES) + 16) + _FRAMES
        data = box(b"ftyp", b"isom", bytes(4)) + frames + box(b"moov", box(b"udta", long_box))
        out = self._strip(data)
        self.assertIn(frames, out)

    def test_a_video_cut_off_in_its_pictures(self):
        data = movie(box(b"udta", quicktime_text(b"\xa9xyz", _PLACE)), moov_first=True)
        self._strip(data[:-100])

    def test_a_video_with_no_place_is_not_written(self):
        data = movie(box(b"udta", quicktime_text(b"\xa9nam", b"KeepTitle")), track())
        f = _file(data)
        with self.assertNoLogs(_LOGGER, level="INFO"):
            self.assertFalse(strip_image_metadata(f))
        self.assertEqual(_read(f), data)


class ItemListTests(_Case):
    def test_apples_location_keys(self):
        for quicktime in (True, False):
            meta = keys_meta(_APPLE, quicktime=quicktime)
            for name, inside in (("movie", meta), ("user data", box(b"udta", meta))):
                with self.subTest(quicktime=quicktime, where=name):
                    data = movie(inside, brand=b"qt  ")
                    out = self._strip(data, "a.mov")
                    expected = data
                    for number, (key, value) in enumerate(_APPLE.items(), 1):
                        if b"location" in key:
                            item = box(struct.pack(">I", number), data_box(value))
                            expected = expected.replace(item, box(b"free", bytes(len(item) - 8)))
                    self.assertEqual(out, expected)

    def test_items_named_for_the_place(self):
        data = movie(box(b"udta", itunes_meta()))
        out = self._strip(data)
        for kept in (b"KeepTitle", b"KeepMood"):
            self.assertIn(kept, out)
        for gone in (b"LOCATION", b"\xa9xyz"):
            self.assertNotIn(gone, out)


_PACKET = (
    b'<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>'
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
    b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    b'<rdf:Description xmlns:exif="http://ns.adobe.com/exif/1.0/" '
    b'xmlns:drone="http://example.com/drone/" xmlns:dc="http://purl.org/dc/elements/1.1/" '
    b'exif:GPSLatitude="35,41.37N" drone:GpsLongtitude="+139.6917" drone:AbsoluteAltitude="40" '
    b'dc:format="video/mp4">'
    b"<exif:GPSLongitude>139,41.50E</exif:GPSLongitude>"
    b"<exif:GPSAltitude><rdf:Seq><rdf:li>40/1</rdf:li></rdf:Seq></exif:GPSAltitude>"
    b"<!-- <exif:GPSLatitude> -->"
    b"<dc:title><rdf:Alt><rdf:li>KeepTitle 35</rdf:li></rdf:Alt></dc:title>"
    b"</rdf:Description></rdf:RDF></x:xmpmeta>"
    b'<?xpacket end="w"?>'
)
_XMP_SECRETS = ("35,41.37N", "+139.6917", "139,41.50E", "40/1", '"40"')


class XmpTests(_Case):
    def _assert_blanked(self, text: str) -> None:
        for secret in _XMP_SECRETS:
            self.assertNotIn(secret, text)
        for kept in ("KeepTitle 35", 'dc:format="video/mp4"', "xmlns:exif="):
            self.assertIn(kept, text)

    def test_the_position_goes_and_the_rest_stays(self):
        for encoding, mark in (
            ("utf-8", b""),
            ("utf-16-le", b"\xff\xfe"),
            ("utf-16-be", b"\xfe\xff"),
            ("utf-16-le", b""),
        ):
            with self.subTest(encoding, mark=mark):
                text = _PACKET.decode("utf-8").replace("﻿", "")
                data = mark + text.encode(encoding)
                out = blank_xmp_position(data)
                self.assertEqual(len(out), len(data))
                self._assert_blanked(out[len(mark) :].decode(encoding))
                ElementTree.fromstring(out[len(mark) :].decode(encoding).split("?>", 1)[1])

    def test_a_group_named_for_gps(self):
        data = (
            b'<AcquisitionRecord><Group name="ExifGPS">'
            b'<Item name="Latitude" value="35:41:22.2"/></Group>'
            b'<Group name="Camera"><Item name="Gain" value="35"/></Group></AcquisitionRecord>'
        )
        out = blank_xmp_position(data)
        self.assertNotIn(b"35:41:22.2", out)
        self.assertIn(b'<Item name="Gain" value="35"/>', out)
        self.assertEqual(len(out), len(data))

    def test_a_value_that_holds_a_closing_bracket(self):
        data = (
            b'<rdf:Description dc:title="Home > Office" note=\'a>"b\' '
            b'exif:GPSLatitude="35,40.5N" exif:GPSLongitude="139,45E">'
            b"<exif:GPSAltitude a='>'>40/1</exif:GPSAltitude></rdf:Description>"
        )
        out = blank_xmp_position(data)
        for secret in (b"35,40.5N", b"139,45E", b"40/1"):
            self.assertNotIn(secret, out)
        self.assertIn(b'dc:title="Home > Office"', out)
        self.assertEqual(len(out), len(data))

    def test_text_with_no_position_is_the_same(self):
        data = b"<a><b c='1'>KeepTitle</b></a>"
        self.assertIs(blank_xmp_position(data), data)

    def test_the_places_a_video_holds_xmp(self):
        for name, data in (
            ("user data", movie(box(b"udta", box(b"XMP_", _PACKET)))),
            ("top of the file", movie() + box(b"uuid", _XMP_UUID, _PACKET)),
            ("in the movie", movie(box(b"uuid", _XMP_UUID, _PACKET))),
            ("an XML box", movie(box(b"meta", hdlr(b"nrtm"), full(b"xml ", _PACKET)))),
        ):
            with self.subTest(name):
                f = _file(data)
                self.assertTrue(strip_image_metadata(f))
                self._assert_blanked(_read(f).decode("utf-8", "replace"))
                self.assertEqual(f.size, len(data))

    def test_hostile_text_takes_little_time(self):
        for data in (
            b"<" * 1_000_000,
            b"<!--" * 250_000,
            b"<![CDATA[" * 100_000,
            b"<a " + b"b" * 1_000_000 + b">",
            b"<a " + b" " * 1_000_000 + b">",
            b"</a>" * 250_000,
            b'<"' * 500_000,
            b"<a " + b"'>'" * 300_000,
            b'<a b="' + b"<" * 1_000_000,
        ):
            start = time.perf_counter()
            with contextlib.suppress(DoesNotParse):  # more marks than any editor writes
                self.assertEqual(blank_xmp_position(data), data)
            self.assertLess(time.perf_counter() - start, 3, data[:12])

    def test_what_is_looked_at_counts_for_the_whole_file(self):
        """However many blocks there are, and whatever they hold, one file has one budget."""
        for name, entry, text in (
            ("XMP", 0x02BC, _PACKET),
            ("IPTC", 0x83BB, b"\x1c\x02\x5a\x00\x05Tokyo" * 40),
            ("resources", 0x8649, (b"8BIM\x00\x01\x00\x00" + bytes(4)) * 40),
        ):
            start = struct.pack("<I", 8 + len(text)) + text + struct.pack("<H", 50)
            entries = struct.pack("<HHII", entry, 1, len(text), 8) * 50 + bytes(4)
            tiff = b"II*\x00" + start + entries
            spent = []
            with (
                self.subTest(name),
                mock.patch.object(in_place, "MAX_STEPS", 100),
                self.assertLogs("origin.views.utils.location_tiff", level="WARNING"),
            ):
                with in_place.one_file():
                    blank_tiff_position(Patches(io.BytesIO(tiff)), 0, len(tiff))
                    spent.append(in_place._steps_left.get())
                self.assertGreaterEqual(spent[0], 0)
                self.assertLess(spent[0], 100)
            self.assertIsNone(in_place._steps_left.get())

    def test_a_small_block_is_read_after_one_that_asks_too_much(self):
        with mock.patch.object(in_place, "MAX_STEPS", len(_PACKET)), in_place.one_file():
            with self.assertRaises(DoesNotParse):
                blank_xmp_position(b"<" * (len(_PACKET) + 1))
            self.assertNotEqual(blank_xmp_position(_PACKET), _PACKET)


def _exif_with_gps() -> bytes:
    exif = Image.Exif()
    exif[0x0110] = "KeepModel"
    exif[0x8825] = {1: "N", 2: (35.0, 41.0, 22.0), 3: "E", 4: (139.0, 41.0, 30.0)}
    return exif.tobytes()


def shared_text_block() -> bytes:
    """A small TIFF block with many entries that point at the same text."""
    text, entries = b"<a>x</a>" * 4000, 2500
    block = b"II*\x00" + struct.pack("<I", 8 + len(text)) + text + struct.pack("<H", entries)
    return block + struct.pack("<HHII", 0x02BC, 1, len(text), 8) * entries + bytes(4)


@contextlib.contextmanager
def bytes_of_text_read():
    """The length of each XMP text of a TIFF block that is read."""
    read = []
    with mock.patch.dict(
        "origin.views.utils.location_tiff._TEXTS",
        {0x02BC: lambda held: read.append(len(held)) or held},
    ):
        yield read


def animated_avif() -> bytes:
    frames = [Image.new("RGB", (64, 48), colour) for colour in ((200, 30, 30), (30, 30, 200))]
    out = io.BytesIO()
    frames[0].save(
        out,
        "AVIF",
        save_all=True,
        append_images=frames[1:],
        duration=100,
        exif=_exif_with_gps(),
        xmp=_PACKET,
    )
    return out.getvalue()


def _frames(data: bytes) -> list[bytes]:
    with Image.open(io.BytesIO(data)) as im:
        frames = []
        for index in range(im.n_frames):
            im.seek(index)
            frames.append(im.convert("RGB").tobytes())
        return frames


def _gps(data: bytes) -> dict:
    with Image.open(io.BytesIO(data)) as im:
        return dict(im.getexif().get_ifd(0x8825))


class AnimatedAvifTests(_Case):
    def test_only_the_position_goes_and_it_moves_as_before(self):
        data = animated_avif()
        self.assertIn(2, _gps(data), "the fixture")
        self.assertIn(b"139,41.50E", data, "the fixture")
        f = _file(data, "a.avif")
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertEqual(len(out), len(data))
        self.assertEqual(_frames(out), _frames(data))
        self.assertEqual(len(_frames(out)), 2)
        self.assertEqual(list(_gps(out)), [0])  # the version number alone
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.getexif()[0x0110], "KeepModel")
        self.assertIn(b"KeepTitle 35", out)
        for secret in (b"35,41.37N", b"139,41.50E", b"+139.6917"):
            self.assertNotIn(secret, out)
        # Again, there is nothing left to take out.
        self.assertFalse(strip_image_metadata(f))


class DoesNotParseTests(_Case):
    def test_a_cut_off_movie_box_is_kept_and_logged(self):
        data = movie(box(b"udta", quicktime_text(b"\xa9xyz", _PLACE)))
        self._kept(data[:-10])

    def test_no_movie_box_is_kept_and_logged(self):
        self._kept(box(b"ftyp", b"isom", bytes(4)) + box(b"mdat", _FRAMES))

    def test_a_broken_box_inside_is_kept_and_logged(self):
        broken = struct.pack(">I", 4000) + b"free"
        for name, inside in (
            ("in the movie", broken),
            ("in user data", box(b"udta", quicktime_text(b"\xa9xyz", _PLACE), broken)),
            ("too small", box(b"udta", struct.pack(">I", 3) + b"free" + bytes(8))),
            ("compressed", box(b"cmov", bytes(16))),
            ("a key that runs on", box(b"meta", hdlr(b"mdta"), full(b"keys", b"\x00\x00\x00\x09"))),
        ):
            with self.subTest(name):
                self._kept(movie(inside))

    def test_a_block_that_cannot_be_read_does_not_stop_the_rest(self):
        place = box(b"udta", quicktime_text(b"\xa9xyz", _PLACE))
        deep = b"<a>" * 2000 + b"<exif:GPSLatitude>35</exif:GPSLatitude>"
        for name, block, limit in (
            ("XMP too long", box(b"udta", box(b"XMP_", _PACKET)), 100),
            ("XMP nested too far", box(b"udta", box(b"XMP_", deep)), None),
        ):
            with self.subTest(name):
                data = movie(block, place)
                f = _file(data)
                with mock.patch(
                    "origin.views.utils.video_location.MAX_XMP_BYTES", limit or len(data)
                ):
                    with self.assertLogs("origin.views.utils.video_location", level="WARNING"):
                        self.assertTrue(strip_image_metadata(f))
                out = _read(f)
                self.assertNotIn(_PLACE, out)
                self.assertIn(block, out)

    def test_a_metadata_item_that_does_not_parse_does_not_stop_the_rest(self):
        data = animated_avif().replace(b"MM\x00*", b"MM\x00!")
        f = _file(data, "a.avif")
        with self.assertLogs("origin.views.utils.video_location", level="WARNING"):
            self.assertTrue(strip_image_metadata(f))  # the XMP item is still cleaned
        self.assertNotIn(b"139,41.50E", _read(f))

    def test_a_flood_of_boxes_is_not_walked_to_the_end(self):
        data = movie(box(b"free") * 300_000)
        start = time.perf_counter()
        self._kept(data)
        self.assertLess(time.perf_counter() - start, 5)

    def test_boxes_inside_boxes_do_not_go_deep(self):
        inside = quicktime_text(b"\xa9xyz", _PLACE)
        for _ in range(5000):
            inside = box(b"udta", inside)
        f = _file(movie(inside))
        self.assertFalse(strip_image_metadata(f))

    def test_damaged_files_never_stop_an_upload(self):
        data = movie(
            box(b"udta", quicktime_text(b"\xa9xyz", _PLACE), loci(), itunes_meta()),
            keys_meta(_APPLE, quicktime=True),
            box(b"udta", box(b"XMP_", _PACKET)),
        )
        frames = data.index(_FRAMES), data.index(_FRAMES) + len(_FRAMES)
        with mock.patch("origin.views.utils.image_sanitize.logger"):
            for at in range(len(data)):
                if frames[0] < at < frames[1] - 1:
                    continue
                for damaged in (
                    data[:at],
                    data[:at] + b"\xff" + data[at + 1 :],
                    data[:at] + bytes(4) + data[at + 4 :],
                ):
                    f = _file(damaged)
                    changed = strip_image_metadata(f)
                    out = _read(f)
                    self.assertEqual(len(out), len(damaged), at)
                    if not changed:
                        self.assertEqual(out, damaged, at)


class PointedAtTheSameBytesTests(_Case):
    """A small file can point at the same bytes again and again: the work stays bounded."""

    def test_many_pictures_that_share_one_item(self):
        data = animated_avif()
        meta = data.index(b"meta") - 4
        one = data[meta : meta + int.from_bytes(data[meta : meta + 4], "big")]
        with mock.patch("origin.views.utils.video_location._MAX_BLOCK", 4096):
            self._kept(data + one * 2000, "a.avif")

    def test_directories_that_share_their_values(self):
        for name, entry in (
            ("sub directories", struct.pack(">HHII", 0x014A, 4, 100_000, 26)),
            ("XMP", struct.pack(">HHII", 0x02BC, 1, 400_000, 26)),
            ("positions", struct.pack(">HHII", 0x8825, 4, 100_000, 26)),
        ):
            with self.subTest(name):
                tiff = b"MM\x00*" + struct.pack(">IH", 8, 2000) + entry * 2000 + bytes(400_000)
                start = time.perf_counter()
                if name == "XMP":  # past the most that is read, the rest is passed over
                    with self.assertLogs("origin.views.utils.location_tiff", level="WARNING"):
                        blank_tiff_position(Patches(io.BytesIO(tiff)), 0, len(tiff))
                else:
                    with self.assertRaises(DoesNotParse):
                        blank_tiff_position(Patches(io.BytesIO(tiff)), 0, len(tiff))
                self.assertLess(time.perf_counter() - start, 10)

    def test_picture_items_are_read_within_one_budget(self):
        held = bytes(4) + shared_text_block()
        number = 64
        items = [
            box(b"infe", b"\x02\x00\x00\x00", struct.pack(">HH", item, 0), b"Exif\x00")
            for item in range(1, number + 1)
        ]
        iinf = full(b"iinf", struct.pack(">H", number), *items)

        def picture(at: int) -> bytes:
            places = [struct.pack(">HHHII", item, 0, 1, at, len(held)) for item in range(1, 65)]
            iloc = full(b"iloc", struct.pack(">HH", 0x4400, number), *places)
            ftyp = box(b"ftyp", b"avis", bytes(4), b"avif")
            return ftyp + full(b"meta", hdlr(b"pict"), iinf, iloc) + box(b"moov")

        data = picture(len(picture(0)) + 8) + box(b"mdat", held)
        logger = "origin.views.utils.location_tiff"
        with bytes_of_text_read() as read, self.assertLogs(logger, level="WARNING"):
            strip_image_metadata(_file(data, "a.avif"))
        self.assertLessEqual(sum(read), _MAX_ALL_TEXT)
        self.assertGreater(sum(read), 0)

    def test_a_position_as_large_as_the_block(self):
        gps = 8 + 2 + 12 + 4
        tiff = b"MM\x00*" + struct.pack(">IHHHII", 8, 1, 0x8825, 4, 1, gps) + bytes(4)
        tiff += struct.pack(">H", 200) + struct.pack(">HHII", 2, 1, 100_000, 8) * 200 + bytes(4)
        tiff += bytes(2_000_000)
        with self.assertRaises(DoesNotParse):
            blank_tiff_position(Patches(io.BytesIO(tiff)), 0, len(tiff))

    def test_text_that_looks_a_little_like_a_box_says_nothing(self):
        for data in (b"Get free stuff, today only.", b"std::skip is a thing"):
            f = _file(data, "a.txt")
            with self.assertNoLogs(_LOGGER, level="INFO"):
                self.assertFalse(strip_image_metadata(f))


class LargeVideoTests(SimpleTestCase):
    def test_memory_does_not_grow_with_the_video(self):
        pictures = 64 * 1024 * 1024
        ftyp = box(b"ftyp", b"isom", bytes(4))
        moov = box(b"moov", box(b"udta", quicktime_text(b"\xa9xyz", _PLACE)))
        f = TemporaryUploadedFile("a.mp4", "video/mp4", 0, None)
        self.addCleanup(f.close)
        f.write(ftyp + struct.pack(">I", pictures + 8) + b"mdat")
        f.seek(pictures, 1)  # the pictures: a hole in the file
        f.write(moov)
        f.size = f.tell()
        tracemalloc.start()
        try:
            self.assertTrue(strip_image_metadata(f))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 1024 * 1024)
        with open(f.temporary_file_path(), "rb") as stored:  # what storage will move
            stored.seek(-len(moov), 2)
            self.assertNotIn(b"35.6895", stored.read())


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class VideoUploadTests(AttachmentsBase):
    def test_a_video_attached_to_a_task_is_stored_without_its_place(self):
        self.sign_in(self.user)
        data = movie(box(b"udta", quicktime_text(b"\xa9xyz", _PLACE), loci()))
        # In memory, and as a file on disk that storage moves.
        for in_memory in (10_000_000, 0):
            with self.subTest(in_memory), override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=in_memory):
                res = self.client.post(
                    URL,
                    {
                        "task": self.task.task_id,
                        "attachment_id": -1,
                        "attached_type": "video/quicktime",
                        "attached_file": SimpleUploadedFile("a.mov", data, "video/quicktime"),
                    },
                    format="multipart",
                )
                self.assertEqual(res.status_code, 201, res.data)
                stored = TaskAttachments.objects.order_by("-pk").first().attached_file
                with stored.open("rb") as fh:
                    out = fh.read()
                self.assertEqual(len(out), len(data))
                self.assertNotIn(b"35.6895", out)
                self.assertNotIn(_SPOT, out)
