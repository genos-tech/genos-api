"""An uploaded HEIC or HEIF still picture is stored as a JPEG (MIP-3848).

Every picture here is made up; "SecretPhone" stands for a camera.
"""

import io
import struct
import threading
from unittest import mock

import pillow_heif
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from django.urls import reverse
from PIL import Image, ImageCms

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
)
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskAttachments, TaskMaster
from origin.views.utils import heif_rebuild, image_sanitize, upload_validation
from origin.views.utils.note_role import ROLE_OWNER
from origin.views.utils.upload_validation import check_attachment_upload

from .test_base import BaseAPITestCase
from .test_image_metadata_frames import _SECRETS, _exif, _save, make_heic
from .test_image_metadata_heic import _box, _content, _grid, _heic, _ispe

_PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
_RED = (200, 50, 50)


def _upload(data: bytes, name: str = "IMG_1.HEIC"):
    return SimpleUploadedFile(name, data, content_type="image/heic")


def _plain(size=(64, 32), mode="RGB", colour=_RED, **kwargs) -> bytes:
    image = Image.new(mode, size, colour)
    return _save(image, "HEIF", **kwargs)


def _numbers(primaries: int, curve: int) -> dict:
    return {
        "color_primaries": primaries,
        "transfer_characteristics": curve,
        "matrix_coefficients": 6,
        "full_range_flag": 1,
    }


def _deep(size=(64, 64)) -> bytes:
    """A made-up photo of 10 bits."""
    out = io.BytesIO()
    pillow_heif.from_bytes(mode="RGB;16", size=size, data=bytes(size[0] * size[1] * 6)).save(out)
    return out.getvalue()


def _parts(data: bytes) -> tuple[bytes, bytes]:
    """The settings and the coded picture of a made-up HEIC with one picture."""
    return _content(data, b"meta", b"iprp", b"ipco", b"hvcC"), _content(data, b"mdat")


def _sequence_settings(coding: bytes) -> bytes:
    pos = 23
    for _ in range(coding[22]):
        count = int.from_bytes(coding[pos + 1 : pos + 3], "big")
        pos += 3
        for _ in range(count):
            length = int.from_bytes(coding[pos : pos + 2], "big")
            unit = coding[pos + 2 : pos + 2 + length]
            if unit[0] >> 1 & 0x3F == 33:
                return unit
            pos += 2 + length
    raise AssertionError("no sequence settings")


def _tiled() -> bytes:
    """Two tiles of 64 by 64 side by side, as a phone tiles its photos."""
    coding, picture = _parts(_plain((64, 64)))
    return _heic(
        b"grid",
        b"hvc1",
        b"hvc1",
        tiles=(2, 3),
        hidden=(2, 3),
        held={1: _grid(128, 64, 1, 2), 2: picture, 3: picture},
        coding=_box(b"hvcC", coding),
        properties=_ispe(128, 64),
        has={1: (3,), 2: (1, 2), 3: (1, 2)},
    )


