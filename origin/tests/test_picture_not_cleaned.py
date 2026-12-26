"""An upload that is not decoded and cannot be cleaned where it is, is refused: one that gets
no turn (MIP-3889), and one of more parts than are opened (MIP-3944).

Every picture here is made up.
"""

import fcntl
import os
import tempfile
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings

from origin.models.common.team_emoji_models import TeamEmojiMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.picture_decode import process
from origin.views.utils import image_chunks, image_sanitize, picture_parts
from origin.views.utils.image_sanitize import PictureNotCleaned, strip_image_metadata

from .test_base import BaseAPITestCase
from .test_image_metadata_frames import _file, _read
from .test_large_decode_turn import _turned
from .test_picture_part_limit import _chunk, _png, _segment, _webp

_LARGE = (2600, 2000)


def _without_its_end(fmt: str) -> bytes:
    """A large picture that its decoder reads and the cleaner of its format does not."""
    data = _turned(_LARGE, fmt)
    if fmt == "PNG":
        return data[:-12]  # no IEND
    # A segment whose length is too short to be one.
    return data[:2] + b"\xff\xfe\x00\x00" + data[2:]


def _sent(data: bytes) -> SimpleUploadedFile:
    return SimpleUploadedFile("a.png", data, content_type="image/png")


class _HeldTurn:
    def take_the_turn(self):
        lock = os.open(process.LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        patcher = mock.patch.object(process, "WAIT_SECONDS", 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)


class CleanerTests(_HeldTurn, SimpleTestCase):
    def test_with_no_turn_it_is_not_taken(self):
        self.take_the_turn()
        for fmt, data in (("PNG", _without_its_end("PNG")), ("JPEG", _without_its_end("JPEG"))):
            with self.subTest(fmt):
                f = _file(f"a.{fmt.lower()}", data)
                with self.assertRaises(PictureNotCleaned):
                    strip_image_metadata(f)
                self.assertEqual(_read(f), data)

    def test_a_webp_whose_chunks_are_not_read_is_not_taken_either(self):
        self.take_the_turn()
        with (
            mock.patch.object(image_sanitize, "strip_webp", return_value=None),
            self.assertRaises(PictureNotCleaned),
        ):
            strip_image_metadata(_file("a.webp", _turned(_LARGE, "WEBP")))

    def test_one_that_can_be_cleaned_is_taken(self):
        self.take_the_turn()
        self.assertTrue(strip_image_metadata(_file("a.png", _turned(_LARGE, "PNG"))))


_MANY = picture_parts.MOST_PARTS + 1


class OverThePartLimitTests(SimpleTestCase):
    """The turn is free: the file is not opened for what it is made of."""

    def test_one_that_cannot_be_cleaned_is_not_taken(self):
        jpeg = _turned((640, 480))
        for fmt, data in (
            # A segment whose length is too short to be one.
            ("jpg", jpeg[:2] + _segment(0xFE) * _MANY + b"\xff\xfe\x00\x00" + jpeg[2:]),
            # More segments than the cleaner reads.
            ("jpg", jpeg[:2] + _segment(0xFE) * image_chunks._MAX_CHUNKS + jpeg[2:]),
            ("png", _png(_chunk(b"prVt") * _MANY)[:-12]),  # no IEND
            ("webp", _webp(_MANY)[:-1]),  # shorter than it says
        ):
            with self.subTest(fmt):
                f = _file(f"a.{fmt}", data)
                with self.assertRaises(PictureNotCleaned):
                    strip_image_metadata(f)
                self.assertEqual(_read(f), data)

    def test_one_that_can_be_cleaned_is_taken(self):
        for fmt, data in (
            ("jpg", _turned((640, 480))[:2] + _segment(0xFE, b"a note") * _MANY),
            ("png", _png(_chunk(b"tEXt", b"k\x00a note") * _MANY)),
        ):
            with self.subTest(fmt):
                if fmt == "jpg":
                    data += _turned((640, 480))[2:]
                f = _file(f"a.{fmt}", data)
                self.assertTrue(strip_image_metadata(f))
                self.assertNotIn(b"a note", _read(f))


class LockFileErrorTests(SimpleTestCase):
    """A turn whose lock cannot be had is no turn."""

    def _no_lock_file(self):
        # A folder cannot be opened to be written.
        return mock.patch.object(process, "LOCK_PATH", tempfile.gettempdir())

    def _no_lock(self):
        return mock.patch.object(process.fcntl, "flock", side_effect=OSError(37, "no locks"))

    def test_it_is_busy(self):
        for name, broken in (("open", self._no_lock_file), ("lock", self._no_lock)):
            # More times than there are places in the line, so each gives its place back.
            with self.subTest(name), broken():
                for _ in range(8):
                    with self.assertRaisesRegex(process.Busy, "no turn"):
                        with process.turn_for(10**7):
                            pass
                    with self.assertRaisesRegex(process.Busy, "no turn"):
                        process.decode("heif", b"", most_pixels=1)

    def test_an_error_of_the_work_in_the_turn_is_not(self):
        with self.assertRaises(OSError) as raised:
            with process.turn_for(10**7):
                raise OSError("the work")
        self.assertNotIsInstance(raised.exception, process.Busy)

    def test_a_picture_that_needs_the_turn_and_cannot_be_cleaned_is_not_taken(self):
        data = _without_its_end("PNG")
        f = _file("a.png", data)
        with self._no_lock_file(), self.assertRaises(PictureNotCleaned):
            strip_image_metadata(f)
        self.assertEqual(_read(f), data)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class RouteTests(_HeldTurn, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate()
        self.take_the_turn()

    def _assert_to_be_sent_again(self, response):
        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(response.json()["code"], "picture_busy")
        self.assertEqual(response["Retry-After"], "5")

    def test_an_avatar(self):
        before = self.user.profile_image_url.name
        response = self.client.put(
            "/api/v2/user/profile/image/",
            {"user_profile_image": _sent(_without_its_end("PNG"))},
            format="multipart",
        )
        self._assert_to_be_sent_again(response)
        self.user.refresh_from_db()
        self.assertEqual(self.user.profile_image_url.name, before)

    def test_an_emoji(self):
        data = _without_its_end("PNG")
        self.assertLess(len(data), 512 * 1024)
        response = self.client.post(
            "/api/v2/team-emoji/",
            {
                "team_id": str(self.team.team_id),
                "name": "busy",
                "file": _sent(data),
            },
            format="multipart",
        )
        self._assert_to_be_sent_again(response)
        self.assertFalse(TeamEmojiMaster.objects.filter(team=self.team, name="busy").exists())

    def test_an_attachment(self):
        response = self.client.post(
            "/api/v2/task/attachment/",
            {
                "task": self.new_task().task_id,
                "attachment_id": -1,
                "attached_type": "image/png",
                "attached_file": _sent(_without_its_end("PNG")),
            },
            format="multipart",
        )
        self._assert_to_be_sent_again(response)

    def new_task(self):
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Files", owner=self.user, project_system_user=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return TaskMaster.objects.create(
            team=self.team, project=project, reporter=self.user, title="t", status="Open"
        )
