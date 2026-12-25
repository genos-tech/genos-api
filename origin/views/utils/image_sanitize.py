"""Strip personal metadata from uploaded images by re-encoding them (MIP-2234).

A phone photo carries EXIF (GPS position, device, time), XMP and IPTC
blocks. Nobody asked us to keep them, and avatars are served without
auth, so a photo used as an avatar could publish where it was taken.

`strip_image_metadata` decodes JPEG and PNG uploads,
applies the EXIF orientation to the pixels (so the picture still looks
upright once the tag is gone) and writes the image back in the same
format with no EXIF, XMP or IPTC. The ICC colour profile is kept: it
describes colour, not a person.

An uploaded HEIC/HEIF still picture is stored as a JPEG, which every browser shows
(`heic_to_jpeg`). Where one stays a HEIC (over `_MAX_JPEG_FROM_HEIF_PIXELS`, moving,
in colours a JPEG cannot show, or not decodable), writing it anew as a HEIC takes many
seconds of processor time, so its blocks are blanked where they are (`image_heif`). It
is written anew only when not every part of the file is known.

A WebP takes far more memory to decode than the other formats, so it is not
decoded: the blocks are taken out of the file (`image_chunks`). Browsers do not
apply the orientation tag of a WebP, so a turned one of up to
`_MAX_DECODED_WEBP_PIXELS` is written anew, upright.

A picture of more than `_MAX_DECODED_PIXELS` is never decoded, and nor is a HEIC or
AVIF of more than `_MAX_DECODED_BOXED_PIXELS`, or a progressive or CMYK JPEG of more
than `_MAX_DECODED_HEAVY_JPEG_PIXELS`. A picture that
is not decoded (more than that, or a decode or encode that fails) has the same blocks
taken out of the file itself (`image_chunks`); a HEIC or AVIF is built again from its
coded pictures alone (`heif_rebuild`). The picture data is not touched and
the orientation tag alone is kept, so the memory used follows the size of
the file, not the number of pixels. When one over the limit has a structure
that does not parse, it is stored as it came and logged.

An AVIF still picture is cleaned like a HEIC.

A video (MP4, MOV, animated AVIF) keeps everything but the place it was filmed
(`video_location`), and a TIFF or camera raw file everything but the place it was
taken: a raw file laid out as TIFF (`location_tiff`), a Canon CR3, which is made of
boxes like a video, and a Fujifilm RAF (`location_raf`). All are written over where
they are.

Files with several frames or pictures (MIP-3612):

- A JPEG with several pictures inside (MPO) is stored as one plain JPEG,
  its first, main picture.
- Animated PNG and WebP are not written anew: their metadata chunks are
  taken out (`image_chunks`), so they move as before.
- HEIC with several pictures: the JPEG it is stored as holds the main picture. Where
  one stays a HEIC, all stay as they are, grouped as before. One that
  has to be written again as a HEIC loses the grouping (a left and right eye), and above
  the limits below is built again from its coded pictures instead. An AVIF that has
  to be written again keeps its main picture.

What is left alone, on purpose, and logged where it is a surprise:

- Other types (GIF, SVG, documents, archives): not in scope.
- A file whose structure does not parse: the existing validation already
  accepted it, so it is stored as it came rather than rejected.

The helper changes the uploaded file in place (a picture's content and `size`
change; a video, TIFF or raw file keeps its length), so it must run before
anything reads the size for accounting.
"""

from __future__ import annotations

import io
import logging
import threading

from PIL import Image

from origin.views.utils.display_p3 import DISPLAY_P3
from origin.views.utils.heif_rebuild import (
    PictureShownInPart,
    av1_pixels,
    coded_pixels,
    main_colours,
    one_of_each,
    rebuild_still,
    shown_part,
    usual_picture,
)
from origin.views.utils.image_chunks import (
    is_turned_still_webp,
    strip_animated_png,
    strip_jpeg,
    strip_png,
    strip_webp,
)
from origin.views.utils.image_heif import blank_heif_metadata
from origin.views.utils.in_place import DoesNotParse, one_file
from origin.views.utils.location_raf import blank_raf_location, is_raf
from origin.views.utils.location_tiff import blank_tiff_location, is_tiff
from origin.views.utils.video_location import blank_video_location, has_movie, is_boxed

logger = logging.getLogger(__name__)

try:  # HEIC decode and encode; without the wheel HEIC is stored as it came.
    import pillow_heif

    pillow_heif.register_heif_opener()
    _HEIF_AVAILABLE = True
except Exception:  # pragma: no cover - the wheel is pinned in the Pipfile
    _HEIF_AVAILABLE = False

