"""`/media/<path>?w=800` answers with a smaller copy of a picture (MIP-3613).

The copy is made on the first request, only after the access rule of the
original has admitted the person, has no address of its own, and is deleted
with its original.
"""

import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pillow_heif
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.management import call_command
from PIL import Image
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.picture_decode import process
from origin.services import small_pictures
from origin.tests.test_base import BaseAPITestCase

pillow_heif.register_heif_opener()  # to make and read the pictures here

_ORIENTATION = 0x0112
_GPS = 0x8825


def _noise(mode: str, size: tuple[int, int]) -> Image.Image:
    """A picture that does not compress to nothing, so a smaller one is smaller in bytes too."""
    bands = [Image.effect_noise(size, 64) for _ in mode]
    return bands[0] if len(bands) == 1 else Image.merge(mode, bands)


def _bytes(im: Image.Image, fmt: str, **options) -> bytes:
    out = io.BytesIO()
    im.save(out, fmt, **options)
    return out.getvalue()


class SmallPictureBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        # A media root per test: parallel test processes can reuse each other's row ids.
        folder = tempfile.TemporaryDirectory(prefix="test-media-small-")
        self.addCleanup(folder.cleanup)
        self.media = Path(folder.name)
        media_root = self.settings(MEDIA_ROOT=folder.name)
        media_root.enable()
        self.addCleanup(media_root.disable)
        self.mine = ProjectMaster.objects.create(
            team=self.team, project_name="Mine", owner=self.user
        )
        ProjectMembers.objects.create(team=self.team, project=self.mine, attendee=self.user)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.mine, title="Mine", status="Open", reporter=self.user
        )
        self.as_user()

    def as_user(self, user=None):
        """The refresh cookie: the way a browser or the phone app loads a picture."""
        self.client.cookies["refresh"] = str(RefreshToken.for_user(user or self.user))

    def put(self, relpath: str, content: bytes) -> Path:
        target = self.media / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target

    def picture(self, name: str, content: bytes) -> str:
        """Store `content` as an attachment of my task; returns its storage name."""
        stored = f"task_attachments/{self.task.task_id}/{name}"
        self.put(stored, content)
        return stored

    def jpeg(self, name="photo.jpg", size=(2000, 1000), **options) -> str:
        return self.jpeg_of(_noise("RGB", size), name, **options)

    def jpeg_of(self, im: Image.Image, name: str, **options) -> str:
        return self.picture(name, _bytes(im, "JPEG", quality=92, **options))

    def get(self, name: str, width=None, **headers):
        url = f"/media/{name}"
        return self.client.get(url if width is None else f"{url}?w={width}", **headers)

    def body(self, response) -> bytes:
        return b"".join(response.streaming_content)

    def opened(self, response) -> Image.Image:
        return Image.open(io.BytesIO(self.body(response)))

    def stored(self, name: str) -> bytes:
        return (self.media / name).read_bytes()

    def copy_of(self, name: str, width=800) -> Path:
        return self.media / "_small" / str(width) / name

    def assert_original(self, name: str, width="800"):
        response = self.get(name, width)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Media-Variant"], "original")
        self.assertEqual(self.body(response), self.stored(name))
        return response


