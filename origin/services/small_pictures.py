"""Smaller copies of stored pictures, for a screen that shows them small (MIP-3613).

`/media/<path>?w=800` answers with a copy of the picture 800 pixels wide. `serve_media` runs the
access rule on `<path>` first and only then asks here: a copy has no address of its own.

A copy is made on the first request and kept at `_small/<width>/<path>` under MEDIA_ROOT, and
`MediaStorage.delete` deletes it with its original. An empty file there means there is no copy to
give (it would be no smaller than the original, or the picture does not decode), so that is not
worked out again.

The original is served instead for: a moving picture (GIF, animated PNG or WebP), a file that is not
a JPEG, PNG, WebP or HEIC picture, a picture no wider than the width asked for, one of more than
`_MAX_DECODED_PIXELS` (a WebP: `_MAX_WEBP_PIXELS`), a WebP file of more than `_MAX_WEBP_BYTES`,
one that does not decode, and while other copies are being made.
"""

from __future__ import annotations

import io
import logging
import os
import stat
import threading
import uuid

from django.utils._os import safe_join
from PIL import Image

from origin.services.media_storage import SMALL_ROOT, partial_prefix

logger = logging.getLogger(__name__)

# The widths that can be asked for. Each one is another file per picture, so the list is short.
SMALL_WIDTHS = (800,)
_MAX_DECODED_PIXELS = 50_000_000
# WebP takes more memory than the other formats: its decoder holds the whole file and several
# pictures' worth of pixels. These keep one copy at about 250 MB, a 12 MP camera picture included.
_MAX_WEBP_PIXELS = 12_600_000
_MAX_WEBP_BYTES = 50 * 1024 * 1024
_JPEG_QUALITY = 85
# One picture is decoded at a time in a process: the memory that takes grows with its pixels.
_decoding = threading.BoundedSemaphore(1)
# How long a request waits for its turn before it answers with the original.
_DECODER_WAIT_SECONDS = 3
# The requests that may hold a thread for this at once, decoding or waiting; further ones get the
# original at once, so the other threads of the process are left for everything else.
_line = threading.BoundedSemaphore(4)

_SNIFF_BYTES = 256
_FORMATS = ("JPEG", "PNG", "WEBP", "HEIF")
# Modes whose colours survive the conversion to RGB or RGBA.
_MODES = ("1", "L", "LA", "P", "RGB", "RGBA")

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
# The orientations that swap width and height.
_SIDEWAYS = (5, 6, 7, 8)


def small_copy(root: str, name: str, width: int) -> tuple[str, str] | None:
    """The copy of `name` at `width` pixels, made now if need be.

    `name` is a normalized path under `root` that the caller has already authorized. Returns the
    copy's path under `root` and its content type, or None when the original is to be served.
    """
    try:
        source = safe_join(root, name)
        original = os.stat(source)
        if not stat.S_ISREG(original.st_mode):
            return None
        copy_name = f"{SMALL_ROOT}/{width}/{name}"
        copy = safe_join(root, copy_name)
        head = _kept_head(copy, original.st_mtime)
        if head is None:
            head = _make_and_keep(root, name, width, original)
        if not head:
            return None
        return copy_name, "image/png" if head.startswith(b"\x89PNG") else "image/jpeg"
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001 - whatever goes wrong, the original can still be served
        # The message is left out: it can hold the file's name, which is the uploader's text.
        logger.warning("small_pictures: no copy made (%s)", type(e).__name__)
        return None


def _kept_head(copy: str, original_mtime: float) -> bytes | None:
    """The first bytes of the copy kept for this original: b"" for "serve the original", None when
    there is none, or it is older than the original."""
    try:
        with open(copy, "rb") as file:
            if os.fstat(file.fileno()).st_mtime < original_mtime:
                return None
            return file.read(8)
    except FileNotFoundError:
        return None


