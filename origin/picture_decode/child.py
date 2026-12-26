"""The program that decodes one HEIC or AVIF and writes it anew, without metadata: as
what it was, or a HEIC as a JPEG or as a smaller copy.

It is run by `process.decode`, never imported into the server. The picture comes on
standard input, the new file leaves on standard output, and what to do is one argument
in JSON. It sets its own limits before it reads anything.
"""

from __future__ import annotations

import ctypes
import io
import json
import mmap
import os
import resource
import signal
import sys

# Exit codes that `process` reads. Any other is a failure.
DONE, TOO_LARGE, KEEP = 0, 3, 4

# Quality used when a lossy format has to be written again. High enough
# that a re-encode is not visible; the pixels were already lossy.
_QUALITY = 92
# How a HEIC is encoded: quickly, and one frame at a time on two threads, which holds
# less in memory.
_HEIF_ENCODER = {"preset": "fast", "x265:frame-threads": "1", "x265:pools": "2"}
_THREADS = 2
# Numbers for colours (CICP) that a plain JPEG cannot show: the primaries of BT.2020,
# and the brightness curves PQ and HLG.
_P3_PRIMARIES, _BT2020_PRIMARIES = 12, 9
_HDR_CURVES = (16, 18)
# A larger JPEG is packed the quick way: the best way takes more memory or time.
_MOST_PIXELS_PACKED_WELL = 12_000_000
# Every picture of a multi-picture HEIC is decoded and held at once. Phones
# write two or three.
_MAX_HEIF_PICTURES = 8


class TooLarge(Exception):
    """More pixels than are decoded."""


def limit(memory: int, address_space: int) -> None:
    """Hold this process to `memory` bytes of its own data and `address_space` bytes of
    addresses, and end it with the server. Raises when the system does not hold the
    first."""
    for kind, most in (
        (resource.RLIMIT_DATA, memory),
        (resource.RLIMIT_AS, address_space),
        (resource.RLIMIT_CORE, 0),
    ):
        hard = resource.getrlimit(kind)[1]
        most = most if hard == resource.RLIM_INFINITY else min(most, hard)
        resource.setrlimit(kind, (most, most))
    try:
        mmap.mmap(-1, memory, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS).close()
    except (OSError, MemoryError):
        pass
    else:
        raise RuntimeError("the memory limit is not held")
    try:  # short of memory, the system ends this process before the server
        with open("/proc/self/oom_score_adj", "w") as score:
            score.write("1000")
    except OSError:
        pass
    set_death_signal = 1  # PR_SET_PDEATHSIG
    ctypes.CDLL(None).prctl(set_death_signal, signal.SIGKILL)


def _heif(data: bytes, most_pixels: int) -> bytes:
    """Every picture of the file written again, upright."""
    from PIL import Image

    from origin.picture_decode.upright import upright

    with Image.open(io.BytesIO(data), formats=["HEIF"]) as im:
        count = getattr(im, "n_frames", 1)
        primary = im.tell()  # pillow-heif opens at the primary picture
        pictures = []
        pixels = 0
        for index in range(count):
            im.seek(index)
            # Transparency is a picture of its own to the encoder.
            pixels += im.width * im.height * (2 if "A" in im.mode else 1)
            # Together no larger than the largest single picture Pillow decodes.
            if count > 1 and (count > _MAX_HEIF_PICTURES or pixels > 2 * Image.MAX_IMAGE_PIXELS):
                raise ValueError(f"HEIF with {count} pictures is over the limit")
            if pixels > most_pixels:
                raise TooLarge(f"{pixels} pixels")
            clean = upright(im)
            # pillow-heif rejects an empty `exif=`, and writes `info["exif"]`, `info["xmp"]`
            # and `info["metadata"]` back: so drop them from the image instead.
            for key in ("exif", "xmp", "XML:com.adobe.xmp", "iptc", "metadata"):
                clean.info.pop(key, None)
            pictures.append(clean)
        out = io.BytesIO()
        first, *rest = pictures
        first.save(
            out,
            "HEIF",
            quality=_QUALITY,
            save_all=True,
            append_images=rest,
            primary_index=primary,
            enc_params=_HEIF_ENCODER,
        )
        return out.getvalue()


def _avif(data: bytes, most_pixels: int, shown: list[int] | None, colours: str) -> bytes | None:
    """The picture of a still AVIF written again, upright, or None for one with several."""
    from PIL import Image

    from origin.picture_decode.upright import upright

    with Image.open(io.BytesIO(data), formats=["AVIF"]) as im:
        if getattr(im, "is_animated", False) or getattr(im, "n_frames", 1) > 1:
            return None
        if im.width * im.height > most_pixels:
            raise TooLarge(f"{im.width * im.height} pixels")
        im.load()
        icc = im.info.get("icc_profile")
        # Orientation first: the tag is about to be dropped.
        # Pillow shows all of an AVIF, also when only a part is meant to be shown.
        clean = upright(im, tuple(shown) if shown else None, itself=True)
        out = io.BytesIO()
        kwargs = {"icc_profile": icc} if icc else {}
        # The quickest way: the others take many seconds for a photo.
        clean.save(out, "AVIF", quality=_QUALITY, speed=10, exif=b"", xmp=b"", **kwargs)
        if colours and not icc:
            return _with_colours(out.getvalue(), bytes.fromhex(colours))
        return out.getvalue()