class TestSmallPicture(SmallPictureBase):
    def test_a_wide_picture_comes_800_wide(self):
        name = self.jpeg()

        response = self.get(name, 800)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Media-Variant"], "w800")
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertEqual(response["Cache-Control"], "private, no-cache")
        self.assertTrue(
            response["Content-Disposition"].startswith('attachment; filename="photo.jpg"')
        )
        content = self.body(response)
        self.assertEqual(Image.open(io.BytesIO(content)).size, (800, 400))
        self.assertLess(len(content), len(self.stored(name)))

    def test_without_a_width_nothing_changes(self):
        name = self.jpeg()

        response = self.get(name)

        self.assertNotIn("X-Media-Variant", response)
        self.assertEqual(self.body(response), self.stored(name))
        self.assertFalse(self.copy_of(name).exists())

    def test_the_copy_is_made_once(self):
        name = self.jpeg()
        first = self.body(self.get(name, 800))

        with mock.patch.object(small_pictures, "_make", side_effect=AssertionError("made again")):
            second = self.body(self.get(name, 800))

        self.assertEqual(first, second)

    def test_the_copy_is_there_when_the_next_request_gets_its_turn(self):
        name = self.jpeg()
        there = []
        with mock.patch.object(small_pictures, "_decoding") as decoding:
            decoding.release.side_effect = lambda: there.append(self.copy_of(name).exists())
            self.body(self.get(name, 800))

        self.assertEqual(there, [True])

    def test_a_replaced_original_gets_a_new_copy(self):
        name = self.jpeg(size=(2000, 1000))
        self.body(self.get(name, 800))
        path = self.put(name, _bytes(_noise("RGB", (1600, 1600)), "JPEG"))
        later = self.copy_of(name).stat().st_mtime + 10
        os.utime(path, (later, later))

        self.assertEqual(self.opened(self.get(name, 800)).size, (800, 800))

    def test_a_copy_already_held_is_not_sent_again(self):
        name = self.jpeg()
        first = self.get(name, 800)
        self.body(first)

        again = self.get(name, 800, HTTP_IF_MODIFIED_SINCE=first["Last-Modified"])

        self.assertEqual(again.status_code, 304)

    def test_a_turned_photo_comes_upright_and_without_its_other_blocks(self):
        exif = Image.Exif()
        exif[_ORIENTATION] = 6  # turn a quarter clockwise to show
        exif[_GPS] = {1: "N", 2: (35.0, 41.0, 0.0)}
        name = self.jpeg(size=(2000, 1200), exif=exif.tobytes())  # shown 1200 wide, 2000 high

        small = self.opened(self.get(name, 800))

        self.assertEqual(small.size, (800, 1333))
        self.assertEqual(dict(small.getexif()), {})

    def test_a_png_keeps_no_text_of_the_original(self):
        exif = Image.Exif()
        exif[_GPS] = {1: "N", 2: (35.0, 41.0, 0.0)}
        im = _noise("RGBA", (1200, 600))
        name = self.picture("shot.png", _bytes(im, "PNG", exif=exif.tobytes()))

        response = self.get(name, 800)
        small = self.opened(response)

        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(small.size, (800, 400))
        self.assertEqual(small.mode, "RGBA")
        self.assertEqual(dict(small.getexif()), {})

    def test_an_opaque_png_comes_as_a_jpeg(self):
        im = _noise("RGB", (1600, 800)).convert("RGBA")
        name = self.picture("screen.png", _bytes(im, "PNG"))

        response = self.get(name, 800)

        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertTrue(
            response["Content-Disposition"].startswith('attachment; filename="screen.jpg"')
        )
        self.assertEqual(self.opened(response).size, (800, 400))

    def test_the_colour_profile_is_kept(self):
        from PIL import ImageCms

        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        name = self.jpeg(icc_profile=profile)

        self.assertEqual(self.opened(self.get(name, 800)).info.get("icc_profile"), profile)

    def test_a_gray_profile_stays_only_with_a_gray_copy(self):
        # Only the colour space of the header is read; the rest is carried as it is.
        profile = bytes(16) + b"GRAY" + bytes(108)
        gray = self.jpeg_of(_noise("L", (1600, 800)), "gray.jpg", icc_profile=profile)
        see_through = self.picture(
            "see-through.png", _bytes(_noise("LA", (1600, 800)), "PNG", icc_profile=profile)
        )

        self.assertEqual(self.opened(self.get(gray, 800)).info.get("icc_profile"), profile)
        small = self.opened(self.get(see_through, 800))
        self.assertEqual(small.mode, "RGBA")
        self.assertIsNone(small.info.get("icc_profile"))

    def test_a_heic_photo_comes_as_a_jpeg(self):
        name = self.picture("photo.heic", _bytes(_noise("RGB", (1600, 1200)), "HEIF", quality=95))

        response = self.get(name, 800)

        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertEqual(self.opened(response).size, (800, 600))

    def test_a_jpeg_of_several_pictures_shows_its_first(self):
        first, second = _noise("RGB", (1600, 800)), _noise("RGB", (1600, 800))
        name = self.picture(
            "stereo.jpg", _bytes(first, "MPO", save_all=True, append_images=[second])
        )

        self.assertEqual(self.opened(self.get(name, 800)).size, (800, 400))

    def test_a_palette_picture_keeps_its_see_through_colour(self):
        im = Image.new("P", (1600, 800), 0)
        im.putpalette([255, 0, 0, 0, 0, 255] + [0] * 762)
        im.paste(1, (0, 0, 800, 800))
        name = self.picture("palette.png", _bytes(im, "PNG", transparency=0))
        # The original is tiny, so the size of the copy is not what is tried here.
        with Image.open(self.media / name) as original:
            data = small_pictures._make(original, "PNG", 800, None)

        small = Image.open(io.BytesIO(data))
        self.assertEqual((small.format, small.mode, small.size), ("PNG", "RGBA", (800, 400)))
        self.assertEqual(small.getpixel((700, 200))[3], 0)

    def test_colours_that_would_not_survive_are_left_as_they_are(self):
        for name, content in (
            ("print.jpg", _bytes(Image.new("CMYK", (1600, 800)), "JPEG")),
            ("deep.png", _bytes(Image.new("I;16", (1600, 800)), "PNG")),
        ):
            with self.subTest(name=name):
                self.assert_original(self.picture(name, content))

    def test_a_webp_picture_comes_smaller(self):
        name = self.picture("photo.webp", _bytes(_noise("RGB", (1600, 800)), "WEBP", quality=95))

        self.assertEqual(self.opened(self.get(name, 800)).size, (800, 400))