# ISO-BMFF `ftyp` brands that mean HEIC/HEIF (not video). A file that lists `avif`
# among its brands is AVIF, whatever else it lists.
_HEIF_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1")

# Quality used when a lossy format has to be written again. High enough
# that a re-encode is not visible; the pixels were already lossy.
_LOSSY_QUALITY = 92

# How a HEIC is encoded: quickly, and one frame at a time, which holds less in memory.
_HEIF_ENCODER = {"preset": "fast", "x265:frame-threads": "1"}

# Enough for the whole list of brands of an `ftyp` box.
_SNIFF_BYTES = 256

# A picture of more pixels than this is not decoded: the memory that takes grows with
# the number of pixels. Phones' usual sizes, up to 48 MP, are under it.
_MAX_DECODED_PIXELS = 50_000_000
# The limit for a progressive or CMYK JPEG, which takes more memory than a camera's.
_MAX_DECODED_HEAVY_JPEG_PIXELS = 36_000_000
# The limit for a HEIC or AVIF, whose encoders take far more memory: a 12 MP camera
# picture is under it. The pixels of a HEIC's transparency count too, and a file is also
# not decoded when all the pictures it holds, shown or not, are over twice as many.
_MAX_DECODED_BOXED_PIXELS = 12_600_000
# A larger JPEG or PNG is packed the quick way: the best way takes more memory or time,
# and saves little.
_MOST_PIXELS_PACKED_WELL = 12_000_000
# The limit for a WebP, which is decoded only to turn it upright: a 12 MP camera
# picture is under it.
_MAX_DECODED_WEBP_PIXELS = 12_600_000

# The limit for a HEIC written anew as a JPEG, which decodes its main picture once: a
# 48 MP photo takes about 550 MB, most of the 600 MB that one upload may.
_MAX_JPEG_FROM_HEIF_PIXELS = 50_000_000
# Numbers for colours (CICP) that a plain JPEG cannot show: the primaries of BT.2020,
# and the brightness curves PQ and HLG.
_P3_PRIMARIES, _BT2020_PRIMARIES = 12, 9
_HDR_CURVES = (16, 18)
# One at a time in the process, so that what decoding takes does not add up over uploads
# that arrive together. One takes a few seconds at most; the next waits this long.
_decoding_heif = threading.BoundedSemaphore(1)
_DECODE_WAIT_SECONDS = 20
# The most uploads that hold a request thread for a turn, the one being decoded included.
_waiting_heif = threading.BoundedSemaphore(4)

# Every picture of a multi-picture HEIC is decoded and held at once. Phones
# write two or three.
_MAX_HEIF_PICTURES = 8


def _without_decoding_boxes(data: bytes) -> bytes | None:
    """A HEIC or AVIF built again from its pictures. One that this cannot read has its
    metadata blanked."""
    return rebuild_still(data) or blank_heif_metadata(data)


# For a picture that is not decoded.
_WITHOUT_DECODING = {
    "JPEG": strip_jpeg,
    "PNG": strip_png,
    "HEIF": _without_decoding_boxes,
    "AVIF": _without_decoding_boxes,
}

_ORIENTATION = 0x0112
# What the EXIF orientation tag asks to be done to the pixels.
_TURNS = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


class _TooLargeToDecode(Exception):
    """More pixels than are decoded, where the blocks can be taken out instead."""


def _brands(head: bytes) -> set[bytes]:
    """The brands of the `ftyp` box `head` starts with: the major and the compatible ones."""
    end = min(int.from_bytes(head[:4], "big"), len(head))
    return {head[8:12], *(head[at : at + 4] for at in range(16, end - 3, 4))}


def detect_format(head: bytes) -> str | None:
    """`JPEG`, `PNG`, `WEBP`, `HEIF`, `AVIF`, or None."""
    if head.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "WEBP"
    if head[4:8] == b"ftyp":
        if b"avif" in _brands(head):
            return "AVIF"
        if head[8:12] in _HEIF_BRANDS and _HEIF_AVAILABLE:
            return "HEIF"
    return None


def _upright(
    im: Image.Image, shown: tuple[int, int, int, int] | None = None, *, itself: bool = False
) -> Image.Image:
    """The current picture, or the `shown` part of it, turned as its orientation tag says.
    One that needs neither is copied, or with `itself` returned as it is, so that it is
    held in memory once.

    Only the orientation is read. `ImageOps.exif_transpose` would also write the
    rest of the EXIF block again, and the whole block is thrown away here.
    """
    im.load()
    try:
        turn = _TURNS.get(im.getexif().get(_ORIENTATION))
    except Exception:  # noqa: BLE001 - an unreadable block turns nothing
        turn = None
    part = im if shown is None else im.crop(shown)
    if turn is not None:
        return part.transpose(turn)
    return im.copy() if part is im and not itself else part


