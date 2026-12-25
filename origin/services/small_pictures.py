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
a file of more segments, chunks or scans than are opened (`picture_parts`),
one that does not decode, and while other copies are being made.

A HEIC is decoded only in a process of its own (`origin.picture_decode`), which is held to a set
amount of memory and time.
"""

from __future__ import annotations

import logging
import mmap
import os
import stat
import threading
import uuid
from collections.abc import Callable

from django.utils._os import safe_join
from PIL import Image

from origin.picture_decode import process
from origin.picture_decode.small import gets_a_copy as _gets_a_copy
from origin.picture_decode.small import make as _make
from origin.picture_decode.small import orientation_of as _orientation
from origin.services.media_storage import SMALL_ROOT, partial_prefix

logger = logging.getLogger(__name__)

# The widths that can be asked for. Each one is another file per picture, so the list is short.
SMALL_WIDTHS = (800,)
_MAX_DECODED_PIXELS = 50_000_000
# WebP takes more memory than the other formats: its decoder holds the whole file and several
# pictures' worth of pixels. These keep one copy at about 250 MB, a 12 MP camera picture included.
_MAX_WEBP_PIXELS = 12_600_000
_MAX_WEBP_BYTES = 50 * 1024 * 1024
# One picture is decoded at a time in a process: the memory that takes grows with its pixels.
_decoding = threading.BoundedSemaphore(1)
# How long a request waits for its turn before it answers with the original.
_DECODER_WAIT_SECONDS = 3
# The requests that may hold a thread for this at once, decoding or waiting; further ones get the
# original at once, so the other threads of the process are left for everything else.
_line = threading.BoundedSemaphore(4)

_SNIFF_BYTES = 256
_FORMATS = ("JPEG", "PNG", "WEBP", "HEIF")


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
    # Imported here: `origin.views` loads every view.
    from origin.views.utils.image_sanitize import detect_format  # noqa: PLC0415
    from origin.views.utils.picture_parts import too_many  # noqa: PLC0415

    source = safe_join(root, name)
    with open(source, "rb") as file:
        fmt = detect_format(file.read(_SNIFF_BYTES))
    if fmt not in _FORMATS or (fmt == "WEBP" and original.st_size > _MAX_WEBP_BYTES):
        return b""
    # A HEIC is not opened here: the process that decodes it also says whether it gets a copy.
    if fmt == "HEIF":
        return _in_turn(root, name, width, original, lambda: _made_apart(source, width))
    # Counted from a map of the file, which reads only where the walk goes.
    with open(source, "rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
        if too_many(data, fmt):
            return b""
    # Opening decodes no pixels, so a picture that gets no copy waits for no turn. It reads the
    # header only, except of a WebP, whose whole file is read.
    with Image.open(source, formats=[fmt]) as im:
        orientation = _orientation(im, fmt)
        most_pixels = _MAX_WEBP_PIXELS if fmt == "WEBP" else _MAX_DECODED_PIXELS
        if not _gets_a_copy(im, fmt, width, orientation, most_pixels):
            return b""
        # A large picture also takes the turn that uploads take.
        pixels = im.width * im.height * (4 if fmt == "WEBP" else 1)

        def make() -> bytes:
            with process.turn_for(pixels, _DECODER_WAIT_SECONDS):
                return _made_or_nothing(im, fmt, width, orientation)

        return _in_turn(root, name, width, original, make)


def _in_turn(
    root: str, name: str, width: int, original: os.stat_result, make: Callable[[], bytes]
) -> bytes:
    """What `make` gives, stored as the copy. b"" without it while others are being made."""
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
            data = make()
            if len(data) >= original.st_size:
                data = b""
            # Written before the turn is given up, so the next request finds it.
            _write(copy, data, partial_prefix(name))
        finally:
            _decoding.release()
    finally:
        _line.release()
    # The original may have been deleted while its copy was being made.
    if not os.path.exists(safe_join(root, name)):
        os.remove(copy)
        return b""
    return data[:8]


def _made_apart(source: str, width: int) -> bytes:
    """The copy of a HEIC, made in the process for it (`picture_decode`), or b"" where there is
    none to give. Raises `process.Busy` where another request may still make it."""
    with open(source, "rb") as file:
        data = file.read()
    try:
        made = process.decode(
            "small",
            data,
            wait=_DECODER_WAIT_SECONDS,
            most_pixels=_MAX_DECODED_PIXELS,
            width=width,
        )
    except process.Busy:
        raise
    except process.NotDecoded as e:  # the picture's own data, which will not change
        logger.warning("small_pictures: a picture did not decode (%s)", type(e).__name__)
        return b""
    return made or b""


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
