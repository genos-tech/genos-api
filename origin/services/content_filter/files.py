"""Files that run a program on the computer of whoever opens them.

By name: what Windows starts on a double click, and nothing a team sends each other as work. Source
code, scripts that open in an editor, archives, disk images, phone app packages and Office files
with macros are not here. By content: a Windows program under any name.
"""

from __future__ import annotations

PROGRAM_ENDINGS = frozenset(
    {
        # programs and installers
        *("exe", "com", "scr", "pif", "cpl", "gadget", "application"),
        *("msi", "msp", "msix", "msixbundle", "appx", "appxbundle", "appinstaller"),
        # scripts that Windows runs
        *("bat", "cmd", "vbs", "vbe", "jse", "wsf", "wsh", "hta"),
        # shortcuts and settings that start something
        *("lnk", "scf", "reg", "msc", "settingcontent-ms", "library-ms", "chm", "xll"),
    }
)


def is_dangerous(name: str, head: bytes) -> bool:
    """Whether a file with this name and these first bytes is one of them."""
    # Windows drops dots and spaces at the end of a name.
    _, dot, ending = name.rstrip(". ").rpartition(".")
    return (bool(dot) and ending.lower() in PROGRAM_ENDINGS) or _is_windows_program(head)


def _is_windows_program(head: bytes) -> bool:
    if not head.startswith(b"MZ") or len(head) < 64:
        return False
    start = int.from_bytes(head[60:64], "little")
    return head[start : start + 4] == b"PE\0\0"