class HeicToJpegTests(SimpleTestCase):
    def setUp(self):
        # The size limit of a plan is read from the database.
        sized = mock.patch.object(upload_validation, "check_upload_size", return_value=None)
        sized.start()
        self.addCleanup(sized.stop)

    def _check(self, data: bytes, name: str = "IMG_1.HEIC"):
        upload, res = check_attachment_upload(None, _upload(data, name))
        self.assertIsNone(res)
        upload.file.seek(0)
        return upload, upload.file.read()

    def _jpeg(self, data: bytes, name: str = "IMG_1.HEIC"):
        upload, out = self._check(data, name)
        self.assertTrue(out.startswith(b"\xff\xd8\xff"))
        self.assertEqual(upload.mime, "image/jpeg")
        self.assertTrue(upload.file.name.endswith(".jpg"), upload.file.name)
        self.assertEqual(upload.file.content_type, "image/jpeg")
        self.assertEqual(upload.size_bytes, len(out))
        self.assertEqual(upload.file.size, len(out))
        image = Image.open(io.BytesIO(out))
        image.load()
        return upload, out, image

    def _kept(self, data: bytes):
        upload, out = self._check(data)
        self.assertEqual(upload.display_name, "IMG_1.HEIC")
        self.assertTrue(upload.file.name.endswith(".heic"), upload.file.name)
        self.assertEqual(out[4:8], b"ftyp")
        return out

    def test_the_name_and_the_type_are_those_of_a_jpeg(self):
        for name, shown in (
            ("IMG_1.HEIC", "IMG_1.jpg"),
            ("My photo.heif", "My photo.jpg"),
            ("photo", "photo.jpg"),
            ("Photo at 10.30.15", "Photo at 10.30.15.jpg"),
            ("IMG_1.jpeg", "IMG_1.jpg"),
            ("a" * 260 + ".heic", "a" * 250 + ".jpg"),
        ):
            with self.subTest(name[:20]):
                upload, _, _ = self._jpeg(_plain(), name)
                self.assertEqual(upload.display_name, shown)

    def test_a_turned_photo_is_upright(self):
        image = Image.new("RGB", (64, 32), _RED)
        image.paste((20, 20, 220), (0, 0, 32, 32))  # the left half, at the top once turned
        image.info["exif"] = _exif(6)
        _, _, out = self._jpeg(_save(image, "HEIF"))
        self.assertEqual(out.size, (32, 64))
        self.assertGreater(out.getpixel((16, 8))[2], 180)
        self.assertGreater(out.getpixel((16, 56))[0], 170)
        self.assertEqual(dict(out.getexif()), {})

    def test_a_cropped_photo_is_cut_as_it_says(self):
        plain = _save(Image.effect_noise((256, 256), 80).convert("RGB"), "HEIF")
        coding = _content(plain, b"meta", b"iprp", b"ipco", b"hvcC")
        crop = _box(b"clap", struct.pack(">8I", 32, 1, 16, 1, 0, 1, 0, 1))
        data = _heic(
            b"hvc1",
            held={1: _content(plain, b"mdat")},
            coding=_box(b"hvcC", coding),
            properties=_ispe(256, 256) + crop,
            has={1: (3, 2, 4)},
        )
        _, _, out = self._jpeg(data)
        self.assertEqual(out.size, (32, 16))

    def test_the_colour_profile_is_kept(self):
        _, _, out = self._jpeg(_plain(icc_profile=_PROFILE))
        self.assertEqual(out.info["icc_profile"], _PROFILE)
        for got, want in zip(out.getpixel((8, 8)), _RED):
            self.assertAlmostEqual(got, want, delta=4)

    def test_display_p3_given_as_numbers_gets_a_profile(self):
        _, _, out = self._jpeg(_plain(**_numbers(12, 13)))
        profile = ImageCms.ImageCmsProfile(io.BytesIO(out.info["icc_profile"]))
        self.assertIn("P3", ImageCms.getProfileDescription(profile))
        in_srgb = ImageCms.profileToProfile(
            out, profile, ImageCms.createProfile("sRGB"), outputMode="RGB"
        ).getpixel((8, 8))
        # (200, 50, 50) of Display P3 is a stronger red than the same numbers of sRGB.
        self.assertGreater(in_srgb[0], 212)
        self.assertLess(in_srgb[1], 40)

    def test_srgb_given_as_numbers_needs_no_profile(self):
        _, _, out = self._jpeg(_plain(**_numbers(1, 13)))
        self.assertNotIn("icc_profile", out.info)

    def test_colours_that_a_jpeg_cannot_show_stay_a_heic(self):
        for label, primaries, curve in (
            ("PQ", 9, 16),
            ("HLG", 9, 18),
            ("BT.2020", 9, 1),
        ):
            with self.subTest(label):
                self._kept(_plain(**_numbers(primaries, curve)))

    def test_no_place_camera_data_or_other_picture_is_left(self):
        data = make_heic(3, primary=1)
        _, out, image = self._jpeg(data)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        self.assertEqual(dict(image.getexif()), {})
        for key in ("exif", "xmp", "comment"):
            self.assertNotIn(key, image.info)
        self.assertEqual(getattr(image, "n_frames", 1), 1)
        self.assertEqual(image.size, (64, 48))  # the main picture, the second one

    def test_what_is_see_through_becomes_white(self):
        _, _, out = self._jpeg(_plain(mode="RGBA", colour=(200, 50, 50, 0)))
        self.assertEqual(out.mode, "RGB")
        self.assertGreater(min(out.getpixel((8, 8))), 250)

    def test_a_file_that_cannot_be_decoded_is_not_made_a_jpeg(self):
        out = self._kept(_heic(b"hvc1", b"mime", held={2: b"SecretPlace"}))
        self.assertNotIn(b"SecretPlace", out)

    def test_a_photo_over_the_limit_stays_a_heic(self):
        data = make_heic(1, primary=0)
        with mock.patch.object(image_sanitize, "_MAX_JPEG_FROM_HEIF_PIXELS", 64 * 32 - 1):
            out = self._kept(data)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)

    def test_the_limit_takes_the_usual_sizes_of_a_phone(self):
        for width, height in ((4032, 3024), (5712, 4284), (8064, 6048)):
            self.assertLessEqual(width * height, image_sanitize._MAX_JPEG_FROM_HEIF_PIXELS)

    def test_one_photo_at_a_time_is_decoded(self):
        with (
            mock.patch.object(image_sanitize, "_DECODE_WAIT_SECONDS", 0.01),
            image_sanitize._decoding_heif,  # another upload is being decoded
        ):
            self._kept(_plain())
        self._jpeg(_plain())  # the turn is free again

    def test_transparency_counts_with_the_pixels(self):
        image = mock.MagicMock(mode="RGBa", width=64, height=32)
        image.__enter__.return_value = image
        with (
            mock.patch.object(image_sanitize, "_MAX_JPEG_FROM_HEIF_PIXELS", 64 * 32 * 2 - 1),
            mock.patch.object(image_sanitize.Image, "open", return_value=image),
            mock.patch.object(image_sanitize, "coded_pixels", return_value=64 * 32),
            mock.patch.object(image_sanitize, "usual_picture", return_value=(64 * 32, 64 * 32)),
            self.assertRaises(image_sanitize._TooLargeToDecode),
        ):
            image_sanitize._jpeg_of_heif(b"")

    def test_a_grey_picture_gets_no_profile_of_three_colours(self):
        _, _, out = self._jpeg(_plain(mode="L", colour=90, **_numbers(12, 13)))
        self.assertEqual(out.mode, "L")
        self.assertNotIn("icc_profile", out.info)

    def _converted(self, data: bytes) -> bool:
        return image_sanitize.heic_to_jpeg(_upload(data))

    def test_a_photo_made_of_tiles_is_converted(self):
        _, _, out = self._jpeg(_tiled())
        self.assertEqual(out.size, (128, 64))
        with mock.patch.object(heif_rebuild, "_MAX_PART_PIXELS", 64 * 64 - 1):
            self.assertFalse(self._converted(_tiled()))

    def test_10_bits_and_full_colour_resolution_stay_a_heic(self):
        deep = _deep()
        full = _save(Image.new("RGB", (64, 64), _RED), "HEIF", chroma=444)
        self.assertEqual(Image.open(io.BytesIO(deep)).info["bit_depth"], 10)
        self.assertEqual(_parts(full)[0][16] & 3, 3)
        for name, data in (("10 bits", deep), ("4:4:4", full)):
            with self.subTest(name):
                self.assertFalse(self._converted(data))

    def test_what_the_pictures_own_settings_say_counts(self):
        data = bytearray(_deep())
        at = data.index(b"hvcC") + 4
        data[at + 17] = data[at + 18] = 0xF8  # the summary now says 8 bits
        self.assertFalse(self._converted(bytes(data)))

    def test_a_photo_with_settings_among_its_data_stays_a_heic(self):
        coding, picture = _parts(_plain((64, 64)))
        unit = _sequence_settings(coding)
        for held, converted in ((picture, True), (struct.pack(">I", len(unit)) + unit, False)):
            data = _heic(
                b"hvc1",
                held={1: held if converted else held + picture},
                coding=_box(b"hvcC", coding),
            )
            self.assertEqual(self._converted(data), converted)

    def test_a_cropped_photo_counts_before_its_cut(self):
        coding, picture = _parts(_save(Image.effect_noise((256, 256), 80).convert("RGB"), "HEIF"))
        crop = _box(b"clap", struct.pack(">8I", 32, 1, 16, 1, 0, 1, 0, 1))
        data = _heic(
            b"hvc1",
            held={1: picture},
            coding=_box(b"hvcC", coding),
            properties=_ispe(256, 256) + crop,
            has={1: (3, 2, 4)},
        )
        with mock.patch.object(image_sanitize, "_MAX_JPEG_FROM_HEIF_PIXELS", 256 * 256 - 1):
            self.assertFalse(self._converted(data))
        self.assertTrue(self._converted(data))

    def test_no_more_than_a_few_uploads_wait_for_a_turn(self):
        places = threading.BoundedSemaphore(1)
        with mock.patch.object(image_sanitize, "_waiting_heif", places):
            with places:  # all are taken
                self.assertFalse(self._converted(_plain()))
            self.assertTrue(self._converted(_plain()))
            self.assertTrue(self._converted(_plain()))  # the place is given back

    def test_a_moving_picture_is_not_made_a_jpeg(self):
        data = _plain() + _box(b"moov", b"")
        self.assertFalse(image_sanitize.heic_to_jpeg(_upload(data)))

    def test_other_files_are_left_to_the_other_steps(self):
        for data in (b"%PDF-1.7", _save(Image.new("RGB", (8, 8)), "JPEG")):
            self.assertFalse(image_sanitize.heic_to_jpeg(_upload(data)))


