"""A HEIC or AVIF is decoded in a process of its own, held in memory and time.

Every file here is made up; "SecretPhone" stands for a camera.

Measured in the api image (31 and 2 cores alike): what a child takes at its largest, and
the least limit (`process.MEMORY_BYTES`, 768 MB) under which it still finishes.

| File                               | Time  | Peak   | Least limit |
| ---------------------------------- | ----- | ------ | ----------- |
| HEIC, 12 million pixels            | 6.3 s | 426 MB | 400 MB      |
| HEIC, 12 million pixels of noise   | 6.2 s | 467 MB | 515 MB      |
| HEIC, 8 pictures, 12 million in all| 6.2 s | 218 MB | 239 MB      |
| AVIF, 12 million pixels            | 1.4 s | 403 MB | 469 MB      |
| AVIF, 12 million, with transparency| 1.5 s | 453 MB | 526 MB      |

HEIC and AVIF of 24 and 48 million pixels are over the limit of pixels: the child is not
started (0.4 s, and no memory to speak of).
"""

import fcntl
import io
import os
from unittest import mock

from django.test import SimpleTestCase
from PIL import Image, ImageFile

from origin.picture_decode import child, process
from origin.views.utils import image_sanitize
from origin.views.utils.image_sanitize import strip_image_metadata

from .test_image_decode_memory import _flat, _not_all_known, _tile
from .test_image_metadata_frames import _exif, _file, _read, _save
from .test_image_metadata_heic import _box, _heic

_SECRETS = (b"SecretPhone", b"SecretPlace", b"SecretNote")


def _with_exif(fmt: str) -> bytes:
    return _save(Image.new("RGB", (640, 480), (200, 30, 30)), fmt, exif=_exif(), quality=50)


def _sharing_one_block(pictures: int, block: int) -> bytes:
    """`pictures` small listed pictures that all name one metadata block of `block` bytes."""
    settings, coded = _tile(64)
    numbers = range(1, pictures + 1)
    exif = pictures + 1
    return _heic(
        *(b"hvc1",) * pictures,
        b"Exif",
        coding=settings,
        held={**dict.fromkeys(numbers, coded), exif: bytes(4) + b"SecretPhone" + bytes(block)},
        references=((b"cdsc", exif, tuple(numbers)),),
        has={**dict.fromkeys(numbers, (1, 2)), exif: ()},
    )


class _Case(SimpleTestCase):
    def _strip(self, name: str, data: bytes) -> bytes:
        f = _file(name, data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        return out


class DecodedApartTests(_Case):
    def test_the_server_process_loads_no_heic_or_avif(self):
        for fmt, name in (("HEIF", "a.heic"), ("AVIF", "a.avif")):
            with self.subTest(fmt):
                data = _with_exif(fmt)
                with (
                    _not_all_known(),
                    mock.patch.object(
                        ImageFile.ImageFile, "load", side_effect=AssertionError("decoded here")
                    ) as loaded,
                    mock.patch.object(image_sanitize, "_without_decoding_boxes", return_value=None),
                ):
                    out = self._strip(name, data)
                loaded.assert_not_called()
                with Image.open(io.BytesIO(out)) as im:
                    self.assertEqual(im.size, (640, 480))

    def test_a_child_over_a_limit_leaves_the_cleaning_that_does_not_decode(self):
        for label, setting, value in (
            ("memory", "MEMORY_BYTES", 40 * 1024 * 1024),
            ("time", "SECONDS", 0.01),
        ):
            for fmt, name in (("HEIF", "a.heic"), ("AVIF", "a.avif")):
                with self.subTest(label, fmt=fmt):
                    data = _save(Image.new("RGB", (4032, 3024)), fmt, exif=_exif(), quality=50)
                    with (
                        _not_all_known(),
                        mock.patch.object(process, setting, value),
                        self.assertLogs(process.logger, level="WARNING"),
                    ):
                        out = self._strip(name, data)
                    self._shows(out, (4032, 3024))

    def _shows(self, data: bytes, size: tuple[int, int] = (640, 480)) -> None:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            self.assertEqual(im.size, size)

    def test_a_moving_file_that_is_not_decoded_keeps_its_still_picture(self):
        data = _with_exif("HEIF")
        moving = data + _box(b"moov", b"SecretNote")
        with mock.patch.object(process, "decode", side_effect=process.NotDecoded("no turn")):
            out = self._strip("a.heic", moving)
        self._shows(out)

    def test_one_picture_is_decoded_at_a_time_on_the_machine(self):
        lock = os.open(process.LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with mock.patch.object(process, "WAIT_SECONDS", 0.2):
            with self.assertRaisesRegex(process.NotDecoded, "being decoded"):
                process.decode("heif", _with_exif("HEIF"), most_pixels=10**7)
        fcntl.flock(lock, fcntl.LOCK_UN)
        self.assertTrue(process.decode("heif", _with_exif("HEIF"), most_pixels=10**7))

    def test_no_turn_is_told_apart_from_a_picture_that_does_not_decode(self):
        lock = os.open(process.LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with self.assertRaises(process.Busy):
            process.decode("heif", _with_exif("HEIF"), wait=0.2, most_pixels=10**7)
        fcntl.flock(lock, fcntl.LOCK_UN)
        with self.assertLogs(process.logger, level="WARNING"):
            with self.assertRaises(process.NotDecoded) as said:
                process.decode("heif", b"not a picture", most_pixels=10**7)
        self.assertNotIsInstance(said.exception, process.Busy)

    def test_uploads_beyond_those_waiting_are_not_held(self):
        held = [process._waiting.acquire(blocking=False) for _ in range(4)]
        self.addCleanup(lambda: [process._waiting.release() for one in held if one])
        with self.assertRaisesRegex(process.NotDecoded, "waiting"):
            process.decode("heif", b"", most_pixels=1)

    def test_the_child_has_none_of_the_server_settings(self):
        with mock.patch.dict(os.environ, {"DJANGO_SECRET_KEY": "x", "DATABASE_URL": "y"}):
            self.assertLessEqual(
                set(process._environment()), {"MALLOC_ARENA_MAX", "PATH", "LD_LIBRARY_PATH"}
            )


class MadeFileTests(_Case):
    def test_a_file_over_the_memory_limit_is_built_without_decoding(self):
        data = _sharing_one_block(100, 4 * 1024 * 1024)
        with (
            _not_all_known(),
            mock.patch.object(process, "MEMORY_BYTES", 256 * 1024 * 1024),
            mock.patch.object(ImageFile.ImageFile, "load", side_effect=AssertionError("here")),
            self.assertLogs(process.logger, level="WARNING"),
        ):
            out = self._strip("a.heic", data)
        self.assertLess(len(out), 64 * 1024)

    def test_nothing_is_decoded_where_the_memory_limit_is_not_held(self):
        with mock.patch("resource.setrlimit"):
            with self.assertRaisesRegex(RuntimeError, "not held"):
                child.limit(64 * 1024 * 1024, 1024 * 1024 * 1024)

    def test_a_picture_whose_sizes_differ_is_cleaned(self):
        data = bytearray(_flat((4000, 4000), "HEIF"))
        at = data.index(b"ispe") + 8
        data[at : at + 8] = bytes((0, 0, 0, 64, 0, 0, 0, 64))
        with _not_all_known():
            self._strip("a.heic", bytes(data) + _box(b"free", b"SecretNote"))