def _with_colours(data: bytes, colours: bytes) -> bytes:
    """An AVIF that Pillow wrote, with the numbers of its colours and brightness curve set
    to `colours`: Pillow keeps the values of the pixels and says sRGB."""
    at = data.find(b"colrnclx", 0, data.find(b"mdat"))
    return data if at < 0 else data[: at + 8] + colours + data[at + 12 :]


def _see_through(mode: str) -> bool:
    return "A" in mode or "a" in mode  # `a`: already multiplied into the colours


def _profile_of(info: dict) -> bytes | None:
    """The colour profile for a JPEG of the picture that `info` describes. Raises
    ValueError for colours that a JPEG of 8 bits cannot show."""
    from origin.picture_decode.display_p3 import DISPLAY_P3

    numbers = info.get("nclx_profile") or {}
    primaries, curve = numbers.get("color_primaries"), numbers.get("transfer_characteristics")
    if curve in _HDR_CURVES:
        raise ValueError("a high dynamic range picture")
    if icc := info.get("icc_profile"):
        return icc
    if primaries == _BT2020_PRIMARIES:
        raise ValueError("a picture in the colours of BT.2020")
    return DISPLAY_P3 if primaries == _P3_PRIMARIES else None


def _on_white(im):
    """`im` as a JPEG can hold it: what is see-through becomes white."""
    from PIL import Image

    if _see_through(im.mode):
        im = im.convert("LA" if im.mode.startswith("L") else "RGBA")
        white = Image.new(im.mode[:-1], im.size, "white")
        white.paste(im, mask=im.getchannel("A"))
        return white
    return im if im.mode in ("RGB", "L") else im.convert("RGB")


def _jpeg(data: bytes, most_pixels: int) -> bytes:
    """The main picture of a HEIC as a JPEG, upright and cut as the file says, with its
    colour profile and nothing else of the file."""
    from PIL import Image

    from origin.picture_decode.display_p3 import DISPLAY_P3
    from origin.picture_decode.upright import upright

    with Image.open(io.BytesIO(data), formats=["HEIF"]) as im:  # opens at the main picture
        pixels = im.width * im.height * (2 if _see_through(im.mode) else 1)
        if pixels > most_pixels:
            raise TooLarge(f"{pixels} pixels")
        profile = _profile_of(im.info)
        clean = _on_white(upright(im, itself=True))
        clean.info.clear()  # or Pillow writes parts of it into the JPEG
        if profile is DISPLAY_P3 and clean.mode != "RGB":
            profile = None  # a profile of three colours does not fit a grey picture
        out = io.BytesIO()
        kwargs = {"icc_profile": profile} if profile else {}
        large = clean.width * clean.height > _MOST_PIXELS_PACKED_WELL
        clean.save(out, "JPEG", quality=_QUALITY, optimize=not large, **kwargs)
        return out.getvalue()


def _small(data: bytes, most_pixels: int, width: int) -> bytes | None:
    """A copy of the main picture `width` pixels wide, or None where it gets none."""
    from PIL import Image

    from origin.picture_decode import small

    with Image.open(io.BytesIO(data), formats=["HEIF"]) as im:  # opens at the main picture
        orientation = small.orientation_of(im, "HEIF")
        if not small.gets_a_copy(im, "HEIF", width, orientation, most_pixels):
            return None
        return small.make(im, "HEIF", width, orientation)


_TASKS = {"heif": _heif, "avif": _avif, "jpeg": _jpeg, "small": _small}


def _prepare() -> None:
    """Load the decoders, each held to a few threads."""
    import pillow_heif
    from PIL import AvifImagePlugin

    pillow_heif.register_heif_opener()
    pillow_heif.options.DECODE_THREADS = _THREADS
    AvifImagePlugin.DEFAULT_MAX_THREADS = _THREADS


def main() -> None:
    # Only the new file goes out, and one line about a failure: what the libraries print
    # is dropped.
    result, said = os.dup(1), os.dup(2)
    nowhere = os.open(os.devnull, os.O_WRONLY)
    os.dup2(nowhere, 1)
    os.dup2(nowhere, 2)
    code = 1
    try:
        asked = json.loads(sys.argv[1])
        limit(asked.pop("memory"), asked.pop("address_space"))
        # The root of the project, which `-I` leaves off the path.
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
        _prepare()
        task = _TASKS[asked.pop("task")]
        made = task(sys.stdin.buffer.read(), **asked)
        if made is None:
            code = KEEP
        else:
            with os.fdopen(result, "wb") as out:
                out.write(made)
            code = DONE
    except TooLarge as exc:
        code = TOO_LARGE
        os.write(said, str(exc).encode()[:200])
    except BaseException as exc:  # noqa: BLE001 - whatever it is, it ends here
        os.write(said, f"{type(exc).__name__}: {exc}".encode(errors="replace")[:200])
    # No clean-up: a decoder's threads cannot keep the process.
    os._exit(code)


if __name__ == "__main__":
    main()
