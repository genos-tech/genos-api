"""Only the position is taken out of a TIFF or camera raw file (MIP-3679).

Every file here is made up: a small TIFF is written by hand, with the directories a raw
file has, and a Tokyo position stands for where it was taken.
"""

import io
import struct
import tempfile
import tracemalloc
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.test import SimpleTestCase, override_settings
from PIL import Image

from origin.models.task.task_models import TaskAttachments
from origin.views.utils.image_sanitize import strip_image_metadata

from .test_agent_parity_attachments import URL, AttachmentsBase

_MEDIA_ROOT = tempfile.mkdtemp()
_LOGGER = "origin.views.utils.image_sanitize"
_PREVIEW_LOGGER = "origin.views.utils.location_tiff"

_BYTE, _ASCII, _SHORT, _LONG, _RATIONAL, _UNDEFINED, _LONG8 = 1, 2, 3, 4, 5, 7, 16
_SIZE = {_BYTE: 1, _ASCII: 1, _SHORT: 2, _LONG: 4, _RATIONAL: 8, _UNDEFINED: 1, _LONG8: 8}

# The picture data and the camera settings: never changed.
_PIXELS = bytes(range(256)) * 8
_MODEL = b"KeepModel\x00"
_EXPOSURE = (1, 250)
_DEGREES = (35, 1, 41, 1, 223456, 10000)  # 35 degrees 41 minutes 22.3456 seconds
_DATE = b"2026:12:24\x00"

_XMP = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:Description exif:GPSLatitude="35,41.37N">'
    b"<exif:GPSLongitude>139,41.50E</exif:GPSLongitude><dc:title>KeepTitle</dc:title>"
    b"</rdf:Description></x:xmpmeta>"
)


class Tiff:
    """Writes a TIFF: the data first, then the directories that point at it."""

    def __init__(self, order: str = "<", *, big: bool = False, magic: bytes | None = None):
        self.order, self.big = order, big
        mark = b"II" if order == "<" else b"MM"
        if big:
            self.data = bytearray(mark + struct.pack(order + "HHHQ", 43, 8, 0, 0))
        else:
            self.data = bytearray(mark + (magic or struct.pack(order + "H", 42)) + bytes(4))

    def put(self, held: bytes) -> int:
        at = len(self.data)
        self.data += held + bytes(len(held) % 2)
        return at

    def ifd(self, *entries, following: int = 0) -> int:
        """An IFD of `(tag, type, values)`; `values` is bytes or numbers."""
        value_size = 8 if self.big else 4
        written = []
        for tag, kind, values in sorted(entries):
            if isinstance(values, bytes):
                held = values
                count = len(held) // _SIZE[kind]
            elif kind == _RATIONAL:
                held = struct.pack(self.order + "I" * len(values), *values)
                count = len(values) // 2
            else:
                letter = {_BYTE: "B", _SHORT: "H", _LONG: "I", _LONG8: "Q"}[kind]
                held = struct.pack(self.order + letter * len(values), *values)
                count = len(values)
            if len(held) > value_size:
                field = struct.pack(self.order + ("Q" if self.big else "I"), self.put(held))
            else:
                field = held.ljust(value_size, b"\x00")
            head = struct.pack(self.order + ("HHQ" if self.big else "HHI"), tag, kind, count)
            written.append(head + field)
        count = struct.pack(self.order + ("Q" if self.big else "H"), len(written))
        after = struct.pack(self.order + ("Q" if self.big else "I"), following)
        return self.put(count + b"".join(written) + after)

    def done(self, first: int) -> bytes:
        at, letter = (8, "Q") if self.big else (4, "I")
        self.data[at : at + struct.calcsize(letter)] = struct.pack(self.order + letter, first)
        return bytes(self.data)


def position(tiff: Tiff) -> int:
    return tiff.ifd(
        (0, _BYTE, b"\x02\x03\x00\x00"),
        (1, _ASCII, b"N\x00"),
        (2, _RATIONAL, _DEGREES),
        (3, _ASCII, b"E\x00"),
        (4, _RATIONAL, _DEGREES),
        (29, _ASCII, _DATE),
    )


