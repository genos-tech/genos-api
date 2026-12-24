"""Place names written as text are taken out of TIFF and raw files and videos (MIP-3683).

Every file here is made up; the places stand for where it was taken.
"""

import io
import struct
import time

from django.test import SimpleTestCase
from PIL import Image

from origin.views.utils.image_sanitize import strip_image_metadata
from origin.views.utils.location_xmp import blank_xmp_position

from .test_raw_location import (
    _ASCII,
    _BYTE,
    _LONG,
    _MODEL,
    _UNDEFINED,
    Tiff,
    _file,
    _read,
    jpeg_preview,
    raf_file,
)
from .test_video_location import box, movie

_TIFF_LOGGER = "origin.views.utils.location_tiff"

# City, sublocation, state, country code, country, and the place the picture shows.
_PLACES = {90: b"PlaceCity", 92: b"PlaceSpot", 95: b"PlaceState", 100: b"ZZZ"}
_PLACES |= {101: b"PlaceCountry", 26: b"ZZY", 27: b"PlaceShown"}
_KEPT = {5: b"KeepName", 80: b"KeepByline", 120: b"KeepCaption about the city"}


def dataset(number: int, value: bytes, record: int = 2) -> bytes:
    return struct.pack(">BBBH", 0x1C, record, number, len(value)) + value


def iptc() -> bytes:
    held = dataset(90, b"\x1b%G", record=1)  # the character set, in another record
    return held + b"".join(dataset(n, v) for n, v in sorted((_PLACES | _KEPT).items()))


def resource(number: int, data: bytes) -> bytes:
    """One Photoshop image resource, with no name."""
    head = b"8BIM" + struct.pack(">HHI", number, 0, len(data))
    return head + data + bytes(len(data) % 2)


_XMP = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:Description photoshop:City="PlaceCity">'
    b"<photoshop:Country>PlaceCountry</photoshop:Country></rdf:Description></x:xmpmeta>"
)


def resources() -> bytes:
    return (
        resource(0x03ED, b"KeepResolution00")
        + resource(0x0404, iptc())
        + resource(0x0424, _XMP)
        + resource(0x040B, b"KeepUrl")
    )


def jpeg_with_resources(held: bytes) -> bytes:
    picture = jpeg_preview()
    content = b"Photoshop 3.0\x00" + held
    segment = b"\xff\xed" + struct.pack(">H", len(content) + 2) + content
    return picture[:2] + segment + picture[2:]


class _Case(SimpleTestCase):
    def _strip(self, data: bytes, name: str = "a.tif") -> bytes:
        f = _file(data, name)
        self.assertTrue(strip_image_metadata(f))
        out = _read(f)
        self.assertEqual(len(out), len(data))
        for value in _PLACES.values():
            self.assertNotIn(value, out)
        # Again, there is nothing left to take out.
        self.assertFalse(strip_image_metadata(_file(out, name)))
        return out

    def _keeps(self, out: bytes, *values: bytes) -> None:
        for value in values:
            self.assertIn(value, out)


