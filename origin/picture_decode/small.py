"""A smaller copy of one picture (`origin.services.small_pictures`).

Used by the server for a JPEG, PNG or WebP, and by `child` for a HEIC.
"""

from __future__ import annotations

import io

from PIL import Image

_JPEG_QUALITY = 85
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


def orientation_of(im: Image.Image, fmt: str) -> int | None:
    """The EXIF orientation tag, read without decoding the pixels."""
    # A PNG without the block in its header would be decoded whole to look for one further on.
    if fmt == "PNG" and "exif" not in im.info:
        return None
    try:
        return im.getexif().get(_ORIENTATION)
    except Exception:  # noqa: BLE001 - an unreadable block turns nothing
        return None


def gets_a_copy(
    im: Image.Image, fmt: str, width: int, orientation: int | None, most_pixels: int
) -> bool:
    """Whether a copy `width` pixels wide is made of `im`, told without decoding it."""
    # A HEIC or a JPEG with several pictures is not a moving one: its primary picture is used.
    if fmt in ("PNG", "WEBP") and getattr(im, "is_animated", False):
        return False
    if im.mode not in _MODES or im.width * im.height > most_pixels:
        return False
    return (im.height if orientation in _SIDEWAYS else im.width) > width


def make(im: Image.Image, fmt: str, width: int, orientation: int | None) -> bytes:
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