def raw_file(order: str = "<", *, preview: bytes = b"", **kind) -> bytes:
    """IFD0 with the camera and the position, a sub IFD with the raw picture, one
    with a preview, the Exif IFD and XMP."""
    tiff = Tiff(order, **kind)
    offset = _LONG8 if kind.get("big") else _LONG
    pixels = tiff.put(_PIXELS)
    raw = tiff.ifd((0x0111, offset, [pixels]), (0x0117, offset, [len(_PIXELS)]))
    subs = [raw]
    if preview:
        at = tiff.put(preview)
        subs.append(tiff.ifd((0x0201, offset, [at]), (0x0202, offset, [len(preview)])))
    exif = tiff.ifd((0x829A, _RATIONAL, _EXPOSURE))
    first = tiff.ifd(
        # IFD0 is a grey picture of its own, 16 wide, that any reader can show.
        (0x0100, _SHORT, [16]),
        (0x0101, _SHORT, [len(_PIXELS) // 16]),
        (0x0102, _SHORT, [8]),
        (0x0106, _SHORT, [1]),
        (0x0111, offset, [pixels]),
        (0x0117, offset, [len(_PIXELS)]),
        (0x0110, _ASCII, _MODEL),
        (0x014A, offset, subs),
        (0x02BC, _BYTE, _XMP),
        (0x8769, offset, [exif]),
        (0x8825, offset, [position(tiff)]),
    )
    return tiff.done(first)


def jpeg_preview() -> bytes:
    exif = Image.Exif()
    exif[0x0110] = "KeepModel"
    exif[0x8825] = {1: "N", 2: (35.0, 41.0, 22.3456), 3: "E", 4: (139.0, 41.0, 30.0)}
    out = io.BytesIO()
    Image.new("RGB", (32, 24), (200, 30, 30)).save(out, "JPEG", exif=exif.tobytes(), xmp=_XMP)
    return out.getvalue()


def _gps_of(data: bytes) -> dict:
    with Image.open(io.BytesIO(data)) as im:
        return dict(im.getexif().get_ifd(0x8825))


def _file(data: bytes, name: str = "a.dng") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, data)


def _read(f) -> bytes:
    f.seek(0)
    return f.read()


class _Case(SimpleTestCase):
    def _strip(self, data: bytes, order: str = "<") -> bytes:
        f = _file(data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertEqual(len(out), len(data))
        self.assertEqual(f.size, len(data))
        degrees = struct.pack(order + "6I", *_DEGREES)
        for secret in (degrees, _DATE, b"35,41.37N", b"139,41.50E"):
            self.assertNotIn(secret, out)
        for kept in (_PIXELS, _MODEL, struct.pack(order + "2I", *_EXPOSURE), b"KeepTitle"):
            self.assertIn(kept, out)
        return out

    def _kept(self, data: bytes) -> None:
        f = _file(data)
        with self.assertLogs(_LOGGER, level="WARNING"):
            self.assertFalse(strip_image_metadata(f))
        self.assertEqual(_read(f), data)


class RawTests(_Case):
    def test_every_layout_loses_the_position_alone(self):
        for name, order, kind in (
            ("little-endian", "<", {}),
            ("big-endian", ">", {}),
            ("BigTIFF", "<", {"big": True}),
            ("Olympus", "<", {"magic": b"RO"}),
            ("Olympus, other", "<", {"magic": b"RS"}),
            ("Olympus, big-endian", ">", {"magic": b"OR"}),
            ("Panasonic", "<", {"magic": b"U\x00"}),
        ):
            with self.subTest(name):
                data = raw_file(order, **kind)
                out = self._strip(data, order)
                # Only the XMP's position and the GPS directory with its values differ.
                changed = sum(a != b for a, b in zip(data, out, strict=True))
                self.assertLess(changed, 6 * 20 + 3 * 24 + len(b"35,41.37N139,41.50E"))
                # Again, there is nothing left to take out.
                self.assertFalse(strip_image_metadata(_file(out)))

    def test_a_reader_finds_the_version_of_the_position_alone(self):
        data = raw_file(preview=b"")
        out = self._strip(data)
        self.assertEqual(list(_gps_of(data)), [0, 1, 2, 3, 4, 29], "the fixture")
        self.assertEqual(list(_gps_of(out)), [0])

    def test_the_previews_are_cleaned_too(self):
        preview = jpeg_preview()
        data = raw_file(preview=preview)
        out = self._strip(data)
        at = data.index(preview)
        stored = out[at : at + len(preview)]
        self.assertEqual(list(_gps_of(stored)), [0])
        scan = preview.index(b"\xff\xda")
        self.assertEqual(stored[scan:], preview[scan:])
        with Image.open(io.BytesIO(stored)) as im:
            self.assertEqual(im.getexif()[0x0110], "KeepModel")
            im.load()

    def test_a_preview_found_past_the_first_piece_read(self):
        padding = bytes(1024 * 1024 - 20)
        for shift in range(0, 48, 7):  # across the end of a piece
            with self.subTest(shift):
                data = raw_file() + padding[shift:] + jpeg_preview()
                out = self._strip(data)
                self.assertEqual(list(_gps_of(out[data.rindex(b"\xff\xd8\xff") :])), [0])

    def test_a_preview_that_does_not_parse_leaves_the_rest_clean(self):
        preview = jpeg_preview().replace(b"MM\x00*", b"MM\x00!")
        data = raw_file(preview=preview)
        with self.assertLogs(_PREVIEW_LOGGER, level="WARNING"):
            self._strip(data)

    def test_past_the_most_previews_the_rest_is_still_cleaned(self):
        preview = jpeg_preview()
        data = raw_file() + preview * 65
        with self.assertLogs(_PREVIEW_LOGGER, level="WARNING"):
            f = _file(data)
            self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertEqual(list(_gps_of(out)), [0])
        first = data.index(preview)
        self.assertEqual(list(_gps_of(out[first : first + len(preview)])), [0])

    def test_a_text_that_cannot_be_read_leaves_the_rest_clean(self):
        for name, limit, block in (
            ("too long", 10, _XMP),
            ("nested too far", None, b"<a>" * 2000),
        ):
            with self.subTest(name):
                tiff = Tiff()
                first = tiff.ifd((0x02BC, _BYTE, block), (0x8825, _LONG, [position(tiff)]))
                data = tiff.done(first)
                with mock.patch(
                    "origin.views.utils.location_tiff.MAX_XMP_BYTES", limit or len(data)
                ):
                    with self.assertLogs(_PREVIEW_LOGGER, level="WARNING"):
                        f = _file(data)
                        self.assertTrue(strip_image_metadata(f))
                self.assertNotIn(struct.pack("<6I", *_DEGREES), _read(f))

    def test_a_tiff_looks_the_same(self):
        data = raw_file()
        with Image.open(io.BytesIO(data)) as im:
            before = im.tobytes()
        with Image.open(io.BytesIO(self._strip(data))) as im:
            self.assertEqual(im.tobytes(), before)
        self.assertEqual(before, _PIXELS)

    def test_a_file_with_no_position_is_not_written(self):
        tiff = Tiff()
        data = tiff.done(tiff.ifd((0x0110, _ASCII, _MODEL)))
        f = _file(data)
        with self.assertNoLogs(_LOGGER, level="INFO"):
            self.assertFalse(strip_image_metadata(f))
        self.assertEqual(_read(f), data)


class DoesNotParseTests(_Case):
    def test_kept_and_logged(self):
        cases = {}
        tiff = Tiff()
        cases["cut before the first directory"] = raw_file()[:200]
        cases["a directory outside the file"] = tiff.done(5000)

        tiff = Tiff()
        cases["a position outside the file"] = tiff.done(tiff.ifd((0x8825, _LONG, [5000])))

        tiff = Tiff()
        pixels = tiff.put(_PIXELS)
        gps = tiff.ifd((2, _RATIONAL, _DEGREES))
        start = gps + 2 + 8  # the value offset of its one entry
        tiff.data[start : start + 4] = struct.pack("<I", pixels)
        cases["a position that lies in the picture"] = tiff.done(
            tiff.ifd(
                (0x0111, _LONG, [pixels]),
                (0x0117, _LONG, [len(_PIXELS)]),
                (0x8825, _LONG, [gps]),
            )
        )

        tiff = Tiff()
        gps = tiff.ifd((2, _UNDEFINED, b"x" * 8))
        tiff.data[gps + 4 : gps + 6] = struct.pack("<H", 99)  # the type of its one entry
        cases["a position of a type not known"] = tiff.done(tiff.ifd((0x8825, _LONG, [gps])))

        for name, data in cases.items():
            with self.subTest(name):
                self._kept(data)

    def test_damaged_files_never_stop_an_upload(self):
        data = raw_file(preview=jpeg_preview())
        start, stop = data.index(_PIXELS), data.index(_PIXELS) + len(_PIXELS)
        with mock.patch("origin.views.utils.image_sanitize.logger"):
            with mock.patch("origin.views.utils.location_tiff.logger"):
                for at in range(len(data)):
                    if start < at < stop - 1:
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


class LargeRawTests(SimpleTestCase):
    def test_memory_does_not_grow_with_the_file(self):
        data = raw_file()
        f = TemporaryUploadedFile("a.dng", "image/x-adobe-dng", 0, None)
        self.addCleanup(f.close)
        f.write(data)
        f.seek(64 * 1024 * 1024)  # more of the raw picture: a hole in the file
        f.write(b"\x00")
        f.size = f.tell()
        tracemalloc.start()
        try:
            self.assertTrue(strip_image_metadata(f))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 * 1024 * 1024)
        with open(f.temporary_file_path(), "rb") as stored:
            self.assertNotIn(struct.pack("<6I", *_DEGREES), stored.read(len(data)))


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class RawUploadTests(AttachmentsBase):
    def test_a_raw_file_attached_to_a_task_is_stored_without_its_position(self):
        self.sign_in(self.user)
        data = raw_file(preview=jpeg_preview())
        for in_memory in (10_000_000, 0):
            with self.subTest(in_memory), override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=in_memory):
                res = self.client.post(
                    URL,
                    {
                        "task": self.task.task_id,
                        "attachment_id": -1,
                        "attached_type": "image/x-adobe-dng",
                        "attached_file": SimpleUploadedFile("a.dng", data),
                    },
                    format="multipart",
                )
                self.assertEqual(res.status_code, 201, res.data)
                stored = TaskAttachments.objects.order_by("-pk").first().attached_file
                with stored.open("rb") as fh:
                    out = fh.read()
                self.assertEqual(len(out), len(data))
                self.assertNotIn(struct.pack("<6I", *_DEGREES), out)
                self.assertNotIn(b"35,41.37N", out)
