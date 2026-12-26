"""Blank the location in a block of XMP text, keeping the block's length.

The location is what an attribute or an element named for it holds: a position
(`exif:GPSLatitude`, `drone-dji:GpsLongtitude`, `...Altitude`) or a place written out
(`photoshop:City`, `Iptc4xmpExt:LocationShown`), and the values inside a group named for
GPS. Everything else is left as it is. Works on UTF-8 and UTF-16, and on a block that stops in
the middle of a value, because its file ends there.
"""

from __future__ import annotations

import re

from origin.views.utils.in_place import DoesNotParse, spend

# The most of one XMP block that is read, far above what a camera or an editor writes.
MAX_XMP_BYTES = 4 * 1024 * 1024
_MAX_DEPTH = 1000
# What the loops below stop at.
_MARKS = (b"<", b"=", b'"', b"'")
# 0 stays 0, anything else becomes 255.
_NOT_ZERO = bytes(1) + b"\xff" * 255

_POSITION = re.compile(rb"gps|latitude|longitude|longtitude|altitude", re.IGNORECASE)
# A place written out, as Photoshop, IPTC Core and Extension and video editors name it.
# Unlike the words of a position, these are the whole name.
_PLACE_NAMES = frozenset(
    (
        b"City",
        b"State",
        b"Country",
        b"CountryCode",
        b"CountryName",
        b"ProvinceState",
        b"Sublocation",
        b"Location",
        b"LocationShown",
        b"LocationCreated",
        b"LocationName",
        b"LocationId",
        b"WorldRegion",
        b"shotLocation",
    )
)
_NAME = re.compile(rb"[^\s/>]*")
# What can end a tag, or start a value in which it does not.
_IN_TAG = re.compile(rb"""[<>"']""")
# Starts only where a name starts, so a long run of letters is looked at once.
_ATTRIBUTE = re.compile(rb"""(?<![\w.:-])([\w.:-]+)\s*=\s*("[^"]*"|'[^']*')""")
# A value that is opened and not closed before the text ends.
_OPEN_VALUE = re.compile(rb"""=\s*(?:(")[^"]*|(')[^']*)\Z""")


def _local(name: bytes) -> bytes:
    return name.rsplit(b":", 1)[-1]


def _names_location(name: bytes) -> bool:
    local = _local(name)
    return local in _PLACE_NAMES or bool(_POSITION.search(local))


def _tag_end(text: bytes, pos: int) -> tuple[int, bool]:
    """Where the tag that runs from `pos` ends, and whether it ends there with a `>`;
    a `>` inside a quoted value does not end it. Another `<` cuts a tag short."""
    while found := _IN_TAG.search(text, pos):
        mark, at = found[0], found.start()
        if mark in (b"<", b">"):
            return at, mark == b">"
        close = text.find(mark, at + 1)
        if close < 0:
            break
        pos = close + 1
    return len(text), False


def _location_spans(text: bytes, cut_off: bool) -> list[tuple[int, int]]:
    """Where in `text` a location is written, as `(start, end)`. `cut_off` says the text
    stops short, so what it ends in the middle of counts too."""
    spans: list[tuple[int, int]] = []
    open_elements: list[tuple[bytes, bool]] = []
    inside = 0  # how many of the open elements are named for a location
    pos = 0
    while pos < len(text):
        start = text.find(b"<", pos)
        end = len(text) if start < 0 else start
        if inside and text[pos:end].strip():
            spans.append((pos, end))
        if start < 0:
            break
        if text.startswith(b"<!--", start):
            close = text.find(b"-->", start + 4)
            if close < 0:
                break
            pos = close + 3
            continue
        if text.startswith(b"<![CDATA[", start):
            close = text.find(b"]]>", start + 9)
            if close < 0 and not cut_off:
                break
            if close < 0:
                close = len(text)
            if inside:
                spans.append((start + 9, close))
            pos = close + 3
            continue
        close, whole = _tag_end(text, start + 1)
        tag = text[start + 1 : close]
        pos = close + whole
        stops = cut_off and not whole and close == len(text)
        if not (whole or stops):
            continue
        if tag[:1] in (b"?", b"!"):
            continue
        if tag[:1] == b"/":
            if open_elements and open_elements[-1][0] == tag[1:].strip():
                inside -= open_elements.pop()[1]
            continue
        name = _NAME.match(tag).group()
        if stops and (value := _OPEN_VALUE.search(tag)):
            tag += value[1] or value[2]  # read as a value that ends where the text does
        attributes = list(_ATTRIBUTE.finditer(tag))
        named = _names_location(name) or any(
            found[1] == b"name" and b"gps" in found[2].lower() for found in attributes
        )
        for found in attributes:
            attribute = found[1]
            if attribute.startswith(b"xmlns"):
                continue
            if _names_location(attribute) or ((inside or named) and _local(attribute) == b"value"):
                # Between the quotes.
                spans.append((start + 2 + found.start(2), start + found.end(2)))
        if not tag.endswith(b"/"):
            if len(open_elements) >= _MAX_DEPTH:
                raise DoesNotParse
            open_elements.append((name, named))
            inside += named
    return spans


def blank_xmp_position(data: bytes, *, cut_off: bool = False) -> bytes:
    """`data` with any location in it written over with spaces, as long as before.
    `cut_off`: `data` is the start of a block that stops short."""
    # The offset of the first letter and the bytes a letter takes.
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        first, width, little = 2, 2, data[0] == 0xFF
    elif data[:2] in (b"<\x00", b"\x00<"):
        first, width, little = 0, 2, data[0] == 0x3C
    else:
        first, width, little = 0, 1, True
    text = data
    if width == 2:
        # One byte a letter: the low ones, with a `?` for any letter outside Latin-1.
        count = (len(data) - first) // 2
        low = data[first + (0 if little else 1) :: 2][:count]
        high = data[first + (1 if little else 0) :: 2][:count]
        other = int.from_bytes(high.translate(_NOT_ZERO), "big")
        letters = (int.from_bytes(low, "big") & ~other) | (
            int.from_bytes(b"?" * count, "big") & other
        )
        text = letters.to_bytes(count, "big")
    spend(sum(text.count(mark) for mark in _MARKS))
    spans = _location_spans(text, cut_off)
    if not spans:
        return data
    space = b" " if width == 1 else (b" \x00" if little else b"\x00 ")
    out = bytearray(data)
    for start, end in spans:
        out[first + start * width : first + end * width] = space * (end - start)
    return bytes(out)