class HeicUploadRouteTests(BaseAPITestCase):
    """Every attachment route says that it stored a JPEG."""

    def setUp(self):
        super().setUp()
        self.authenticate()
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Files", owner=self.user, project_system_user=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, reporter=self.user, title="t", status="Open"
        )
        self.channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Files GM", owner=self.user
        )
        ChannelMember.objects.create(channel=self.channel, user=self.user, role="owner")

    def _post(self, url, field, **data):
        data[field] = _upload(make_heic(1, primary=0))
        res = self.client.post(url, data, format="multipart")
        self.assertIn(res.status_code, (200, 201), res.data)
        return res.data

    def _stored_is_jpeg(self, stored):
        with stored.open("rb") as file:
            self.assertEqual(file.read(3), b"\xff\xd8\xff")

    def test_task_attachment(self):
        data = self._post(
            "/api/v2/task/attachment/",
            "attached_file",
            task=self.task.task_id,
            attachment_id=-1,
            attached_type="image/heic",
        )
        self.assertEqual(data["name"], "IMG_1.jpg")
        self.assertEqual(data["attached_type"], "image/jpeg")
        row = TaskAttachments.objects.get(task=self.task)
        self.assertEqual(row.attached_type, "image/jpeg")
        self.assertEqual(row.original_filename, "IMG_1.jpg")
        self._stored_is_jpeg(row.attached_file)

    def test_message_attachment(self):
        message = Message.objects.create(
            channel=self.channel, sender=self.user, seq=1, body={"text": "hi"}, body_text="hi"
        )
        data = self._post(reverse("v3_message_attachments", args=[message.id]), "file")
        self.assertEqual(data["fileName"], "IMG_1.jpg")
        self.assertEqual(data["mime"], "image/jpeg")
        row = MessageAttachment.objects.get(id=data["id"])
        self.assertEqual(row.size_bytes, row.file.size)
        self._stored_is_jpeg(row.file)

    def _assert_said(self, data, url_key):
        self.assertTrue(data[url_key].endswith(".jpg"), data[url_key])
        self.assertEqual(data["name"], "IMG_1.jpg")
        self.assertEqual(data["mime"], "image/jpeg")

    def test_channel_inline_upload(self):
        data = self._post(reverse("v3_channel_inline_upload", args=[self.channel.id]), "file")
        self._assert_said(data, "url")

    def test_task_body_attachment(self):
        data = self._post(
            "/api/v2/task/body/attachment/",
            "body_attachment_file",
            task_id=self.task.task_id,
            uploader=str(self.user.id),
        )
        self._assert_said(data, "taskBodyAttachmentUrl")

    def test_personal_note_attachment(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="n", body=[]
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_id=note.note_id, note_type=1, role_id=ROLE_OWNER
        )
        data = self._post(
            "/api/v2/note/personal/attachment/",
            "note_attachment_file",
            note_id=note.note_id,
            uploader=str(self.user.id),
        )
        self._assert_said(data, "noteAttachmentUrl")

    def test_task_note_attachment(self):
        note = TaskNoteMaster.objects.create(
            team=self.team, project=self.project, task=self.task, title="N", owner=self.user
        )
        data = self._post(
            "/api/v2/note/task/attachment/",
            "note_attachment_file",
            note_id=note.note_id,
            uploader=str(self.user.id),
        )
        self._assert_said(data, "noteAttachmentUrl")

    def test_chat_note_attachment(self):
        note = ChatNoteMaster.objects.create(
            team=self.team,
            owner=self.user,
            title="From the GM",
            body=[],
            chat_type=ChannelKind.GM,
            channel=self.channel,
            is_thread=False,
        )
        data = self._post(
            "/api/v2/note/chat/attachment/",
            "note_attachment_file",
            note_id=note.note_id,
            uploader=str(self.user.id),
            chat_type=ChannelKind.GM,
            chat_id=str(self.channel.id),
            is_thread="false",
        )
        self._assert_said(data, "noteAttachmentUrl")

    def test_other_files_are_answered_as_before(self):
        res = self.client.post(
            reverse("v3_channel_inline_upload", args=[self.channel.id]),
            {"file": SimpleUploadedFile("a.txt", b"x")},
            format="multipart",
        )
        self.assertEqual(set(res.data), {"url"})