def _clean_heif_picture(im: Image.Image) -> Image.Image:
    """The current picture, upright, with nothing for the encoder to write back."""
    clean = _upright(im)
    # pillow-heif rejects an empty `exif=`, and writes `info["exif"]`, `info["xmp"]` and
    # `info["metadata"]` (other metadata blocks) back: so drop them from the image instead.
    for key in ("exif", "xmp", "XML:com.adobe.xmp", "iptc", "metadata"):
        clean.info.pop(key, None)
    return clean


def _reencode_heif(im: Image.Image, most_pixels: int) -> bytes:
    """Every picture of the file written again. Raises ValueError when there are too
    many, and `_TooLargeToDecode` when together they are over `most_pixels`."""
    count = getattr(im, "n_frames", 1)
    primary = im.tell()  # pillow-heif opens at the primary picture
    pictures: list[Image.Image] = []
    pixels = 0
    for index in range(count):
        im.seek(index)
        # Transparency is a picture of its own to the encoder.
        pixels += im.width * im.height * (2 if "A" in im.mode else 1)
        # Together no larger than the largest single picture Pillow decodes.
        if count > 1 and (count > _MAX_HEIF_PICTURES or pixels > 2 * Image.MAX_IMAGE_PIXELS):
            raise ValueError(f"HEIF with {count} pictures is over the limit")
        if pixels > most_pixels:
            raise _TooLargeToDecode(f"{pixels} pixels")
        pictures.append(_clean_heif_picture(im))
    out = io.BytesIO()
    first, *rest = pictures
    first.save(
        out,
        "HEIF",
        quality=_LOSSY_QUALITY,
        save_all=True,
        append_images=rest,
        primary_index=primary,
        enc_params=_HEIF_ENCODER,
    )
    return out.getvalue()


def _profile_of(info: dict) -> bytes | None:
    """The colour profile for a JPEG of the picture that `info` describes. Raises
    ValueError for colours that a JPEG of 8 bits cannot show."""
    numbers = info.get("nclx_profile") or {}
    primaries, curve = numbers.get("color_primaries"), numbers.get("transfer_characteristics")
    if curve in _HDR_CURVES:
        raise ValueError("a high dynamic range picture")
    if icc := info.get("icc_profile"):
        return icc
    if primaries == _BT2020_PRIMARIES:
        raise ValueError("a picture in the colours of BT.2020")
    return DISPLAY_P3 if primaries == _P3_PRIMARIES else None


def _see_through(mode: str) -> bool:
    return "A" in mode or "a" in mode  # `a`: already multiplied into the colours


def _on_white(im: Image.Image) -> Image.Image:
    """`im` as a JPEG can hold it: what is see-through becomes white."""
    if _see_through(im.mode):
        im = im.convert("LA" if im.mode.startswith("L") else "RGBA")
        white = Image.new(im.mode[:-1], im.size, "white")
        white.paste(im, mask=im.getchannel("A"))
        return white
    return im if im.mode in ("RGB", "L") else im.convert("RGB")


def _jpeg_of_heif(data: bytes) -> bytes:
    """The main picture of a HEIC as a JPEG, upright and cut as the file says, with its
    colour profile and nothing else of the file. Raises for one that stays a HEIC."""
    pixels = coded_pixels(data)
    if pixels is None or pixels > 2 * _MAX_JPEG_FROM_HEIF_PIXELS:
        raise _TooLargeToDecode("more pictures coded than are decoded")
    if (found := usual_picture(data)) is None:
        raise ValueError("not the usual kind of phone photo")
    with Image.open(io.BytesIO(data), formats=["HEIF"]) as im:  # opens at the main picture
        # As coded: a crop is applied after the whole picture was decoded.
        pixels = max(*found, im.width * im.height) * (2 if _see_through(im.mode) else 1)
        if pixels > _MAX_JPEG_FROM_HEIF_PIXELS:
            raise _TooLargeToDecode(f"{pixels} pixels")
        profile = _profile_of(im.info)
        clean = _on_white(_upright(im, itself=True))
        clean.info.clear()  # or Pillow writes parts of it into the JPEG
        if profile is DISPLAY_P3 and clean.mode != "RGB":
            profile = None  # a profile of three colours does not fit a grey picture
        out = io.BytesIO()
        kwargs: dict = {"icc_profile": profile} if profile else {}
        large = clean.width * clean.height > _MOST_PIXELS_PACKED_WELL
        clean.save(out, "JPEG", quality=_LOSSY_QUALITY, optimize=not large, **kwargs)
        return out.getvalue()


