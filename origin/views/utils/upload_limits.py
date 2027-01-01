"""Per-tier upload limits: the size of one file, and all of a person's files together.

One helper shared by every attachment endpoint (chat message, channel
inline editor, task attachments/body images, note attachments). The
user's tier sets `upload_max_mb` in SEARCH_ENGINE["TIER_QUOTAS"];
while that's `None` (unlimited / shipped-dark), each endpoint falls
back to its own historical cap — the chat surfaces keep their flat
25 MiB, everything else gets the absolute ceiling below (those
endpoints previously had NO size check at all, so the ceiling is a
strict safety improvement, not a behavior change).

Response: HTTP 413 with the same `limit_reached` payload the quota
429s use, so the frontend can treat both as "plan limit hit".
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.response import Response

from origin.search_engine.quota import get_upload_max_bytes, get_upload_total_bytes
from origin.services import media_disk, stored_files

# The edge in front of the api (Cloudflare, free plan) refuses a request body
# over 100 MB with its own error page, before the app sees it. Read as decimal
# megabytes, the smaller of the two readings.
EDGE_REQUEST_LIMIT_BYTES = 100_000_000

# Absolute per-file ceiling: applied when neither the tier nor the endpoint
# supplies a limit, and the cap on any tier value. It stays far enough under
# the edge limit for the multipart overhead of one file and its form fields,
# so a too-large file gets the app's own answer.
ABSOLUTE_MAX_UPLOAD_BYTES = 95 * 1024 * 1024  # 95 MiB


def check_upload_size(user, file, *, fallback_bytes: int | None = None) -> Response | None:
    """Return a 413 Response when `file` exceeds the user's per-file
    limit, else None.

    Limit resolution: tier `upload_max_mb` → `fallback_bytes` (the
    endpoint's historical cap) → `ABSOLUTE_MAX_UPLOAD_BYTES`, which also caps
    the tier value.
    `get_upload_max_bytes` fails open (returns None on infra errors),
    so an outage degrades to the fallback, never to a block.
    """
    limit = get_upload_max_bytes(user.id)
    if limit is None:
        limit = fallback_bytes if fallback_bytes is not None else ABSOLUTE_MAX_UPLOAD_BYTES
    # A `TIER_QUOTAS_JSON` override cannot promise more than the edge accepts.
    limit = min(limit, ABSOLUTE_MAX_UPLOAD_BYTES)
    if file.size <= limit:
        return None
    limit_mb = limit // (1024 * 1024)
    return Response(
        {
            "error": (
                f"File exceeds the {limit_mb} MB per-file limit for your plan. "
                "Upgrade your plan to upload larger files."
            ),
            "limit_reached": True,
            "category": "upload_size",
            "limit_mb": limit_mb,
        },
        status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    )


# The answer when the disk itself has no room, whoever asks. Not a plan limit: no `limit_reached`.
_DISK_FULL = {
    "error": (
        "Genos can't take new files right now because its storage is full. "
        "Nothing was lost. Try again later."
    ),
    "code": "storage_full",
}


def _size_label(size: int) -> str:
    """As the plans page writes it: "500 MB", "5 GB". Rounded down, so that "used" never reads as
    more than there is."""
    mb = size // (1024 * 1024)
    if mb < 1024:
        return f"{mb} MB"
    return f"{mb * 10 // 1024 / 10:g} GB"


def check_upload_room(user, file) -> Response | None:
    """Return the refusal when there is no room for `file`, else None (MIP-4075).

    For a file that will be KEPT; one that is only read (an import) asks `check_upload_size` alone.
    First the person's own total by plan, a 413 in the shape of `check_upload_size` with
    `category: "upload_storage"`; then the disk as a whole, a 507. Files that exist are never
    touched: a person over the limit, after a downgrade say, only cannot add.

    Two uploads at the same moment can both pass and end a file over the limit. Accepted, as for
    every quota here: the next one is refused.
    """
    size = int(getattr(file, "size", 0) or 0)
    limit = get_upload_total_bytes(user.id)
    if limit is not None:
        used, deleted = stored_files.used_and_lately_deleted(user.id)
        over = used + size > limit
        if over or used + deleted + size > limit * stored_files.RELEASED_FACTOR:
            if over:
                error = (
                    f"This file doesn't fit: you have used {_size_label(used)} of the "
                    f"{_size_label(limit)} of file storage in your plan. "
                    "Delete files you no longer need, or upgrade your plan."
                )
            else:
                error = (
                    "You have uploaded and deleted many files in the last "
                    f"{stored_files.RELEASED_WINDOW.days} days, and they still take up storage. "
                    "Try again in a few days, or upgrade your plan."
                )
            return Response(
                {
                    "error": error,
                    "limit_reached": True,
                    "category": "upload_storage" if over else "upload_storage_deleted",
                    "used_bytes": used,
                    "limit_bytes": limit,
                },
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
    if media_disk.refuses(size):
        return Response(_DISK_FULL, status=status.HTTP_507_INSUFFICIENT_STORAGE)
    return None
