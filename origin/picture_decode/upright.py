"""Turn a picture as its orientation tag says."""

from __future__ import annotations

from PIL import Image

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


def upright(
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
