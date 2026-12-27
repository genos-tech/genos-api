"""Record the uploads that were stored before `StoredFile` existed (MIP-4075).

A new upload is recorded when it is stored. This looks at what is on the media volume and adds a row
for each older file, with its size and, where that can be told, the person who uploaded it. Until it
has run, an older file counts for nobody.

    python manage.py backfill_stored_files                # DRY RUN (default): counts and bytes
    python manage.py backfill_stored_files --apply --yes  # write

DRY RUN IS THE DEFAULT. It prints counts and byte totals only, never a name, path or id. A file that
has a row is left alone, so a second run adds nothing. Nothing is deleted. Run it where the media
volume is mounted. PRODUCTION: only with the owner's go.

Who uploaded a file:
  * files with a row of their own: the row's uploader (`_OWNERS`); a file of a task: who added it, from
    the task's history; the picture of a team, project or chat: its owner;
  * a picture pasted into a chat (no row): the sender of the first message that shows it, or that
    showed it before it was deleted. Such a picture is recorded as already released;
  * a file of a deleted chat is recorded as already released too;
  * otherwise nobody: the file is recorded, and counts in no person's total.
"""

from __future__ import annotations

from datetime import datetime

from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q, TextField
from django.db.models.functions import Cast
from django.utils import timezone

from origin.models.chat.unified_models import (
    Channel,
    Message,
    MessageAttachment,
    MessageMovedAway,
)
from origin.models.common.stored_file_models import StoredFile
from origin.models.common.team_emoji_models import TeamEmojiMaster
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.services.deleted_message_files import inline_paths
from origin.services.storage_usage import KINDS, _with_file

CHUNK = 1000

# Which column of each upload kind names the uploader. A task's file has none (`_task_file_owners`).
_OWNERS = {
    "task_attachment": None,
    "task_body_attachment": "uploader_id",
    "task_note_attachment": "uploader_id",
    "chat_note_attachment": "uploader_id",
    "personal_note_attachment": "uploader_id",
    "message_attachment": "uploader_id",
    "team_emoji": "created_by_id",
    "team_avatar": "owner_id",
    "project_avatar": "owner_id",
    "channel_avatar": "owner_id",
    "user_avatar": "id",
}

PASTED = "chat_picture"


def _task_file_owners() -> dict[tuple[int, int], object]:
    added = TaskActivity.objects.filter(
        action_type=TaskActivityActionType.ATTACHMENT_ADDED, actor__isnull=False
    )
    return {
        (task_id, metadata.get("attachmentId")): actor
        for task_id, metadata, actor in added.values_list("task_id", "metadata", "actor_id")
        if isinstance(metadata, dict)
    }


def _rows_of(kind):
    """`(path, owner id, when it was deleted)` of every file of one upload kind."""
    # Every row, also what only its sender sees: the file is on the disk.
    rows = _with_file(kind).order_by("pk")
    if kind.label == "task_attachment":
        owners = _task_file_owners()
        for path, task_id, number in rows.values_list(
            kind.file_attname, "task_id", "attachment_id"
        ).iterator(chunk_size=CHUNK):
            yield path, owners.get((task_id, number)), None
        return
    owner = _OWNERS[kind.label]
    deleted = None
    if kind.model is MessageAttachment:
        deleted = "message__deleted_at"
    elif kind.model is TeamEmojiMaster:
        rows, deleted = rows.filter(team__isnull=False), "ts_updated_at"
    columns = [kind.file_attname, owner, *([deleted] if deleted else [])]
    if kind.model is TeamEmojiMaster:
        columns.append("is_deleted")
    for path, owner_id, *rest in rows.values_list(*columns).iterator(chunk_size=CHUNK):
        if kind.model is TeamEmojiMaster:
            when, is_deleted = rest
            yield path, owner_id, when if is_deleted else None
        else:
            yield path, owner_id, rest[0] if rest else None


