"""Opening one stored picture for an AI app: may the caller see it, and a small copy of it.

The picture is always re-encoded, so what is sent is pixels: no metadata, and no bytes of the
uploaded file. Its size is bounded before it is decoded and again after.
"""

from __future__ import annotations

import io
import math

from django.core.files.storage import default_storage
from PIL import Image

from origin.models.chat.unified_models import Channel
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.task.task_models import TaskMaster
from origin.picture_decode import process
from origin.picture_decode.small import _TURNS, orientation_of
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.project_scope import open_from_here
from origin.views.common.media_views import _int_or_none, _may_read_media, _uuid_or_none
from origin.views.utils.image_sanitize import detect_format
from origin.views.utils.picture_parts import too_many
from origin.views.utils.scope_guards import shared_task_notes_q

MAX_SOURCE_BYTES = 25 * 1024 * 1024
MAX_SOURCE_PIXELS = 50_000_000
# WebP's decoder holds several pictures' worth of pixels (see `small_pictures`).
MAX_WEBP_PIXELS = 12_600_000
# What is sent: large enough to read the text of a screenshot, about 1,500 tokens each.
MAX_SIDE = 1568
MAX_AREA = 1_150_000
MAX_SENT_BYTES = 600_000
_TURN_WAIT_SECONDS = 5


class Unreadable(Exception):
    """This picture is not sent; the message says why, in words for the caller."""


def may_open(path: str, ctx: ToolContext) -> bool:
    """Both rules: the one `/media/` applies to this person, and the connection's own team (a
    person's other team is not in reach, wherever its file's address was pasted)."""
    return _in_reach(path, ctx) and _may_read_media(path, ctx.user_id)


def _in_reach(path: str, ctx: ToolContext) -> bool:
    segments = path.split("/")
    if len(segments) < 3:
        return False
    tree = segments[0]
    if tree in ("tasks", "task_attachments"):
        task_id = _int_or_none(segments[1])
        row = (
            task_id
            and TaskMaster.objects.filter(task_id=task_id)
            .values_list("team_id", "project_id")
            .first()
        )
        return bool(row) and open_from_here(ctx, *row)
    if tree == "chats":
        channel_id = _uuid_or_none(segments[1])
        row = channel_id and (
            Channel.objects.filter(id=channel_id).values_list("team_id", "project_id").first()
        )
        return bool(row) and open_from_here(ctx, *row)
    note_id = _int_or_none(segments[2])
    model = {"personal": PersonalNoteMaster, "task": TaskNoteMaster, "chat": ChatNoteMaster}.get(
        segments[1]
    )
    if tree != "notes" or note_id is None or model is None:
        return False
    if model.objects.filter(note_id=note_id, team_id=ctx.team_id).exists():
        return True
    shared = model is TaskNoteMaster and shared_task_notes_q(ctx.user_id, ctx.team_id)
    return bool(shared) and TaskNoteMaster.objects.filter(shared, note_id=note_id).exists()


def small_picture(path: str) -> tuple[bytes, str]:
    """The picture at `path` (already authorized), made small: its bytes and MIME type."""
    try:
        with default_storage.open(path, "rb") as file:
            data = file.read(MAX_SOURCE_BYTES + 1)
    except OSError:
        raise Unreadable("the file is no longer there") from None
    if len(data) > MAX_SOURCE_BYTES:
        raise Unreadable("the file is too large to open")
    fmt = "GIF" if data[:6] in (b"GIF87a", b"GIF89a") else detect_format(data[:256])
    if fmt not in ("PNG", "JPEG", "GIF", "WEBP"):
        raise Unreadable("not a PNG, JPEG, GIF or WebP picture")
    if too_many(data, fmt):
        raise Unreadable("the file has too many parts to open")
    try:
        with Image.open(io.BytesIO(data), formats=[fmt]) as im:
            pixels = im.width * im.height
            if pixels > (MAX_WEBP_PIXELS if fmt == "WEBP" else MAX_SOURCE_PIXELS):
                raise Unreadable("it has too many pixels to open")
            # One large picture is decoded at a time on the machine.
            with process.turn_for(pixels * (4 if fmt == "WEBP" else 1), _TURN_WAIT_SECONDS):
                return _shrunk(im, fmt)
    except Unreadable:
        raise
    except process.Busy:
        raise Unreadable("other pictures are being opened, ask again in a moment") from None
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - the picture's own data
        raise Unreadable("the file does not decode") from None


def _shrunk(im: Image.Image, fmt: str) -> tuple[bytes, str]:
    scale = min(1.0, MAX_SIDE / max(im.size), math.sqrt(MAX_AREA / (im.width * im.height)))
    size = (max(1, int(im.width * scale)), max(1, int(im.height * scale)))
    orientation = orientation_of(im, fmt)
    if fmt == "JPEG":
        # Decodes at a fraction of the size, which takes that much less memory.
        im.draft(im.mode, size)
    im.load()  # of a moving picture, the first frame
    picture = im
    if picture.mode not in ("RGB", "L"):
        # See-through parts on white, as a light screen shows them.
        if picture.has_transparency_data:
            picture = picture.convert("RGBA")
            white = Image.new("RGBA", picture.size, (255, 255, 255, 255))
            picture = Image.alpha_composite(white, picture)
        picture = picture.convert("RGB")
    if picture.size != size:
        picture = picture.resize(size, Image.Resampling.LANCZOS)
    if orientation in _TURNS:
        picture = picture.transpose(_TURNS[orientation])
    # The encoders write back what `info` holds (EXIF, XMP, text), so nothing is left in it.
    picture.info = {}
    # PNG keeps the text of a screenshot sharp; a photo is far smaller as JPEG.
    if fmt != "JPEG":
        out = _encoded(picture, "PNG")
        if len(out) <= MAX_SENT_BYTES:
            return out, "image/png"
    out = _encoded(picture, "JPEG", quality=85)
    while len(out) > MAX_SENT_BYTES and min(picture.size) > 16:
        picture = picture.resize(
            (picture.width * 3 // 4, picture.height * 3 // 4), Image.Resampling.LANCZOS
        )
        out = _encoded(picture, "JPEG", quality=80)
    return out, "image/jpeg"


def _encoded(picture: Image.Image, fmt: str, **options) -> bytes:
    out = io.BytesIO()
    picture.save(out, fmt, optimize=True, **options)
    return out.getvalue()
