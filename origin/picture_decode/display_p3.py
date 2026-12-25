"""A colour profile for Display P3, for a picture that gives its colours as numbers only.

A JPEG says its colours with a profile. This one is a matrix profile (ICC 2.4): the
three colours of Display P3 as seen under D50, and the brightness curve of sRGB.
"""

import struct

# X, Y and Z of red, green and blue, and of the white of the profile.
_COLOURS = {
    b"rXYZ": (0.51512, 0.24120, -0.00105),
    b"gXYZ": (0.29198, 0.69225, 0.04189),
    b"bXYZ": (0.15710, 0.06657, 0.78407),
    b"wtpt": (0.96420, 1.00000, 0.82491),
}
_STEPS = 1024


def _xyz(numbers: tuple[float, ...]) -> bytes:
    return b"XYZ " + bytes(4) + b"".join(struct.pack(">i", round(n * 65536)) for n in numbers)


def _curve() -> bytes:
    points = (i / (_STEPS - 1) for i in range(_STEPS))
    linear = (x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in points)
    table = struct.pack(f">{_STEPS}H", *(round(y * 65535) for y in linear))
    return b"curv" + bytes(4) + struct.pack(">I", _STEPS) + table


def _profile() -> bytes:
    name = b"Display P3\0"
    description = (
        b"desc" + bytes(4) + struct.pack(">I", len(name)) + name + bytes(4 + 4 + 2 + 1 + 67)
    )
    tags = {b"desc": description, b"cprt": b"text" + bytes(4) + b"No copyright\0"}
    tags |= {kind: _xyz(numbers) for kind, numbers in _COLOURS.items()}
    curve = _curve()
    tags |= {kind: curve for kind in (b"rTRC", b"gTRC", b"bTRC")}
    table, body, places = b"", b"", {}
    start = 128 + 4 + 12 * len(tags)
    for kind, held in tags.items():
        if held not in places:
            places[held] = start + len(body)
            body += held + bytes(-len(held) % 4)
        table += kind + struct.pack(">II", places[held], len(held))
    header = struct.pack(
        ">I4sI4s4s4s", start + len(body), bytes(4), 0x02400000, b"mntr", b"RGB ", b"XYZ "
    )
    header += struct.pack(">6H", 2026, 1, 1, 0, 0, 0) + b"acsp" + bytes(28)
    header += _xyz(_COLOURS[b"wtpt"])[8:] + bytes(48)
    return header + struct.pack(">I", len(tags)) + table + body


DISPLAY_P3 = _profile()