class IptcTests(_Case):
    def test_the_iptc_of_a_tiff(self):
        for order in "<>":
            for kind in (_BYTE, _UNDEFINED, _LONG):
                with self.subTest((order, kind)):
                    held = iptc()
                    if kind == _LONG:  # a common way to write it: padded to whole numbers
                        held += bytes(-len(held) % 4)
                        values = list(struct.unpack(order + "I" * (len(held) // 4), held))
                    else:
                        values = held
                    tiff = Tiff(order)
                    first = tiff.ifd((0x0110, _ASCII, _MODEL), (0x83BB, kind, values))
                    out = self._strip(tiff.done(first))
                    self._keeps(out, _MODEL, *_KEPT.values(), b"\x1b%G")

    def test_the_photoshop_resources_of_a_tiff(self):
        tiff = Tiff()
        first = tiff.ifd((0x0110, _ASCII, _MODEL), (0x8649, _BYTE, resources()))
        out = self._strip(tiff.done(first))
        self._keeps(out, _MODEL, *_KEPT.values(), b"KeepResolution00", b"KeepUrl")

    def test_a_preview_inside_a_raw_file(self):
        preview = jpeg_with_resources(resources())
        tiff = Tiff()
        at = tiff.put(preview)
        first = tiff.ifd((0x0201, _LONG, [at]), (0x0202, _LONG, [len(preview)]))
        for name, data in (("TIFF", tiff.done(first)), ("RAF", raf_file(preview))):
            with self.subTest(name):
                out = self._strip(data)
                self._keeps(out, *_KEPT.values(), b"KeepResolution00")
                start = data.index(preview)
                with Image.open(io.BytesIO(out[start : start + len(preview)])) as im:
                    im.load()

    def test_resources_cut_into_several_segments(self):
        # A long block is cut into segments, anywhere: here inside one large resource,
        # with what names a place before and after it.
        held = resource(0x0404, iptc()) + resource(0x040C, bytes(90_000))
        held += resource(0x0424, _XMP)
        parts = b""
        for at in range(0, len(held), 40_000):
            content = b"Photoshop 3.0\x00" + held[at : at + 40_000]
            parts += b"\xff\xed" + struct.pack(">H", len(content) + 2) + content
        picture = jpeg_preview()
        data = raf_file(picture[:2] + parts + picture[2:])
        out = self._strip(data, "a.raf")
        self._keeps(out, *_KEPT.values())

    def test_a_block_that_does_not_parse_leaves_the_rest_clean(self):
        cases = {
            "a dataset that runs past the end": (0x83BB, iptc() + b"\x1c\x02\x5a\x7f\xff"),
            "a size of a size that is too long": (0x83BB, iptc() + b"\x1c\x02\x5a\x80\x09"),
            "something else after the datasets": (0x83BB, iptc() + b"other"),
            "a resource that runs past the end": (0x8649, resources()[:-12]),
            "not a resource": (0x8649, resources() + b"something else!!"),
        }
        for name, (tag, held) in cases.items():
            with self.subTest(name):
                tiff = Tiff()
                first = tiff.ifd((0x02BC, _BYTE, _XMP), (tag, _BYTE, held))
                f = _file(tiff.done(first))
                with self.assertLogs(_TIFF_LOGGER, level="WARNING"):
                    self.assertTrue(strip_image_metadata(f))
                out = _read(f)
                self.assertIn(held, out)
                self.assertNotIn(b'City="PlaceCity"', out.replace(held, b""))

    def test_empty_place_fields_are_not_written(self):
        # As a camera writes them: the fields are there, filled with zeros.
        held = dataset(90, bytes(32)) + dataset(101, b"    ") + dataset(120, b"KeepCaption")
        tiff = Tiff()
        data = tiff.done(tiff.ifd((0x83BB, _BYTE, held)))
        f = _file(data)
        self.assertFalse(strip_image_metadata(f))
        self.assertEqual(_read(f), data)

    def test_an_extended_size(self):
        value = b"PlaceCity" * 4000
        held = struct.pack(">BBBHI", 0x1C, 2, 90, 0x8004, len(value)) + value
        tiff = Tiff()
        self._strip(tiff.done(tiff.ifd((0x83BB, _BYTE, held + dataset(120, b"KeepCaption")))))

    def test_many_small_datasets_take_bounded_time(self):
        held = dataset(90, b"") * 700_000
        tiff = Tiff()
        data = tiff.done(tiff.ifd(*[(0x83BB, _BYTE, held)]))
        started = time.monotonic()
        strip_image_metadata(_file(data))
        self.assertLess(time.monotonic() - started, 5)


_SHOWN = (
    b"<Iptc4xmpExt:LocationShown><rdf:Bag><rdf:li rdf:parseType='Resource'>"
    b"<Iptc4xmpExt:City>PlaceCity</Iptc4xmpExt:City>"
    b"<Iptc4xmpExt:LocationName><rdf:Alt><rdf:li xml:lang='x-default'>PlaceShown</rdf:li>"
    b"</rdf:Alt></Iptc4xmpExt:LocationName>"
    b"</rdf:li></rdf:Bag></Iptc4xmpExt:LocationShown>"
)
_EVERY_NAME = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
    b'<rdf:Description photoshop:City="PlaceCity" photoshop:State="PlaceState" '
    b"photoshop:Country='PlaceCountry' Iptc4xmpCore:Location=\"PlaceSpot\" "
    b'Iptc4xmpCore:CountryCode="ZZZ" xmpDM:shotLocation="PlaceShown" dc:format="KeepFormat">'
    b"<photoshop:City>PlaceCity</photoshop:City>"
    b"<photoshop:State><![CDATA[PlaceState]]></photoshop:State>"
    b"<Iptc4xmpExt:LocationCreated><rdf:Bag><rdf:li "
    b'Iptc4xmpExt:CountryName="PlaceCountry" Iptc4xmpExt:CountryCode="ZZZ" '
    b'Iptc4xmpExt:ProvinceState="PlaceState" Iptc4xmpExt:Sublocation="PlaceSpot" '
    b'Iptc4xmpExt:WorldRegion="ZZY" Iptc4xmpExt:LocationId="PlaceShown"/></rdf:Bag>'
    b"</Iptc4xmpExt:LocationCreated>" + _SHOWN + b"<dc:title>KeepTitle of a City</dc:title>"
    b'<exif:SubjectLocation>KeepFocus</exif:SubjectLocation><xmpDM:shotName x="KeepShot"/>'
    b"</rdf:Description></x:xmpmeta>"
)
_XMP_KEPT = (b"KeepFormat", b"KeepTitle of a City", b"KeepFocus", b"KeepShot", b"x-default")


class XmpTests(_Case):
    def test_every_way_a_place_is_named(self):
        for encoding in ("utf-8", "utf-16-le", "utf-16-be"):
            with self.subTest(encoding):
                block = _EVERY_NAME.decode().encode(encoding)
                out = blank_xmp_position(block)
                self.assertEqual(len(out), len(block))
                text = out.decode(encoding).encode()
                for value in _PLACES.values():
                    self.assertNotIn(value, text)
                self._keeps(text, *_XMP_KEPT, b"parseType='Resource'", b"</Iptc4xmpExt:City>")

    def test_in_a_tiff(self):
        tiff = Tiff()
        out = self._strip(tiff.done(tiff.ifd((0x02BC, _BYTE, _EVERY_NAME))))
        self._keeps(out, *_XMP_KEPT)

    def test_in_a_video(self):
        for name, data in (
            ("user data", movie(box(b"udta", box(b"XMP_", _EVERY_NAME)))),
            (
                "a box of its own",
                movie()
                + box(b"uuid", bytes.fromhex("be7acfcb97a942e89c71999491e3afac"), _EVERY_NAME),
            ),
        ):
            with self.subTest(name):
                out = self._strip(data, "a.mp4")
                self._keeps(out, *_XMP_KEPT)
