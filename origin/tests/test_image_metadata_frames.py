"""The upload re-encode on multi-picture JPEGs, animations and multi-picture HEICs (MIP-3612).

Every file here is made up; "SecretPhone" and the Tokyo position stand for a
camera and a place.
"""

import io
import struct
import tempfile
import tracemalloc
import zlib

import pillow_heif
from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from PIL import Image, ImageCms, ImageOps, PngImagePlugin

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
)
from origin.views.utils import image_chunks
from origin.views.utils.image_sanitize import strip_image_metadata

from .test_base import BaseAPITestCase

_MEDIA_ROOT = tempfile.mkdtemp()
_LOGGER = "origin.views.utils.image_sanitize"

pillow_heif.register_heif_opener()

_GPS_IFD = 0x8825
_ORIENTATION = 0x0112
_MAKE = 0x010F
_ICC = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
_XMP = b"<x:xmpmeta xmlns:x='adobe:ns:meta/'>SecretPlace</x:xmpmeta>"
_SECRETS = (b"SecretPhone", b"SecretPlace", b"SecretNote")
_RED, _GREEN, _BLUE = (220, 20, 20), (20, 200, 20), (20, 20, 220)


def _exif(orientation: int | None = None) -> bytes:
    exif = Image.Exif()
    exif[_MAKE] = "SecretPhone"
    exif.get_ifd(_GPS_IFD).update({1: "N", 2: (35.0, 41.0, 22.0), 3: "E", 4: (139.0, 41.0, 30.0)})
    if orientation:
        exif[_ORIENTATION] = orientation
    return exif.tobytes()


def _save(image: Image.Image, fmt: str, **kwargs) -> bytes:
    out = io.BytesIO()
    image.save(out, fmt, **kwargs)
    return out.getvalue()


def make_mpo(*, orientation: int | None = None, size=(16, 8)) -> bytes:
    """A JPEG with a second, green picture inside, with EXIF, XMP, IPTC and a comment."""
    second = Image.new("RGB", (4, 4), _GREEN)
    data = _save(
        Image.new("RGB", size, _RED),
        "MPO",
        save_all=True,
        append_images=[second],
        exif=_exif(orientation),
        xmp=_XMP,
        icc_profile=_ICC,
        comment=b"SecretNote",
    )
    # IPTC: a Photoshop APP13 segment right after the start marker. The offsets of
    # the pictures are counted from the MPF segment, so they stay right.
    iptc = b"Photoshop 3.0\x008BIM\x04\x04\x00\x00\x00\x00\x00\x10\x1c\x02Z\x00\x0bSecretPlace"
    return data[:2] + b"\xff\xed" + struct.pack(">H", len(iptc) + 2) + iptc + data[2:]


def _frames(size=(16, 8)) -> list[Image.Image]:
    return [Image.new("RGB", size, colour) for colour in (_RED, _GREEN, _BLUE)]


def make_apng(*, orientation: int | None = None, frames=None) -> bytes:
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "SecretNote")
    info.add_text("Description", "SecretPlace " * 20, zip=True)
    info.add_itxt("XML:com.adobe.xmp", _XMP.decode())
    first, *rest = frames or _frames()
    return _save(
        first,
        "PNG",
        save_all=True,
        append_images=rest,
        duration=[100, 250, 400][: len(rest) + 1],
        loop=3,
        pnginfo=info,
        exif=_exif(orientation),
        icc_profile=_ICC,
    )


def make_animated_webp(*, orientation: int | None = None) -> bytes:
    first, *rest = _frames()
    data = _save(
        first,
        "WEBP",
        save_all=True,
        append_images=rest,
        duration=[100, 250, 400],
        loop=3,
        lossless=True,
        exif=_exif(orientation),
        xmp=_XMP,
        icc_profile=_ICC,
    )
    # A chunk nobody knows: it goes too.
    data += b"C2PA" + struct.pack("<I", 10) + b"SecretNote"
    return data[:4] + struct.pack("<I", len(data) - 8) + data[8:]


def _fraction_orientation(value: int) -> bytes:
    """An EXIF block with the camera's name, and the orientation written as a fraction."""
    name = b"SecretPhone\x00"
    start = 8 + 2 + 2 * 12 + 4  # header, entry count, two entries, next-IFD pointer
    return (
        b"II*\x00"
        + struct.pack("<IH", 8, 2)
        + struct.pack("<HHII", _MAKE, 2, len(name), start)
        + struct.pack("<HHII", _ORIENTATION, 5, 1, start + len(name))
        + struct.pack("<I", 0)
        + name
        + struct.pack("<II", value, 1)
    )


