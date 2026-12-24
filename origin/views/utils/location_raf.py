"""Take the location out of a Fujifilm RAF raw file where it is.

A RAF file is a header, a JPEG preview of the shot and the sensor data. The camera's
EXIF, and with it the position, is in the preview, as is any XMP or IPTC. The header
says where the preview is.
"""

from __future__ import annotations

from origin.views.utils.in_place import DoesNotParse, Patches
from origin.views.utils.location_tiff import blank_previews

_START = b"FUJIFILMCCD-RAW "
# Where the header says where the preview starts, and how long it is.
_PREVIEW_AT, _PREVIEW_LENGTH = 84, 88


def is_raf(head: bytes) -> bool:
    return head.startswith(_START)


def blank_raf_location(file) -> bool:
    """Take the location out of the RAF file in `file`, in place. True when anything
    was written. Raises `DoesNotParse`, with the file untouched."""
    patches = Patches(file)
    start = int.from_bytes(patches.read(_PREVIEW_AT, 4), "big")
    length = int.from_bytes(patches.read(_PREVIEW_LENGTH, 4), "big")
    if start + length > patches.size or patches.read(start, 3) != b"\xff\xd8\xff":
        raise DoesNotParse
    blank_previews(patches, start, start + length)
    return patches.apply()
