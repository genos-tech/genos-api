"""Blank the place names in IPTC data, keeping its length.

IPTC data is a list of datasets: a record number, a dataset number and a value. TIFF
files hold it under a tag of its own, or as one of Photoshop's image resources, next to
a copy of the XMP; a JPEG picture holds those resources in a segment. The values that
name a place are written over with spaces. Everything else is left as it is. Photoshop's
resources can also hold a copy of the EXIF, which the caller reads as the TIFF block it is.
"""

from __future__ import annotations

from collections.abc import Callable

from origin.views.utils.in_place import DoesNotParse, spend
from origin.views.utils.location_xmp import blank_xmp_position

# The datasets of record 2 that name a place: the location shown (code and name), city,
# sublocation, province or state, country code and country name.
_PLACES = frozenset((26, 27, 90, 92, 95, 100, 101))

# What an image resource starts with.
_RESOURCE_SIGNS = (b"8BIM", b"MeSa", b"AgHg", b"PHUT", b"DCSR")
_IPTC_RESOURCE, _XMP_RESOURCE = 0x0404, 0x0424
_EXIF_RESOURCES = frozenset((0x0422, 0x0423))


def blank_iptc_places(data: bytes, *, cut_off: bool = False) -> bytes:
    """`data` with its place names written over with spaces, as long as before.
    `cut_off`: `data` is the start of a block that stops short, and is read as far as it goes."""
    out, pos = bytearray(data), 0
    while pos < len(data):
        spend(1)
        if data[pos] != 0x1C:
            if cut_off or data[pos:].count(0) == len(data) - pos:  # padded to a length
                break
            raise DoesNotParse
        if pos + 5 > len(data):
            if cut_off:
                break
            raise DoesNotParse
        record, number = data[pos + 1], data[pos + 2]
        size, start = int.from_bytes(data[pos + 3 : pos + 5], "big"), pos + 5
        if size & 0x8000:  # a long value: these bytes say how many say its length
            width = size & 0x7FFF
            if not 1 <= width <= 4 or (cut_off and start + width > len(data)):
                if cut_off:
                    break
                raise DoesNotParse
            size = int.from_bytes(data[start : start + width], "big")
            start += width
        if start + size > len(data):
            if not cut_off:
                raise DoesNotParse
            size = len(data) - start
        # A camera writes the fields empty, filled with zeros: those stay.
        if record == 2 and number in _PLACES and data[start : start + size].strip(b"\x00 "):
            out[start : start + size] = b" " * size
        pos = start + size
    return bytes(out)


def blank_resource_places(
    data: bytes, blank_exif: Callable[[bytes], bytes], *, cut_off: bool = False
) -> bytes:
    """Photoshop's image resources with the place names in their IPTC and XMP written
    over with spaces, and each copy of the EXIF as `blank_exif` returns it, as long as
    before. `cut_off`: `data` is the start of a block that stops short, and is read as far
    as it goes."""
    out, pos = bytearray(data), 0
    while pos < len(data):
        spend(1)
        if not data.startswith(_RESOURCE_SIGNS, pos):
            if cut_off or data[pos:].count(0) == len(data) - pos:
                break
            raise DoesNotParse
        if pos + 7 > len(data):
            if cut_off:
                break
            raise DoesNotParse
        number = int.from_bytes(data[pos + 4 : pos + 6], "big")
        # The name: its length and its letters, to an even number of bytes.
        start = pos + 6 + ((data[pos + 6] + 2) & ~1) + 4
        size = int.from_bytes(data[start - 4 : start], "big")
        if cut_off and start > len(data):
            break
        if start + size > len(data):
            if not cut_off:
                raise DoesNotParse
            size = len(data) - start
        if number == _IPTC_RESOURCE:
            out[start : start + size] = blank_iptc_places(
                data[start : start + size], cut_off=cut_off
            )
        elif number == _XMP_RESOURCE:
            out[start : start + size] = blank_xmp_position(
                data[start : start + size], cut_off=cut_off
            )
        elif number in _EXIF_RESOURCES:
            out[start : start + size] = blank_exif(data[start : start + size])
        pos = start + size + size % 2
    return bytes(out)
