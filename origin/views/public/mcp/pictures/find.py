"""Which pictures a BlockNote body shows, as paths in our own media storage.

A person (or an AI app) can write any address into a body, so nothing here is a right to open
anything: `read.may_open` decides that. An address that is not our own media is only counted as
outside, and is never requested.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from django.conf import settings
from django.http.request import split_domain_port, validate_host

# The trees of `/media/` that hold what people put into text (`media_views._may_read_media`).
_TREES = ("tasks/", "task_attachments/", "notes/", "chats/")
# A `file` block is a picture when its address ends so (a pasted screenshot can be one).
_PICTURE_NAMES = (".png", ".jpg", ".jpeg", ".gif", ".webp")
_MAX_DEPTH = 20


@dataclass(frozen=True)
class Picture:
    path: str | None  # under MEDIA_ROOT; None when the address is not Genos's own
    name: str  # the caption or file name, as a person typed it


def media_path(url: str) -> str | None:
    """The MEDIA_ROOT path `url` names, or None when it is not one of our own media addresses."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("", "http", "https") or not parts.path.startswith(settings.MEDIA_URL):
        return None
    if parts.netloc and not _our_host(parts.netloc):
        return None
    # Normalized once, as `serve_media` does: this one value is judged and read.
    clean = posixpath.normpath(unquote(parts.path[len(settings.MEDIA_URL) :])).lstrip("/")
    if "\x00" in clean or not clean.startswith(_TREES):
        return None
    return clean


def _our_host(netloc: str) -> bool:
    domain = split_domain_port(netloc)[0]
    public = urlsplit(getattr(settings, "API_PUBLIC_BASE_URL", "") or "").netloc
    return bool(domain) and (
        domain == split_domain_port(public)[0] or validate_host(domain, settings.ALLOWED_HOSTS)
    )


def pictures_in(body: Any) -> list[Picture]:
    """The pictures of a body, in the order they stand in it."""
    found: list[Picture] = []
    _walk(body, found, 0)
    return found


def _walk(blocks: Any, found: list[Picture], depth: int) -> None:
    if isinstance(blocks, dict):
        # Some rows hold `{"blocks": [...]}` or one block.
        blocks = blocks.get("blocks") if "blocks" in blocks else [blocks]
    if not isinstance(blocks, list) or depth > _MAX_DEPTH:
        return
    for block in blocks:
        if not isinstance(block, dict):
            continue
        props = block.get("props") if isinstance(block.get("props"), dict) else {}
        url = props.get("url")
        kind = block.get("type")
        if isinstance(url, str) and url and kind in ("image", "file"):
            path = media_path(url)
            named = str(props.get("name") or "")
            if kind == "image" or any(
                s.lower().endswith(_PICTURE_NAMES) for s in (path or "", named)
            ):
                found.append(Picture(path, str(props.get("caption") or named)))
        _walk(block.get("children") or [], found, depth + 1)