class TestOriginalInstead(SmallPictureBase):
    def test_a_width_that_is_not_offered(self):
        name = self.jpeg()
        for width in ("123", "4000", "abc", "", "0800", "-800"):
            with self.subTest(width=width):
                self.assert_original(name, width)
        self.assertFalse(self.copy_of(name).exists())

    def test_a_narrow_picture(self):
        self.assert_original(self.jpeg(size=(800, 600)))

    def test_moving_pictures(self):
        frames = [_noise("RGB", (1200, 600)) for _ in range(3)]
        for fmt, ext in (("GIF", "gif"), ("PNG", "png"), ("WEBP", "webp")):
            with self.subTest(fmt=fmt):
                content = _bytes(
                    frames[0], fmt, save_all=True, append_images=frames[1:], duration=100, loop=0
                )
                name = self.picture(f"moving.{ext}", content)
                self.assert_original(name)
                self.assertFalse(self.copy_of(name).exists())

    def test_files_that_are_not_pictures(self):
        for name, content in (
            ("plan.pdf", b"%PDF-1.7 plan"),
            ("drawing.svg", b"<svg xmlns='http://www.w3.org/2000/svg' width='2000'/>"),
            ("broken.jpg", b"\xff\xd8\xff" + b"not a picture" * 100),
            ("half.png", _bytes(_noise("RGB", (1200, 600)), "PNG")[:4000]),
            ("empty.jpg", b""),
        ):
            with self.subTest(name=name):
                self.assert_original(self.picture(name, content))

    def test_a_picture_that_does_not_decode_is_not_tried_again(self):
        whole = _bytes(_noise("RGB", (1200, 600)), "PNG")
        name = self.picture("half.png", whole[: len(whole) // 2])
        self.assert_original(name)

        with mock.patch.object(small_pictures, "_make") as make:
            self.assert_original(name)

        make.assert_not_called()

    def test_a_passing_failure_is_tried_again(self):
        name = self.jpeg()
        for failure in (MemoryError(), OSError(5, "read error")):
            with self.subTest(failure=type(failure).__name__):
                with mock.patch.object(small_pictures, "_make", side_effect=failure):
                    self.assert_original(name)
        self.assertEqual(self.get(name, 800)["X-Media-Variant"], "w800")

    def test_a_picture_of_more_pixels_than_are_decoded(self):
        name = self.jpeg()
        with mock.patch.object(small_pictures, "_MAX_DECODED_PIXELS", 2000 * 1000 - 1):
            self.assert_original(name)
        self.assertFalse(self.copy_of(name).exists())

    def test_a_webp_picture_has_a_lower_pixel_limit(self):
        flat = Image.new("RGB", (4200, 3100))  # 13 million pixels
        webp = self.picture("large.webp", _bytes(flat, "WEBP", lossless=True))
        png = self.picture("large.png", _bytes(flat, "PNG"))

        with mock.patch.object(small_pictures, "_make", return_value=b"x") as make:
            self.assert_original(webp)
            make.assert_not_called()
            self.assertEqual(self.get(png, 800)["X-Media-Variant"], "w800")

    def test_a_webp_picture_of_a_phone_camera_gets_a_copy(self):
        flat = Image.new("RGB", (4096, 3072))
        name = self.picture("camera.webp", _bytes(flat, "WEBP", lossless=True))

        with mock.patch.object(small_pictures, "_make", return_value=b"x"):
            self.assertEqual(self.get(name, 800)["X-Media-Variant"], "w800")

    def test_a_webp_file_too_large_to_read_is_not_opened(self):
        name = self.picture("photo.webp", _bytes(_noise("RGB", (1600, 800)), "WEBP"))
        over = len(self.stored(name)) - 1

        with mock.patch.object(small_pictures, "_MAX_WEBP_BYTES", over):
            with mock.patch.object(small_pictures.Image, "open") as opened:
                self.assert_original(name)

        opened.assert_not_called()
        self.assertFalse(self.copy_of(name).exists())

    def test_a_copy_that_would_be_no_smaller_is_remembered(self):
        name = self.jpeg()
        no_smaller = b"x" * len(self.stored(name))
        with mock.patch.object(small_pictures, "_make", return_value=no_smaller):
            self.assert_original(name)

        with mock.patch.object(small_pictures, "_make") as make:
            self.assert_original(name)

        make.assert_not_called()

    def test_a_narrow_picture_waits_for_no_turn(self):
        narrow = self.jpeg("narrow.jpg", size=(600, 2000))
        with mock.patch.object(small_pictures, "_decoding") as decoding:
            self.assert_original(narrow)

        decoding.acquire.assert_not_called()

    def test_while_the_decoder_is_busy(self):
        name = self.jpeg()
        self.assertTrue(small_pictures._decoding.acquire(blocking=False))
        try:
            with mock.patch.object(small_pictures, "_DECODER_WAIT_SECONDS", 0):
                self.assert_original(name)
        finally:
            small_pictures._decoding.release()
        self.assertEqual(self.get(name, 800)["X-Media-Variant"], "w800")

    def test_only_a_few_requests_wait_for_the_decoder(self):
        name = self.jpeg()
        taken = 0
        while small_pictures._line.acquire(blocking=False):
            taken += 1
        try:
            # Fewer than the threads of a server process (8), so others are still answered.
            self.assertEqual(taken, 4)
            with mock.patch.object(small_pictures, "_decoding") as decoding:
                self.assert_original(name)
            decoding.acquire.assert_not_called()
        finally:
            for _ in range(taken):
                small_pictures._line.release()
        self.assertEqual(self.get(name, 800)["X-Media-Variant"], "w800")

    def test_when_the_copy_cannot_be_written(self):
        name = self.jpeg()
        with mock.patch.object(small_pictures.os, "replace", side_effect=OSError("disk full")):
            self.assert_original(name)
        folder = self.copy_of(name).parent
        self.assertEqual([p.name for p in folder.iterdir()], [])

    def test_an_avatar(self):
        name = "user_profiles/u1/avatar.jpg"
        self.put(name, _bytes(_noise("RGB", (2000, 1000)), "JPEG"))
        self.client.cookies.clear()

        self.assert_original(name)
        self.assertFalse(self.copy_of(name).exists())


class TestSmallHeic(SmallPictureBase):
    """A HEIC is decoded only in the process for it (`picture_decode`)."""

    def heic(self, name="photo.heic", size=(1600, 1200)) -> str:
        return self.picture(name, _bytes(_noise("RGB", size), "HEIF", quality=95))

    def test_the_server_process_does_not_open_it(self):
        name = self.heic()
        with mock.patch.object(small_pictures.Image, "open", side_effect=AssertionError("here")):
            response = self.get(name, 800)
            self.assertEqual(response["X-Media-Variant"], "w800")

        self.assertEqual(self.opened(response).size, (800, 600))

    def test_the_server_process_loads_no_heic_decoder(self):
        code = (
            "import django; django.setup()\n"
            "import origin.views.utils.image_sanitize, origin.services.small_pictures\n"
            "from PIL import Image; Image.init()\n"
            "print('HEIF' in Image.OPEN)"
        )
        run = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
        )

        self.assertEqual(run.stdout.split()[-1:], ["False"], run.stderr[-2000:])

    def test_a_turned_heic_comes_upright(self):
        exif = Image.Exif()
        exif[_ORIENTATION] = 6
        name = self.picture(
            "turned.heic",
            _bytes(_noise("RGB", (1600, 1200)), "HEIF", quality=95, exif=exif.tobytes()),
        )

        self.assertEqual(self.opened(self.get(name, 800)).size, (800, 1067))

    def test_a_narrow_heic_is_looked_at_once(self):
        name = self.heic(size=(600, 800))
        with mock.patch.object(process, "decode", wraps=process.decode) as decoded:
            self.assert_original(name)
            self.assert_original(name)

        self.assertEqual(decoded.call_count, 1)

    def test_one_that_takes_more_than_the_process_has_is_not_tried_again(self):
        name = self.heic(size=(4032, 3024))
        with mock.patch.object(process, "MEMORY_BYTES", 40 * 1024 * 1024):
            with self.assertLogs(process.logger, level="WARNING"):
                self.assert_original(name)

        with mock.patch.object(process, "decode") as decoded:
            self.assert_original(name)

        decoded.assert_not_called()
        self.assertEqual(self.copy_of(name).stat().st_size, 0)

    def test_one_that_had_no_turn_is_tried_again(self):
        name = self.heic()
        with mock.patch.object(process, "decode", side_effect=process.Busy("others")):
            self.assert_original(name)

        self.assertFalse(self.copy_of(name).exists())
        self.assertEqual(self.get(name, 800)["X-Media-Variant"], "w800")

    def test_it_waits_no_longer_for_its_turn_than_other_pictures(self):
        name = self.heic()
        with mock.patch.object(process, "decode", return_value=None) as decoded:
            self.assert_original(name)

        self.assertEqual(decoded.call_args.kwargs["wait"], small_pictures._DECODER_WAIT_SECONDS)


class TestWhoGetsACopy(SmallPictureBase):
    def setUp(self):
        super().setUp()
        self.name = self.jpeg()

    def test_someone_outside_the_project(self):
        self.as_user(self.user2)

        self.assertEqual(self.get(self.name, 800).status_code, 404)
        self.assertFalse(self.copy_of(self.name).exists())

    def test_someone_outside_the_project_once_the_copy_exists(self):
        self.body(self.get(self.name, 800))
        self.as_user(self.user2)

        self.assertEqual(self.get(self.name, 800).status_code, 404)

    def test_nobody_signed_in(self):
        self.client.cookies.clear()

        self.assertEqual(self.get(self.name, 800).status_code, 401)
        self.assertFalse(self.copy_of(self.name).exists())

    def test_the_copy_has_no_address_of_its_own(self):
        self.body(self.get(self.name, 800))
        self.assertTrue(self.copy_of(self.name).exists())

        for path in (
            f"_small/800/{self.name}",
            f"task_attachments/{self.task.task_id}/../../_small/800/{self.name}",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.get(path).status_code, 404)
                self.assertEqual(self.get(path, 800).status_code, 404)

    def test_a_file_that_is_gone(self):
        self.body(self.get(self.name, 800))
        (self.media / self.name).unlink()

        self.assertEqual(self.get(self.name, 800).status_code, 404)


class TestCopyIsDeletedWithItsOriginal(SmallPictureBase):
    def test_delete_through_the_storage(self):
        name = self.jpeg()
        self.body(self.get(name, 800))
        other = self.jpeg("other.jpg")
        self.body(self.get(other, 800))

        default_storage.delete(name)

        self.assertFalse(self.copy_of(name).exists())
        self.assertFalse((self.media / name).exists())
        self.assertTrue(self.copy_of(other).exists())

    def test_delete_of_a_model_field_file(self):
        from origin.models.task.task_models import TaskAttachments

        content = _bytes(_noise("RGB", (2000, 1000)), "JPEG")
        row = TaskAttachments(task=self.task)
        row.attached_file.save("field.jpg", ContentFile(content), save=False)
        name = row.attached_file.name
        self.body(self.get(name, 800))
        self.assertTrue(self.copy_of(name).exists())

        row.attached_file.delete(save=False)

        self.assertFalse(self.copy_of(name).exists())

    def test_a_copy_of_a_width_no_longer_offered(self):
        name = self.jpeg()
        old = self.put(f"_small/1600/{name}", b"old copy")

        default_storage.delete(name)

        self.assertFalse(old.exists())

    def test_a_copy_written_while_the_original_is_being_deleted(self):
        name = self.jpeg()
        real_delete = FileSystemStorage.delete

        def a_request_writes_its_copy_first(storage, stored):
            self.put(f"_small/800/{name}", b"written late")
            real_delete(storage, stored)

        with mock.patch.object(
            FileSystemStorage, "delete", autospec=True, side_effect=a_request_writes_its_copy_first
        ):
            default_storage.delete(name)

        self.assertFalse(self.copy_of(name).exists())

    def test_what_a_stopped_process_left_half_written(self):
        name = self.jpeg()
        # As a process killed between writing and renaming leaves it.
        with (
            mock.patch.object(small_pictures.os, "replace", side_effect=OSError("stopped")),
            mock.patch.object(small_pictures.os, "remove"),
        ):
            self.assert_original(name)
        folder = self.copy_of(name).parent
        self.assertEqual(len(list(folder.iterdir())), 1)

        default_storage.delete(name)

        self.assertEqual(list(folder.iterdir()), [])

    def test_the_metadata_count_passes_over_the_copies(self):
        name = self.jpeg()
        self.body(self.get(name, 800))
        out = io.StringIO()

        call_command("count_image_gps_metadata", stdout=out)

        self.assertIn("image files scanned: 1\n", out.getvalue())

    def test_a_file_without_copies(self):
        name = self.picture("plan.pdf", b"%PDF-1.7")

        default_storage.delete(name)
        default_storage.delete(name)

        self.assertFalse((self.media / name).exists())