def _odd_exif() -> bytes:
    """Turned a quarter, with the camera's name and a tag typed as text where a
    number belongs, which Pillow can read but not write again."""
    name = b"SecretPhone\x00"
    start = 8 + 2 + 3 * 12 + 4
    return (
        b"II*\x00"
        + struct.pack("<IH", 8, 3)
        + struct.pack("<HHII", _MAKE, 2, len(name), start)
        + struct.pack("<HHIHH", _ORIENTATION, 3, 1, 6, 0)
        + struct.pack("<HHI4s", 0x011A, 2, 4, b"abc\x00")
        + struct.pack("<I", 0)
        + name
    )


def _with_text_inside_a_frame(webp: bytes) -> bytes:
    """The animation with a text chunk inside its first frame."""
    at = webp.index(b"ANMF")
    size = int.from_bytes(webp[at + 4 : at + 8], "little")
    extra = b"TEXT" + struct.pack("<I", 10) + b"SecretNote"
    end = at + 8 + size
    out = (
        webp[: at + 4]
        + struct.pack("<I", size + len(extra))
        + webp[at + 8 : end]
        + extra
        + webp[end:]
    )
    return out[:4] + struct.pack("<I", len(out) - 8) + out[8:]


def make_heic(pictures: int = 2, *, primary: int = 1) -> bytes:
    images = []
    for index in range(pictures):
        image = Image.new("RGB", (64, 32 + 16 * (index % 3)), (_RED, _GREEN, _BLUE)[index % 3])
        image.info["exif"] = _exif()
        image.info["xmp"] = _XMP
        image.info["icc_profile"] = _ICC
        image.info["metadata"] = [{"type": "uri ", "content_type": "", "data": b"SecretNote"}]
        images.append(image)
    first, *rest = images
    return _save(first, "HEIF", save_all=True, append_images=rest, primary_index=primary)


def _resize_jpeg_header(data: bytes, side: int) -> bytes:
    """The JPEG claiming to be `side` x `side`, as a very large picture would."""
    at = data.index(b"\xff\xc0") + 5
    return data[:at] + struct.pack(">HH", side, side) + data[at + 4 :]


def _file(name: str, data: bytes) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, data, content_type="application/octet-stream")


def _read(f) -> bytes:
    f.seek(0)
    return f.read()


def _assert_clean(test, data: bytes) -> None:
    for secret in _SECRETS:
        test.assertNotIn(secret, data)
    with Image.open(io.BytesIO(data)) as im:
        im.load()
        exif = im.getexif()
        test.assertFalse(exif.get_ifd(_GPS_IFD))
        test.assertNotIn(_MAKE, exif)
        for key in ("xmp", "XML:com.adobe.xmp", "comment", "photoshop", "Comment", "Description"):
            test.assertFalse(im.info.get(key), key)


def _motion(data: bytes):
    """What a person sees move: size, loop count, and each frame with its time."""
    with Image.open(io.BytesIO(data)) as im:
        frames = []
        for index in range(im.n_frames):
            im.seek(index)
            im.load()
            frames.append((im.convert("RGBA").tobytes(), im.info.get("duration")))
        return im.size, im.info.get("loop"), frames


def _png_pieces(data: bytes, *kinds: bytes) -> list[bytes]:
    return [bytes(chunk) for kind, chunk in image_chunks._png_chunks(data) if kind in kinds]