def reencode(data: bytes, fmt: str, most_pixels: int) -> bytes | None:
    """The image in `data` without metadata, or None when it must stay as it is.
    Raises `_TooLargeToDecode` for a picture of more than `most_pixels`."""
    # An animation is not written anew: its metadata chunks are taken out.
    if fmt == "PNG":
        stripped = strip_animated_png(data)
        if stripped is not None:
            return None if stripped == data else stripped
    shown = colours = None
    if fmt == "AVIF":
        pixels = av1_pixels(data)
        if pixels is None or pixels > 2 * most_pixels:
            raise _TooLargeToDecode("more pixels coded than are decoded")
        shown, colours = shown_part(data), main_colours(data)
        data = data[:8] + b"avif" + data[12:]  # Pillow chooses the decoder by this brand
    elif fmt == "HEIF":
        pixels = coded_pixels(data)
        if pixels is None or pixels > 2 * most_pixels:
            raise _TooLargeToDecode("more pictures coded than are decoded")
    with Image.open(io.BytesIO(data)) as im:
        if fmt == "HEIF":
            return _reencode_heif(im, most_pixels)
        # A JPEG with several pictures (Pillow calls it MPO) does not move:
        # its first, main picture is written alone.
        if fmt != "JPEG" and (getattr(im, "is_animated", False) or getattr(im, "n_frames", 1) > 1):
            logger.warning(
                "image metadata not stripped: animated %s does not parse, kept as uploaded", fmt
            )
            return None
        if fmt == "JPEG" and (im.mode == "CMYK" or im.info.get("progressive")):
            most_pixels = min(most_pixels, _MAX_DECODED_HEAVY_JPEG_PIXELS)
        if im.width * im.height > most_pixels:
            raise _TooLargeToDecode(f"{im.width * im.height} pixels")
        im.load()
        icc = im.info.get("icc_profile")
        # Orientation first: the tag is about to be dropped.
        # Pillow shows all of an AVIF, also when only a part is meant to be shown.
        clean = _upright(im, shown, itself=True)
        out = io.BytesIO()
        kwargs: dict = {}
        if icc:
            kwargs["icc_profile"] = icc
        large = clean.width * clean.height > _MOST_PIXELS_PACKED_WELL
        if fmt == "JPEG":
            if clean.mode not in ("RGB", "L", "CMYK"):
                clean = clean.convert("RGB")
            clean.info.pop("comment", None)  # Pillow copies the source's comment otherwise
            clean.save(out, "JPEG", quality=_LOSSY_QUALITY, optimize=not large, **kwargs)
        elif fmt == "PNG":
            how: dict = {"compress_level": 1} if large else {"optimize": True}
            clean.save(out, "PNG", **how, **kwargs)
        elif fmt == "WEBP":
            # `exif=b""` and `xmp=b""` so no block is written even if
            # a future Pillow copies them from the source by default.
            clean.save(out, "WEBP", quality=_LOSSY_QUALITY, exif=b"", xmp=b"", **kwargs)
        elif fmt == "AVIF":
            # The quickest way: the others take many seconds for a photo.
            clean.save(out, "AVIF", quality=_LOSSY_QUALITY, speed=10, exif=b"", xmp=b"", **kwargs)
        else:  # pragma: no cover - detect_format returns only the above
            return None
        if fmt == "AVIF" and colours and not icc:
            return _with_colours(out.getvalue(), colours)
        return out.getvalue()


def _with_colours(data: bytes, colours: bytes) -> bytes:
    """An AVIF that Pillow wrote, with the numbers of its colours and brightness curve set
    to `colours`: Pillow keeps the values of the pixels and says sRGB."""
    at = data.find(b"colrnclx", 0, data.find(b"mdat"))
    return data if at < 0 else data[: at + 8] + colours + data[at + 12 :]


def _clean_webp(data: bytes) -> bytes | None:
    """The blocks taken out of the file, or for a turned picture of a usual size, or one
    whose chunks do not parse, the picture written anew."""
    stripped = strip_webp(data)
    if stripped is None:  # only a decode can tell whether there is a picture in it
        return reencode(data, "WEBP", _MAX_DECODED_WEBP_PIXELS)
    if is_turned_still_webp(stripped):
        try:
            return reencode(data, "WEBP", _MAX_DECODED_WEBP_PIXELS)
        except Exception as exc:  # noqa: BLE001 - too large or damaged: the tag stays
            logger.info("image cleaned without decoding: %s: %s", type(exc).__name__, exc)
    return None if stripped == data else stripped


