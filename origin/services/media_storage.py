"""The storage of user uploads: the media volume, on disk."""

from __future__ import annotations

import hashlib
import os

from django.core.files.storage import FileSystemStorage

# The directory under MEDIA_ROOT that holds the smaller copies of pictures (`small_pictures`).
# Defined here so that loading the storage, which any user of it does, loads nothing else.
SMALL_ROOT = "_small"


def partial_prefix(name: str) -> str:
    """How a copy of `name` that is still being written is called, so that deleting `name` finds it."""
    return f".{hashlib.sha256(name.encode()).hexdigest()[:32]}."


class MediaStorage(FileSystemStorage):
    """Deleting a file also deletes the smaller copies made of it (`small_pictures`, MIP-3613).

    Set as the default storage, so every delete of an upload goes through here.
    """

    def delete(self, name):
        # The copies first: if one cannot be removed, the original is still there to delete again.
        if name:
            self._delete_small_copies(name)
        super().delete(name)
        # And once more: a request may have written a copy while the original was still there.
        if name:
            self._delete_small_copies(name)

    def _delete_small_copies(self, name: str) -> None:
        try:
            widths = os.listdir(self.path(SMALL_ROOT))
        except FileNotFoundError:
            return
        prefix = partial_prefix(name)
        for width in widths:
            copy = self.path(f"{SMALL_ROOT}/{width}/{name}")
            folder = os.path.dirname(copy)
            try:
                partial = [entry for entry in os.listdir(folder) if entry.startswith(prefix)]
            except (FileNotFoundError, NotADirectoryError):
                continue
            for path in (copy, *(os.path.join(folder, entry) for entry in partial)):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