class MultiPictureJpegTests(SimpleTestCase):
    def test_the_main_picture_is_stored_alone_as_a_plain_jpeg(self):
        data = make_mpo()
        with Image.open(io.BytesIO(data)) as im:
            self.assertEqual((im.format, im.n_frames), ("MPO", 2), "the fixture")
        for secret in _SECRETS:
            self.assertIn(secret, data)
        f = _file("a.jpg", data)

        self.assertTrue(strip_image_metadata(f))

        out = _read(f)
        _assert_clean(self, out)
        self.assertEqual(f.size, len(out))
        self.assertNotIn(b"MPF\x00", out)
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual((im.format, getattr(im, "n_frames", 1)), ("JPEG", 1))
            self.assertEqual(im.size, (16, 8))
            self.assertEqual(im.info.get("icc_profile"), _ICC)
            red, green, _ = im.convert("RGB").getpixel((8, 4))
            self.assertGreater(red, 180)
            self.assertLess(green, 80)

    def test_rotation_is_applied_to_the_pixels(self):
        f = _file("a.jpg", make_mpo(orientation=6))
        self.assertTrue(strip_image_metadata(f))
        with Image.open(io.BytesIO(_read(f))) as im:
            self.assertEqual(im.size, (8, 16))
            self.assertNotIn(_ORIENTATION, im.getexif())

    def test_an_oddly_typed_tag_goes_with_the_rest(self):
        for fmt in ("JPEG", "MPO"):
            with self.subTest(fmt):
                more = {"save_all": True, "append_images": _frames()[1:2]} if fmt == "MPO" else {}
                data = _save(_frames()[0], fmt, exif=b"Exif\x00\x00" + _odd_exif(), **more)
                self.assertIn(b"SecretPhone", data, "the fixture")
                f = _file("a.jpg", data)
                self.assertTrue(strip_image_metadata(f))
                out = _read(f)
                self.assertNotIn(b"SecretPhone", out)
                with Image.open(io.BytesIO(out)) as im:
                    self.assertEqual(im.size, (8, 16))
                    self.assertEqual(dict(im.getexif()), {})

    def test_every_orientation_turns_the_pixels_as_pillow_does(self):
        # Four different quarters, so a wrong turn or mirror shows.
        picture = Image.new("RGB", (16, 8), _RED)
        picture.paste(_GREEN, (8, 0, 16, 4))
        picture.paste(_BLUE, (0, 4, 8, 8))
        for orientation in range(1, 9):
            with self.subTest(orientation):
                data = _save(picture, "PNG", exif=_exif(orientation))
                with Image.open(io.BytesIO(data)) as im:
                    expected = ImageOps.exif_transpose(im).tobytes()
                f = _file("a.png", data)
                self.assertTrue(strip_image_metadata(f))
                with Image.open(io.BytesIO(_read(f))) as im:
                    self.assertEqual(im.tobytes(), expected)

    def test_a_cut_off_second_picture_is_not_needed(self):
        data = make_mpo()
        cut = data[: data.rindex(b"\xff\xd8\xff") + 20]
        f = _file("a.jpg", cut)
        self.assertTrue(strip_image_metadata(f))
        _assert_clean(self, _read(f))

    def test_a_broken_file_is_kept_as_it_came(self):
        data = make_mpo()[:200]
        f = _file("a.jpg", data)
        with self.assertLogs(_LOGGER, level="WARNING"):
            self.assertFalse(strip_image_metadata(f))
        self.assertEqual(_read(f), data)

    def test_a_picture_too_large_to_decode_is_cleaned_without_decoding(self):
        data = _resize_jpeg_header(make_mpo(), 20_000)
        f = _file("a.jpg", data)
        with self.assertLogs(_LOGGER, level="INFO") as logs:
            self.assertTrue(strip_image_metadata(f))
        self.assertIn("DecompressionBombError", logs.output[0])
        out = _read(f)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        self.assertNotIn(b"MPF\x00", out)

    def test_an_upload_held_on_disk_is_rewritten_too(self):
        data = make_mpo()
        upload = TemporaryUploadedFile("a.jpg", "image/jpeg", len(data), None)
        self.addCleanup(upload.close)
        upload.write(data)
        self.assertTrue(strip_image_metadata(upload))
        out = _read(upload)
        _assert_clean(self, out)
        self.assertEqual(upload.size, len(out))