def _senders_of_pasted() -> dict[str, tuple[object, datetime | None]]:
    """`{path: (sender, when deleted)}` of the pictures pasted into chats. A live message wins over
    a deleted one, and the oldest message over a later one that shows the same picture."""
    found: dict[str, tuple[object, datetime | None]] = {}
    live = (
        Message.all_rows.filter(deleted_at__isnull=True, sender__isnull=False)
        .annotate(body_json=Cast("body", TextField()), kept_json=Cast("undelivered", TextField()))
        .filter(Q(body_json__contains="inline") | Q(kept_json__contains="inline"))
        .order_by("ts_sent_at", "pk")
    )
    for sender, body, kept in live.values_list("sender_id", "body", "undelivered").iterator(
        chunk_size=CHUNK
    ):
        for _, path in inline_paths([body, kept]):
            found.setdefault(path, (sender, None))
    remembered = MessageMovedAway.objects.exclude(inline_files=[]).values_list(
        "message_id", "inline_files"
    )
    for ids, files in _chunks(remembered):
        messages = Message.all_rows.filter(
            pk__in=ids, sender__isnull=False, deleted_at__isnull=False
        )
        senders = {
            pk: (who, when)
            for pk, who, when in messages.values_list("pk", "sender_id", "deleted_at")
        }
        for message_id, paths in zip(ids, files, strict=True):
            if message_id in senders:
                for path in paths:
                    found.setdefault(path, senders[message_id])
    return found


def _chunks(rows):
    ids, files = [], []
    for message_id, paths in rows.iterator(chunk_size=CHUNK):
        ids.append(message_id)
        files.append(paths)
        if len(ids) >= CHUNK:
            yield ids, files
            ids, files = [], []
    if ids:
        yield ids, files


def _pasted():
    """The same three of every picture pasted into a chat, from the folders on the disk."""
    senders = _senders_of_pasted()
    try:
        chats, _ = default_storage.listdir("chats")
    except FileNotFoundError:
        return
    for chat in chats:
        try:
            _, names = default_storage.listdir(f"chats/{chat}/inline")
        except (FileNotFoundError, NotADirectoryError):
            continue
        for name in names:
            path = f"chats/{chat}/inline/{name}"
            yield path, *senders.get(path, (None, None))


class Command(BaseCommand):
    help = "Record older uploads with their size and uploader (dry run unless --apply --yes)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the rows.")
        parser.add_argument("--yes", action="store_true", help="Confirm --apply.")

    def handle(self, *args, apply, yes, **options):
        if apply and not yes:
            raise CommandError("--apply writes to the database: add --yes.")
        self.stdout.write("APPLY" if apply else "DRY RUN (nothing is written; add --apply --yes)")
        self.apply = apply
        live = Channel.objects.filter(is_deleted=False).values_list("pk", flat=True)
        self.live_chats = {str(pk) for pk in live.iterator(chunk_size=CHUNK)}
        self.totals = dict.fromkeys(("new", "bytes", "nobody", "released", "missing"), 0)
        for kind in KINDS:
            self._one_kind(kind.label, _rows_of(kind))
        self._one_kind(PASTED, _pasted())
        self.stdout.write("TOTAL: " + self._line(self.totals))

    def _line(self, counts) -> str:
        verb = "recorded" if self.apply else "would be recorded"
        return (
            f"{counts['new']} {verb}, {counts['bytes']} bytes, {counts['nobody']} of them with no "
            f"known uploader, {counts['released']} of something deleted, {counts['missing']} missing"
        )

    def _one_kind(self, label, files):
        counts = dict.fromkeys(self.totals, 0)
        batch = []
        for file in files:
            batch.append(file)
            if len(batch) >= CHUNK:
                self._batch(batch, counts)
                batch = []
        self._batch(batch, counts)
        if any(counts.values()):
            self.stdout.write(f"{label}: {self._line(counts)}")
        for key, value in counts.items():
            self.totals[key] += value

    def _of_a_deleted_chat(self, path) -> bool:
        folder, _, rest = path.partition("/")
        return folder == "chats" and rest.partition("/")[0] not in self.live_chats

    def _batch(self, files, counts):
        known = set(
            StoredFile.objects.filter(path__in=[path for path, *_ in files]).values_list(
                "path", flat=True
            )
        )
        rows = []
        for path, owner_id, released_at in files:
            if path in known:
                continue
            known.add(path)
            try:
                size = default_storage.size(path)
                stored_at = default_storage.get_modified_time(path)
            except (OSError, SuspiciousFileOperation):
                counts["missing"] += 1
                continue
            if released_at is None and self._of_a_deleted_chat(path):
                released_at = timezone.now()
            counts["new"] += 1
            counts["bytes"] += size
            counts["nobody"] += owner_id is None
            counts["released"] += released_at is not None
            rows.append(
                StoredFile(
                    path=path,
                    owner_id=owner_id,
                    size_bytes=size,
                    created_at=stored_at,
                    released_at=released_at,
                )
            )
        if self.apply:
            # A file stored or recorded meanwhile keeps the row it got.
            StoredFile.objects.bulk_create(rows, ignore_conflicts=True)