def _clean(data: bytes, fmt: str) -> bytes | None:
    """`reencode`, or where the picture can't be decoded, the blocks taken out of the file.
    A HEIC or AVIF is written anew only when not every part of it is known."""
    if fmt == "WEBP":
        return _clean_webp(data)
    came = data
    boxed = fmt in ("HEIF", "AVIF")
    if boxed:
        data = one_of_each(data, fmt)
        blanked = blank_heif_metadata(data, known_only=True)
        if blanked is not None:
            return None if blanked == came else blanked
    try:
        return reencode(data, fmt, _MAX_DECODED_BOXED_PIXELS if boxed else _MAX_DECODED_PIXELS)
    except Exception as exc:  # noqa: BLE001 - too large, damaged, or over a limit
        stripped = _WITHOUT_DECODING[fmt](data)
        too_large = isinstance(exc, _TooLargeToDecode)
        if stripped is None and fmt == "HEIF" and too_large and b"moov" in data:
            # Its still pictures, which are what writing it anew keeps too.
            stripped = rebuild_still(data, without_movie=True)
        if stripped is None and data is not came:
            stripped = blank_heif_metadata(came)
        if stripped is None:
            raise
        if stripped == came:
            return None
        logger.info("image cleaned without decoding: %s: %s", type(exc).__name__, exc)
        return stripped


def _write_over(file, data: bytes) -> None:
    file.seek(0)
    file.truncate(0)
    file.write(data)
    file.seek(0)
    try:
        file.size = len(data)
    except AttributeError:  # pragma: no cover - UploadedFile always allows it
        pass


@one_file()
def heic_to_jpeg(file) -> bool:
    """Write a HEIC or HEIF still picture anew as a JPEG (`_jpeg_of_heif`). `file` is a
    Django uploaded file.

    Returns True when `file` now holds a JPEG. Any other file is left as it came, and so
    is a moving one, one that cannot be decoded, one over the limit, and one whose colours
    a JPEG cannot show, and one that waited too long for its turn: `strip_image_metadata`
    cleans those.
    """
    file.seek(0)
    head = file.read(_SNIFF_BYTES)
    file.seek(0)
    try:
        if detect_format(head) != "HEIF" or has_movie(file):
            return False
        if not _waiting_heif.acquire(blocking=False):
            logger.warning("HEIC not stored as a JPEG: others are waiting")
            return False
        try:
            if not _decoding_heif.acquire(timeout=_DECODE_WAIT_SECONDS):
                logger.warning("HEIC not stored as a JPEG: others are being decoded")
                return False
            try:
                file.seek(0)
                jpeg = _jpeg_of_heif(one_of_each(file.read(), "HEIF"))
            finally:
                _decoding_heif.release()
        finally:
            _waiting_heif.release()
    except Exception as exc:  # noqa: BLE001 - too large, damaged, or not for a JPEG
        logger.info("HEIC not stored as a JPEG: %s: %s", type(exc).__name__, exc)
        return False
    finally:
        file.seek(0)
    _write_over(file, jpeg)
    return True


@one_file()
def strip_image_metadata(file) -> bool:
    """Take EXIF, XMP and IPTC out of a picture, and the location out of a video, TIFF
    or raw file. `file` is a Django uploaded file.

    Returns True when the file's content was changed. Any failure keeps the upload as
    it came and is logged. The one exception raised is `PictureShownInPart`, for a
    cropped picture that cannot be cut: such an upload is not to be stored.
    """
    try:
        file.seek(0)
        head = file.read(_SNIFF_BYTES)
        file.seek(0)
        fmt = detect_format(head)
        # A TIFF, a raw file and a video are not read whole: they are changed where they are.
        if fmt is None and is_tiff(head):
            return blank_tiff_location(file)
        if fmt is None and is_raf(head):
            return blank_raf_location(file)
        if fmt is None and not is_boxed(head):
            return False
        if fmt is None or (fmt == "AVIF" and has_movie(file)):
            return blank_video_location(file)
        file.seek(0)
        data = file.read()
        file.seek(0)
        stripped = _clean(data, fmt)
    except PictureShownInPart:
        raise
    except DoesNotParse:
        file.seek(0)
        logger.warning("location not removed: the file does not parse, kept as uploaded")
        return False
    except Exception as exc:  # noqa: BLE001 - upload validation already accepted the file
        file.seek(0)
        logger.warning("image metadata not stripped: %s: %s", type(exc).__name__, exc)
        return False
    if stripped is None:
        return False
    _write_over(file, stripped)
    return True