class AnimationTests(SimpleTestCase):
    def _strip(self, data: bytes, name: str) -> bytes:
        for secret in _SECRETS:
            if secret != b"SecretPlace" or name.endswith("webp"):
                self.assertIn(secret, data, "the fixture")
        f = _file(name, data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        _assert_clean(self, out)
        self.assertEqual(f.size, len(out))
        self.assertEqual(_motion(out), _motion(data))
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.n_frames, 3)
            self.assertEqual(im.info.get("icc_profile"), _ICC)
        return out

    def test_png_moves_as_before_and_its_picture_data_is_untouched(self):
        data = make_apng()
        out = self._strip(data, "a.png")
        kinds = (b"IHDR", b"iCCP", b"acTL", b"fcTL", b"IDAT", b"fdAT", b"IEND")
        self.assertEqual(_png_pieces(out, *kinds), _png_pieces(data, *kinds))
        self.assertEqual(_png_pieces(out, b"eXIf", b"tEXt", b"zTXt", b"iTXt"), [])
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(dict(im.getexif()), {})

    def test_webp_moves_as_before(self):
        out = self._strip(make_animated_webp(), "a.webp")
        self.assertNotIn(b"EXIF", out)
        self.assertNotIn(b"XMP ", out)
        self.assertNotIn(b"C2PA", out)
        self.assertEqual(out[20] & 0x0C, 0, "the EXIF and XMP flags")
        self.assertEqual(int.from_bytes(out[4:8], "little"), len(out) - 8)

    def test_the_orientation_tag_alone_is_kept(self):
        for name, data in (
            ("a.png", make_apng(orientation=6)),
            ("a.webp", make_animated_webp(orientation=6)),
        ):
            with self.subTest(name):
                out = self._strip(data, name)
                with Image.open(io.BytesIO(out)) as im:
                    im.load()
                    self.assertEqual(dict(im.getexif()), {_ORIENTATION: 6})

    def test_an_orientation_written_as_a_fraction_is_read(self):
        frames = _frames()
        for name, fmt in (("a.png", "PNG"), ("a.webp", "WEBP")):
            with self.subTest(name):
                data = _save(
                    frames[0],
                    fmt,
                    save_all=True,
                    append_images=frames[1:],
                    duration=100,
                    exif=b"Exif\x00\x00" + _fraction_orientation(6),
                )
                self.assertIn(b"SecretPhone", data, "the fixture")
                f = _file(name, data)
                self.assertTrue(strip_image_metadata(f))
                out = _read(f)
                self.assertNotIn(b"SecretPhone", out)
                with Image.open(io.BytesIO(out)) as im:
                    im.load()
                    self.assertEqual(dict(im.getexif()), {_ORIENTATION: 6})

    def test_text_inside_a_webp_frame_is_left_out(self):
        clean = make_animated_webp()
        data = _with_text_inside_a_frame(clean)
        self.assertEqual(_motion(data), _motion(clean), "the fixture")
        f = _file("a.webp", data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        _assert_clean(self, out)
        self.assertNotIn(b"TEXT", out)
        self.assertEqual(_motion(out), _motion(clean))

    def test_a_second_pass_changes_nothing(self):
        for name, data in (
            ("a.png", make_apng(orientation=8)),
            ("a.webp", make_animated_webp(orientation=8)),
        ):
            with self.subTest(name):
                f = _file(name, data)
                self.assertTrue(strip_image_metadata(f))
                once = _read(f)
                self.assertFalse(strip_image_metadata(f))
                self.assertEqual(_read(f), once)

    def test_bytes_after_the_end_are_dropped(self):
        for name, data in (("a.png", make_apng()), ("a.webp", make_animated_webp())):
            with self.subTest(name):
                f = _file(name, data + b"SecretPlace")
                self.assertTrue(strip_image_metadata(f))
                _assert_clean(self, _read(f))

    def test_a_file_that_does_not_parse_is_kept_and_logged(self):
        webp = make_animated_webp()
        png = make_apng()
        exif_length = png.index(b"eXIf") - 4
        for label, name, data in (
            ("cut off PNG", "a.png", png[:-20]),
            (
                "PNG chunk past the end",
                "a.png",
                png[:exif_length] + b"\xff" + png[exif_length + 1 :],
            ),
            ("cut off WebP", "a.webp", webp[:-7]),
            ("WebP chunk past the end", "a.webp", webp[:16] + b"\xff\xff\xff" + webp[19:]),
        ):
            with self.subTest(label):
                f = _file(name, data)
                with self.assertLogs(_LOGGER, level="INFO"):
                    self.assertFalse(strip_image_metadata(f))
                self.assertEqual(_read(f), data)

    def test_a_flood_of_tiny_chunks_is_not_walked_to_the_end(self):
        empty = struct.pack(">I", 0) + b"tEXt" + struct.pack(">I", zlib.crc32(b"tEXt"))
        data = make_apng()
        flooded = data[:33] + empty * image_chunks._MAX_CHUNKS + data[33:]
        self.assertIsNone(image_chunks.strip_animated_png(flooded))

    def test_a_large_animation_takes_memory_in_step_with_its_size(self):
        noise = [Image.effect_noise((1200, 1200), 100).convert("RGB") for _ in range(2)]
        data = make_apng(frames=noise)
        self.assertGreater(len(data), 2_000_000)
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        out = image_chunks.strip_animated_png(data)
        _, peak = tracemalloc.get_traced_memory()
        self.assertLess(peak, 2 * len(data))
        self.assertLess(len(out), len(data))


class MultiPictureHeicTests(SimpleTestCase):
    def test_every_picture_stays_and_none_keeps_metadata(self):
        data = make_heic(2, primary=1)
        for secret in _SECRETS:
            self.assertIn(secret, data, "the fixture")
        f = _file("a.heic", data)

        self.assertTrue(strip_image_metadata(f))

        out = _read(f)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        self.assertEqual(f.size, len(out))
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.n_frames, 2)
            self.assertEqual(im.tell(), 1, "the primary picture is still the second")
            for index, size in ((0, (64, 32)), (1, (64, 48))):
                im.seek(index)
                im.load()
                self.assertEqual(im.size, size)
                self.assertEqual(im.info.get("icc_profile"), _ICC)
                self.assertEqual(dict(im.getexif()), {})
                # The blocks keep their length and hold nothing.
                self.assertFalse((im.info.get("xmp") or b"").strip())
                blocks = im.info.get("metadata", [])
                self.assertFalse([m for m in blocks if m["data"].strip(b"\x00 ")])

    def test_one_picture_loses_its_other_metadata_blocks(self):
        f = _file("a.heic", make_heic(1, primary=0))
        self.assertTrue(strip_image_metadata(f))
        for secret in _SECRETS:
            self.assertNotIn(secret, _read(f))

    def test_many_pictures_are_cleaned_in_place(self):
        data = make_heic(9, primary=0)
        f = _file("a.heic", data)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        for secret in _SECRETS:
            self.assertNotIn(secret, out)
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.n_frames, 9)