def _make_and_keep(root: str, name: str, width: int, original: os.stat_result) -> bytes:
    """Make the copy and store it. Returns as `_kept_head`, b"" also when nothing was stored."""
    # Imported here: `origin.views` loads every view. It also registers the HEIC opener.
    from origin.views.utils.image_sanitize import detect_format  # noqa: PLC0415

    source = safe_join(root, name)
    with open(source, "rb") as file:
        fmt = detect_format(file.read(_SNIFF_BYTES))
    if fmt not in _FORMATS or (fmt == "WEBP" and original.st_size > _MAX_WEBP_BYTES):
        return b""
    # Opening decodes no pixels, so a picture that gets no copy waits for no turn. It reads the
    # header only, except of a WebP, whose whole file is read.
    with Image.open(source, formats=[fmt]) as im:
        orientation = _orientation(im, fmt)
        if not _gets_a_copy(im, fmt, width, orientation):
            return b""
        if not _line.acquire(blocking=False):
            return b""
        try:
            if not _decoding.acquire(timeout=_DECODER_WAIT_SECONDS):
                return b""
            try:
                copy = safe_join(root, f"{SMALL_ROOT}/{width}/{name}")
                # Made by the request that held the turn before this one.
                head = _kept_head(copy, original.st_mtime)
                if head is not None:
                    return head
                data = _made_or_nothing(im, fmt, width, orientation)
                if len(data) >= original.st_size:
                    data = b""
                # Written before the turn is given up, so the next request finds it.
                _write(copy, data, partial_prefix(name))
            finally:
                _decoding.release()
        finally:
            _line.release()
    # The original may have been deleted while its copy was being made.
    if not os.path.exists(source):
        os.remove(copy)
        return b""
    return data[:8]


def _made_or_nothing(im: Image.Image, fmt: str, width: int, orientation: int | None) -> bytes:
    """`_make`, or b"" for a picture that does not decode. A failure that may pass is raised."""
    try:
        return _make(im, fmt, width, orientation)
    except MemoryError:
        raise
    except Exception as e:  # noqa: BLE001 - the picture's own data, which will not change
        # An `errno` is the volume failing to read, not the picture.
        if isinstance(e, OSError) and e.errno:
            raise
        logger.warning("small_pictures: a picture did not decode (%s)", type(e).__name__)
        return b""


def _write(path: str, data: bytes, prefix: str) -> None:
    """Put `data` at `path` in one step, so no request reads half a copy."""
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    # A short name of its own: the original's may already be as long as a file name can be.
    partial = os.path.join(folder, f"{prefix}{uuid.uuid4().hex}.part")
    try:
        with open(partial, "xb") as file:
            file.write(data)
        os.replace(partial, path)
    finally:
        if os.path.exists(partial):
            os.remove(partial)


def _orientation(im: Image.Image, fmt: str) -> int | None:
    """The EXIF orientation tag, read without decoding the pixels."""
    # A PNG without the block in its header would be decoded whole to look for one further on.
    if fmt == "PNG" and "exif" not in im.info:
        return None
    try:
        return im.getexif().get(_ORIENTATION)
    except Exception:  # noqa: BLE001 - an unreadable block turns nothing
        return None


def _gets_a_copy(im: Image.Image, fmt: str, width: int, orientation: int | None) -> bool:
    # A HEIC or a JPEG with several pictures is not a moving one: its primary picture is used.
    if fmt in ("PNG", "WEBP") and getattr(im, "is_animated", False):
        return False
    most_pixels = _MAX_WEBP_PIXELS if fmt == "WEBP" else _MAX_DECODED_PIXELS
    if im.mode not in _MODES or im.width * im.height > most_pixels:
        return False
    return (im.height if orientation in _SIDEWAYS else im.width) > width


def _make(im: Image.Image, fmt: str, width: int, orientation: int | None) -> bytes:
    """`im` scaled to `width` pixels wide, upright, with its colour profile and none of its other
    metadata."""
    scale = width / (im.height if orientation in _SIDEWAYS else im.width)
    size = (max(1, round(im.width * scale)), max(1, round(im.height * scale)))
    if fmt == "JPEG":
        # Decodes at a fraction of the size, which takes that much less memory.
        im.draft(im.mode, size)
    im.load()
    profile = im.info.get("icc_profile")
    small = im
    if small.mode in ("1", "P", "LA") or "transparency" in small.info:
        see_through = small.mode == "LA" or "transparency" in small.info
        small = small.convert("RGBA" if see_through else "RGB")
    small = small.resize(size, Image.Resampling.LANCZOS)
    if orientation in _TURNS:
        small = small.transpose(_TURNS[orientation])
    # The encoders write back what `info` holds (EXIF, XMP, text), so nothing is left in it.
    small.info = {}
    # A colour profile describes gray or colour, not both: it goes only with the kind it is for.
    space = b"GRAY" if small.mode == "L" else b"RGB "
    options = {"icc_profile": profile} if profile and profile[16:20] == space else {}
    out = io.BytesIO()
    if small.mode == "RGBA" and small.getextrema()[3][0] < 255:
        small.save(out, "PNG", optimize=True, **options)
    else:
        if small.mode == "RGBA":
            small = small.convert("RGB")
        small.save(out, "JPEG", quality=_JPEG_QUALITY, optimize=True, **options)
    return out.getvalue()
