"""How much one person has uploaded, and what makes that number go up and down (MIP-4075).

`StoredFile` has a row for every uploaded file on the media volume. The storage writes and removes
the rows (`media_storage`), so every way to upload and every way to delete is covered:

  * the upload gate marks the file with the person (`mark_owner`), and saving it records them.
    A file saved without a mark (demo content, built-in emoji) counts for nobody;
  * a file removed from the disk loses its row;
  * a file that stays on the disk after its owner deleted what it belonged to (a chat message, an
    emoji), or after its whole chat was deleted, is `release`d: it leaves their total at once.

A released file still takes room, so uploading and deleting in a loop would fill the disk with the
total never moving. `upload_limits.check_upload_room` therefore also holds what a person has, plus
what they both uploaded and deleted in the last `RELEASED_WINDOW` and is still on the disk, to twice
their limit. Older files are left out: a person who moved to a smaller plan and made room can upload.

What does not count: the smaller copies the server makes of pictures, and files that are only read
and not kept (an import). HTML notes have a storage limit of their own (`html_note_limits`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import timedelta

from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apis.request_id import describe_exception

logger = logging.getLogger(__name__)

RELEASED_WINDOW = timedelta(days=30)
#: What a person holds plus what they lately uploaded and deleted may be this many times their limit.
RELEASED_FACTOR = 2

_OWNER_ATTRIBUTE = "_genos_uploaded_by"


def _rows():
    # Imported here: the storage is loaded before the models are.
    from origin.models.common.stored_file_models import StoredFile  # noqa: PLC0415

    return StoredFile.objects


def mark_owner(file, user) -> None:
    """Say who uploads `file`; saving it to the storage records it."""
    setattr(file, _OWNER_ATTRIBUTE, user.pk)


def record(path: str, content) -> None:
    """`content` was stored at `path`. Never raises: the file is stored, and the upload goes on."""
    try:
        size = int(getattr(content, "size", 0) or 0)
        model = _rows().model
        row = model(path=path, owner_id=getattr(content, _OWNER_ATTRIBUTE, None), size_bytes=size)
        # A savepoint, so that a failure cannot break the caller's transaction. An older row for
        # the same path is of a file that is no longer there.
        with transaction.atomic():
            _rows().bulk_create(
                [row],
                update_conflicts=True,
                unique_fields=["path"],
                update_fields=["owner", "size_bytes", "created_at", "released_at"],
            )
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning("stored_files: a file was not recorded: %s", describe_exception(exc))


def forget(path: str) -> None:
    """The file at `path` is gone from the storage. Never raises."""
    try:
        with transaction.atomic():
            _rows().filter(path=path).delete()
    except Exception as exc:  # noqa: BLE001 - the file is gone either way
        logger.warning("stored_files: a file was not forgotten: %s", describe_exception(exc))


def held_by(owner_id, paths: Iterable[str]) -> list[str]:
    """Those of `paths` that count in `owner_id`'s total."""
    rows = _rows().filter(path__in=list(paths), owner_id=owner_id, released_at__isnull=True)
    return list(rows.values_list("path", flat=True))


def release(paths: Iterable[str], owner_id) -> None:
    """`owner_id` deleted what these files belonged to; the files stay on the disk. Only the
    person's own files: a picture of somebody else that they had shown stays with its owner."""
    paths = [path for path in paths if path]
    if paths and owner_id:
        _rows().filter(path__in=paths, owner_id=owner_id, released_at__isnull=True).update(
            released_at=timezone.now()
        )


def release_chats(chat_ids: Iterable) -> None:
    """These chats are deleted: nobody can open their files, or delete the messages that hold them.
    Whoever uploaded them, they no longer count."""
    for chat_id in chat_ids:
        _rows().filter(
            path__startswith=f"chats/{chat_id}/", owner__isnull=False, released_at__isnull=True
        ).update(released_at=timezone.now())


def remove_replaced(path: str) -> None:
    """Remove the avatar that a new one took the place of, once the new one is saved: nothing shows
    it any more. Best effort: the new avatar is in place either way."""
    if not path:
        return
    try:
        default_storage.delete(path)
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning(
            "stored_files: a replaced avatar was not removed: %s", describe_exception(exc)
        )


def used_bytes(user_id) -> int:
    """What the person's files take: the number they see, and that their plan limits."""
    held = _rows().filter(owner_id=user_id, released_at__isnull=True)
    return held.aggregate(total=Sum("size_bytes"))["total"] or 0


def used_and_lately_deleted(user_id) -> tuple[int, int]:
    """`used_bytes`, and what the person uploaded and deleted again in the last `RELEASED_WINDOW`
    that still takes room on the disk."""
    since = timezone.now() - RELEASED_WINDOW
    totals = (
        _rows()
        .filter(owner_id=user_id)
        .aggregate(
            used=Sum("size_bytes", filter=Q(released_at__isnull=True)),
            deleted=Sum("size_bytes", filter=Q(released_at__gte=since, created_at__gte=since)),
        )
    )
    return totals["used"] or 0, totals["deleted"] or 0