@override_settings(MEDIA_ROOT=_MEDIA_ROOT)
class UploadTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate(self.user)
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Ops", owner=self.user, is_private=True
        )
        ChannelMember.objects.create(channel=channel, user=self.user)
        self.message = Message.objects.create(
            channel=channel, sender=self.user, seq=1, body=[], body_text="hi"
        )

    def _chat_file(self, name: str, data: bytes) -> tuple[bytes, MessageAttachment]:
        res = self.client.post(
            reverse("v3_message_attachments", args=[self.message.id]),
            {"file": _file(name, data)},
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.data)
        attachment = MessageAttachment.objects.filter(message=self.message).latest("ts_created_at")
        with attachment.file.open("rb") as stored:
            return stored.read(), attachment

    def _avatar(self, name: str, data: bytes) -> bytes:
        res = self.client.put(
            "/api/v2/user/profile/image/",
            {"user_profile_image": _file(name, data)},
            format="multipart",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.user.refresh_from_db()
        with self.user.profile_image_url.open("rb") as stored:
            return stored.read()

    def test_chat_file_and_avatar_from_a_multi_picture_jpeg(self):
        stored, attachment = self._chat_file("photo.jpg", make_mpo(orientation=6))
        avatar = self._avatar("me.jpg", make_mpo(orientation=6))
        for data in (stored, avatar):
            _assert_clean(self, data)
            with Image.open(io.BytesIO(data)) as im:
                self.assertEqual((im.format, im.size), ("JPEG", (8, 16)))
        self.assertEqual(attachment.size_bytes, len(stored))

    def test_chat_file_and_avatar_from_animations(self):
        for name, data in (("move.png", make_apng()), ("move.webp", make_animated_webp())):
            with self.subTest(name):
                stored, attachment = self._chat_file(name, data)
                avatar = self._avatar(name, data)
                for out in (stored, avatar):
                    _assert_clean(self, out)
                    self.assertEqual(_motion(out), _motion(data))
                self.assertEqual(attachment.size_bytes, len(stored))

    def test_chat_file_from_a_multi_picture_heic(self):
        stored, attachment = self._chat_file("photo.heic", make_heic(2))
        for secret in _SECRETS:
            self.assertNotIn(secret, stored)
        self.assertEqual(attachment.size_bytes, len(stored))

    def test_an_upload_never_fails_for_a_broken_picture(self):
        for name, data in (
            ("cut.jpg", make_mpo()[:200]),
            ("cut.webp", make_animated_webp()[:-7]),
        ):
            with self.subTest(name), self.assertLogs(_LOGGER, level="WARNING"):
                stored, _ = self._chat_file(name, data)
                self.assertEqual(stored, data)
                self.assertEqual(self._avatar(name, data), data)

    def test_a_very_large_picture_is_stored_without_its_metadata(self):
        data = _resize_jpeg_header(make_mpo(), 20_000)
        stored, attachment = self._chat_file("huge.jpg", data)
        for out in (stored, self._avatar("huge.jpg", data)):
            for secret in _SECRETS:
                self.assertNotIn(secret, out)
        self.assertEqual(attachment.size_bytes, len(stored))
