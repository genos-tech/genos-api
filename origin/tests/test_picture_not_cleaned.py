"""An upload that can neither be decoded just now nor cleaned where it is, is refused,
to be sent again (MIP-3889).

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
from origin.views.utils import image_sanitize
from origin.views.utils.image_sanitize import PictureNotCleaned, strip_image_metadata

from .test_base import BaseAPITestCase
from .test_image_metadata_frames import _file, _read
from .test_large_decode_turn import _turned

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
