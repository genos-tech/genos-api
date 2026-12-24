"""Files that run a program on the computer of whoever opens them.

By name: what Windows starts on a double click, and nothing a team sends each other as work. Source
code, scripts that open in an editor, archives, disk images, phone app packages and Office files
with macros are not here. By content: a Windows program under any name.
"""

from __future__ import annotations

import os

PROGRAM_ENDINGS = frozenset(
    {
        # Programs and installers. Not `com`, which ends a web address too: today's Windows starts
        # one only when its content is a program's, and that is found by content.
        *("exe", "scr", "pif", "cpl", "gadget", "application"),
        *("msi", "msp", "msix", "msixbundle", "appx", "appxbundle", "appinstaller"),
        # scripts that Windows runs
        *("bat", "cmd", "vbs", "vbe", "jse", "wsf", "wsh", "hta"),
        # shortcuts and settings that start something
        *("lnk", "scf", "reg", "msc", "settingcontent-ms", "library-ms", "chm", "xll"),
    }
)


def has_program_ending(name: str) -> bool:
    # Windows drops dots and spaces at the end of a name.
    _, dot, ending = name.rstrip(". ").rpartition(".")
    return bool(dot) and ending.lower() in PROGRAM_ENDINGS


def is_windows_program(file) -> bool:
    """Whether `file` starts as one does: `MZ`, and at byte 60 the place of a `PE` mark."""
    head = file.read(64)
    found = False
    if head.startswith(b"MZ") and len(head) == 64:
        file.seek(int.from_bytes(head[60:], "little"), os.SEEK_SET)
        found = file.read(4) == b"PE\0\0"
    file.seek(0)
    return found
