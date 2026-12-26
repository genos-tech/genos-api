"""Small still copies of the built-in emoji, all in one file (MIP-3752).

A picker shows hundreds of them at once, and a phone that asks for each one by itself waits for
hundreds of connections. This is the same for every team and holds nothing of a person:

    {"version": "...", "pictures": {"<storage name>": "<WebP, base64>"}}

A picture is at most `SIDE` pixels wide and high, of a moving one the first frame. The key is where
the picture itself is under MEDIA_ROOT, so a client matches it with the address it already has and
a team's own emoji of the same name is never taken for it.

The file is made on the first request and kept under MEDIA_ROOT, one per version. `/media/` does
not serve it: it has no rule there, and what has none is refused.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import threading
import uuid
from typing import BinaryIO

from django.conf import settings
from django.db.models import Count, Max, Q
from PIL import Image

from origin.models.common.team_emoji_models import TeamEmojiMaster

logger = logging.getLogger(__name__)

ROOT = "_emoji_pictures"
# Bump when what is in the file changes, such as the size of a picture.
_FORMAT = 1
SIDE = 105
_QUALITY = 75
_MAX_PIXELS = 4_000_000
_OPENED = ("PNG", "JPEG", "GIF", "WEBP")
_making = threading.Lock()


def _built_in():
    return TeamEmojiMaster.objects.filter(team__isnull=True)


def version() -> str | None:
    """Changes with every change of the built-in emoji. None where there are none."""
    rows = _built_in().aggregate(
        total=Count("emoji_id"),
        live=Count("emoji_id", filter=Q(is_deleted=False)),
        newest=Max("emoji_id"),
        changed=Max("ts_updated_at"),
    )
    if not rows["live"]:
        return None
    return hashlib.sha256(repr((_FORMAT, *rows.values())).encode()).hexdigest()[:32]


def opened(current: str) -> BinaryIO:
    """The file of this version, open to read, made now if there is none."""
    try:
        return open(_kept(current), "rb")
    except FileNotFoundError:  # a request for another version has just taken it away
        return open(_kept(current), "rb")


def _kept(current: str) -> str:
    folder = os.path.join(str(settings.MEDIA_ROOT), ROOT)
    path = os.path.join(folder, f"{current}.json")
    if os.path.exists(path):
        return path
    with _making:
        if not os.path.exists(path):
            _write(folder, path, _made(current))
    return path


def _made(current: str) -> bytes:
    pictures = {}
    for emoji in _built_in().filter(is_deleted=False).order_by("name"):
        small = _small(emoji)
        if small is not None:
            pictures[emoji.image.name] = base64.b64encode(small).decode("ascii")
    return json.dumps({"version": current, "pictures": pictures}).encode("ascii")


def _small(emoji: TeamEmojiMaster) -> bytes | None:
    """One picture made small, or None for one a client has to fetch by itself."""
    try:
        with emoji.image.open("rb") as file, Image.open(file, formats=_OPENED) as picture:
            if picture.width * picture.height > _MAX_PIXELS:
                return None
            still = picture.convert("RGBA")
        still.thumbnail((SIDE, SIDE))
        made = io.BytesIO()
        still.save(made, "WEBP", quality=_QUALITY)
        return made.getvalue()
    except Exception as e:  # noqa: BLE001 - one bad picture must not take the others with it
        # An `errno` other than "no such file" is the volume failing to read: nothing is kept of
        # a file made then, so it is made again.
        if isinstance(e, OSError) and e.errno and not isinstance(e, FileNotFoundError):
            raise
        logger.warning("emoji_pictures: emoji %s left out (%s)", emoji.emoji_id, type(e).__name__)
        return None


def _write(folder: str, path: str, data: bytes) -> None:
    """Put the file there in one step, and take away those of other versions."""
    os.makedirs(folder, exist_ok=True)
    partial = os.path.join(folder, f".{uuid.uuid4().hex}.part")
    try:
        with open(partial, "xb") as file:
            file.write(data)
        os.replace(partial, path)
    finally:
        if os.path.exists(partial):
            os.remove(partial)
    for old in os.listdir(folder):
        if old.endswith(".json") and old != os.path.basename(path):
            try:
                os.remove(os.path.join(folder, old))
            except FileNotFoundError:
                pass
