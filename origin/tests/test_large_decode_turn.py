"""Large pictures are decoded one at a time, by uploads and by small copies alike (MIP-3889).

Every picture here is made up.
"""

import fcntl
import io
import os
import tempfile
import threading
import time
from unittest import mock

from django.test import SimpleTestCase
from PIL import Image

from origin.picture_decode import process
from origin.services import small_pictures
from origin.views.utils import image_sanitize
from origin.views.utils.image_sanitize import strip_image_metadata

from .test_image_metadata_frames import _exif, _file, _read, _save
from .test_media_small_pictures import SmallPictureBase

_LARGE, _SMALL = (2600, 2000), (640, 480)
_MAKE, _ORIENTATION = 0x010F, 0x0112


def _turned(size: tuple[int, int], fmt: str = "JPEG") -> bytes:
    """A picture whose tag says to turn it a quarter, with a block that is to go."""
    return _save(Image.new("RGB", size, (200, 30, 30)), fmt, exif=_exif(6))


class _HeldTurn:
    """Another process has the turn."""

    def take_the_turn(self):
        lock = os.open(process.LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)


class UploadTurnTests(_HeldTurn, SimpleTestCase):
    def setUp(self):
        super().setUp()
        # A turn of its own: the tests running beside this one share the machine's.
        own = tempfile.TemporaryDirectory()
        self.addCleanup(own.cleanup)
        lock = mock.patch.object(process, "LOCK_PATH", os.path.join(own.name, "turn.lock"))
        lock.start()
        self.addCleanup(lock.stop)

    def _stripped(self, data: bytes, name: str = "a.jpg") -> Image.Image:
        f = _file(name, data)
        self.assertTrue(strip_image_metadata(f))
        im = Image.open(io.BytesIO(_read(f)))
        self.assertNotIn(_MAKE, im.getexif())
        return im

    def test_a_large_picture_that_gets_no_turn_is_cleaned_without_decoding(self):
        self.take_the_turn()
        with mock.patch.object(process, "WAIT_SECONDS", 0.2):
            for fmt, name in (("JPEG", "a.jpg"), ("PNG", "a.png")):
                with (
                    self.subTest(fmt),
                    self.assertLogs(image_sanitize.logger, level="INFO") as said,
                ):
                    kept = self._stripped(_turned(_LARGE, fmt), name)
                    self.assertEqual(kept.size, _LARGE)
                    # Not turned in its pixels, so the tag that turns it stays.
                    self.assertEqual(kept.getexif().get(_ORIENTATION), 6)
                    self.assertIn("Busy", said.output[0])

    def test_a_picture_of_few_pixels_needs_no_turn(self):
        self.take_the_turn()
        with mock.patch.object(process, "WAIT_SECONDS", 0.2):
            self.assertEqual(self._stripped(_turned(_SMALL)).size, _SMALL[::-1])

    def test_a_webp_takes_the_turn_at_fewer_pixels(self):
        self.take_the_turn()
        with mock.patch.object(process, "WAIT_SECONDS", 0.2):
            with self.assertLogs(image_sanitize.logger, level="INFO"):
                im = self._stripped(_turned((1400, 1000), "WEBP"), "a.webp")
        self.assertEqual(im.size, (1400, 1000))

    def test_large_pictures_sent_at_once_are_decoded_one_at_a_time(self):
        data = _turned(_LARGE)
        real = image_sanitize._upright
        decoding, most = [], []

        def upright(*args, **kwargs):
            decoding.append(1)
            most.append(len(decoding))
            time.sleep(0.05)
            decoding.pop()
            return real(*args, **kwargs)

        sizes = []
        # Long enough for five decodes in a row on a busy machine (MIP-4284). One that got no
        # turn in time would be kept unturned with its orientation tag, which is not this test.
        with (
            mock.patch.object(process, "WAIT_SECONDS", 600),
            mock.patch.object(image_sanitize, "_upright", upright),
        ):
            threads = [
                threading.Thread(target=lambda: sizes.append(self._stripped(data).size))
                for _ in range(5)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(sizes, [_LARGE[::-1]] * 5)
        self.assertEqual(max(most), 1)

    def test_only_some_of_the_requests_of_a_process_wait(self):
        taken = 0
        while process._waiting.acquire(blocking=False):
            taken += 1
        self.addCleanup(lambda: [process._waiting.release() for _ in range(taken)])
        # Fewer than the threads of a server process (8).
        self.assertEqual(taken, 6)
        with self.assertRaises(process.Busy):
            with process.turn_for(10**7):
                pass
        # A picture decoded in a process of its own waits in the same line.
        with self.assertRaisesRegex(process.Busy, "waiting"):
            process.decode("heif", b"", most_pixels=1)


class SmallCopyTurnTests(_HeldTurn, SmallPictureBase):
    def test_a_large_picture_gets_its_copy_another_time(self):
        name = self.jpeg(size=_LARGE)
        self.take_the_turn()
        with mock.patch.object(small_pictures, "_DECODER_WAIT_SECONDS", 0.2):
            self.assert_original(name)

        self.assertFalse(self.copy_of(name).exists())

    def test_a_picture_of_few_pixels_needs_no_turn(self):
        name = self.jpeg(size=(1600, 800))
        self.take_the_turn()

        self.assertEqual(self.get(name, 800)["X-Media-Variant"], "w800")

    def test_a_kept_copy_needs_no_turn(self):
        name = self.jpeg(size=_LARGE)
        self.body(self.get(name, 800))
        self.take_the_turn()

        self.assertEqual(self.get(name, 800)["X-Media-Variant"], "w800")
