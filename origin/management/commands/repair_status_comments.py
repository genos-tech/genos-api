"""Rewrite stored status-change comments so their references read like new ones (MIP-3509).

A comment "Status: <old> → <new>: <reason>" was stored as one literal text piece. Since MIP-3506 the
references and web links in the reason are read when the comment is posted
(`task_status_reason.ReasonReferences`); this does the same for the comments stored before that, with
the writer's reading rights of today, and writes the same text to the comment's thread copy.

    python manage.py repair_status_comments                               # report only (the default)
    python manage.py repair_status_comments --apply --backup <new file>   # write
    python manage.py repair_status_comments --restore <file>              # put the old values back

It prints counts and ids, never text. The rows are written with a queryset `update()`: no signal, no
notification, no push. A comment keeps its `ts_updated_at` (the app reads a moved one as "edited") and
the thread copy its `edited_at`; the copy's `ts_updated_at` moves so an open app reads it again.
Because the comment's does not move, its search chunk is rebuilt only when the task is next indexed
for another reason.

`--apply` saves the old and new value of every row it will change to `--backup` (a new file, readable
by its owner only; it holds comment text) before it writes, in one transaction. A second `--apply`
finds nothing to write and leaves the file alone. `--restore` puts a row back only while it still
holds what the repair wrote, so a later edit or delete stays. On Railway a file written in the
container is gone at the next deploy or restart: copy the backup out right after `--apply`.

A reference the writer can no longer open keeps its label and loses its target, as the report says
per comment.
"""

from __future__ import annotations

import json
import os
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from origin.models.chat.unified_models import Message
from origin.models.task.task_models import TaskComments
from origin.services.task_status_reason import ReasonReferences
from origin.services.unified_writer import _body_text_from_body, task_comment_message_uuid

_PREFIX = r"^Status: [A-Za-z]+ → [A-Za-z]+: "
# The query the affected comments were counted with: raw link targets, bracket tokens, `#PRJ-1`.
_RAW = (
    r"\]\((task|display|milestone|project|note|chat|user|group|todo|https?|mailto):"
    r"|\[(task|note|milestone|project|chat|user|group):[^]\s]*[0-9][^]\s]*\]"
    r"|(^|[^A-Za-z0-9_#/&])#[A-Za-z][A-Za-z0-9_]*-[0-9]+"
)
_LEFT = (
    ("no_sender", "no sender"),
    ("no_task", "no task"),
    ("styled", "styled text"),
    ("same", "would read the same"),
)


class _References(ReasonReferences):
    """`ReasonReferences` that remembers whether a reference lost its target."""

    def __init__(self, **writer):
        super().__init__(**writer)
        self.dropped = False
        resolve = self._link  # asked only once no chip was made

        def noting(token):
            found = resolve(token)
            self.dropped = self.dropped or found is None
            return found

        self._link = noting


def _matched(**only):
    """The live comments whose one line is a status change with something raw in it."""
    rows = (
        TaskComments.objects.filter(
            is_deleted=False, comment_body__0__content__0__text__regex=_PREFIX
        )
        .filter(comment_body__0__content__0__text__regex=_RAW, **only)
        .select_related("task")
        .order_by("task_id", "comment_id")
    )
    return [c for c in rows if len(c.comment_body[0]["content"]) == 1]


def _with_content(body: list, content: list) -> list:
    """`body` with the first block's inline content replaced; everything else as it is."""
    return [{**body[0], "content": content}, *body[1:]]


def _first_content(body):
    try:
        return body[0]["content"]
    except (IndexError, KeyError, TypeError):
        return None


def _plan(comments):
    """(comment changes, thread copy changes, counts of what is left, pks of the comments where a
    reference loses its target). Reads only."""
    writers: dict[tuple, _References] = {}
    changes, left, dropped = [], {key: 0 for key, _ in _LEFT}, set()
    for comment in comments:
        node = comment.comment_body[0]["content"][0]
        if comment.sender_id is None:
            left["no_sender"] += 1
            continue
        if comment.task is None:
            left["no_task"] += 1
            continue
        if node.get("type") != "text" or node.get("styles"):
            left["styled"] += 1
            continue
        key = (comment.task.team_id, comment.sender_id)
        if key not in writers:
            writers[key] = _References(team_id=key[0], user_id=key[1])
        text = node["text"]
        prefix = re.match(_PREFIX, text)[0]
        rest = text[len(prefix) :]
        writers[key].dropped = False
        inline = writers[key].inline(rest)
        if inline == [{**node, "text": rest}]:
            left["same"] += 1
            continue
        content = [{**node, "text": prefix}, *inline]
        changes.append((comment, _with_content(comment.comment_body, content)))
        if writers[key].dropped:
            dropped.add(comment.pk)

    ids = {task_comment_message_uuid(c.task_id, c.comment_id): (c, new) for c, new in changes}
    mirrors = {m.id: m for m in Message.objects.filter(id__in=ids, deleted_at__isnull=True)}
    copies, left["no_copy"], left["other_copy"] = [], 0, 0
    for message_id, (comment, new) in ids.items():
        mirror = mirrors.get(message_id)
        if mirror is None:
            left["no_copy"] += 1
        elif _first_content(mirror.body) != _first_content(comment.comment_body):
            left["other_copy"] += 1
        else:
            copies.append((mirror, _with_content(mirror.body, new[0]["content"])))
    return changes, copies, left, dropped


def _save_backup(path: str, changes, copies) -> None:
    data = {
        "comments": [
            {
                "pk": c.pk,
                "task_id": c.task_id,
                "comment_id": c.comment_id,
                "old": c.comment_body,
                "new": new,
            }
            for c, new in changes
        ],
        "messages": [
            {"id": str(m.id), "old": m.body, "old_text": m.body_text, "new": new}
            for m, new in copies
        ],
    }
    try:
        # `O_EXCL`: an earlier run's backup is never written over.
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
    except OSError as exc:
        raise CommandError(f"Backup not saved, nothing written: {exc}") from exc


class Command(BaseCommand):
    help = "Report (and with --apply, rewrite) status comments that show raw link text and ids."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write. Needs --backup.")
        parser.add_argument("--backup", help="With --apply: a new file for the old values.")
        parser.add_argument("--restore", help="Put back the values saved in this backup file.")

    def handle(self, *args, **options):
        apply, backup, restore = options["apply"], options["backup"], options["restore"]
        if restore:
            if apply or backup:
                raise CommandError("--restore takes no other option.")
            return self._restore(restore)
        if apply != bool(backup):
            raise CommandError("--apply and --backup <path> go together.")

        write = self.stdout.write
        with transaction.atomic():
            comments = _matched()
            if apply:
                # Hold the rows from here to the commit, so the backup holds what is replaced.
                list(
                    TaskComments.objects.select_for_update().filter(pk__in=[c.pk for c in comments])
                )
                list(
                    Message.objects.select_for_update().filter(
                        id__in=[
                            task_comment_message_uuid(c.task_id, c.comment_id) for c in comments
                        ]
                    )
                )
                # As they are now that nobody else can change them, and no row beyond the locked.
                comments = _matched(pk__in=[c.pk for c in comments])
            changes, copies, left, dropped = _plan(comments)

            write(
                f"Comments matched: {len(comments)} on {len({c.task_id for c in comments})} task(s)"
            )
            write(
                f"  comments to rewrite: {len(changes)} on "
                f"{len({c.task_id for c, _ in changes})} task(s)"
            )
            write(f"  of those, a reference keeps its label only: {len(dropped)}")
            write(f"  thread copies to rewrite: {len(copies)}")
            write(f"  no thread copy to rewrite: {left['no_copy']}")
            write(f"  thread copy says something else: {left['other_copy']} (left as it is)")
            for key, label in _LEFT:
                write(f"  left, {label}: {left[key]}")
            for comment, _ in changes:
                note = " (label only)" if comment.pk in dropped else ""
                write(f"  task {comment.task_id} comment {comment.comment_id}{note}")

            if not apply:
                write("Report only. --apply --backup <new file> writes.")
                return
            if not changes:
                write("Nothing to write.")
                return

            _save_backup(backup, changes, copies)
            for comment, new in changes:
                TaskComments.objects.filter(pk=comment.pk).update(comment_body=new)
            now = timezone.now()
            for mirror, new in copies:
                Message.objects.filter(pk=mirror.pk).update(
                    body=new, body_text=_body_text_from_body(new), ts_updated_at=now
                )
        write(f"Written: {len(changes)} comment(s), {len(copies)} thread copies.")
        write(f"Old values saved to {backup}")

    def _restore(self, path: str) -> None:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            raise CommandError(f"Backup not read, nothing written: {exc}") from exc

        comments = messages = changed_since = 0
        with transaction.atomic():
            for row in data["comments"]:
                current = TaskComments.objects.select_for_update().filter(pk=row["pk"])
                body = current.values_list("comment_body", flat=True).first()
                if body == row["new"]:
                    comments += current.update(comment_body=row["old"])
                elif body != row["old"]:
                    changed_since += 1
            for row in data["messages"]:
                current = Message.objects.select_for_update().filter(
                    pk=row["id"], deleted_at__isnull=True
                )
                body = current.values_list("body", flat=True).first()
                if body == row["new"]:
                    messages += current.update(
                        body=row["old"], body_text=row["old_text"], ts_updated_at=timezone.now()
                    )
                elif body != row["old"]:
                    changed_since += 1
        self.stdout.write(f"Restored: comments put back: {comments}")
        self.stdout.write(f"  thread copies put back: {messages}")
        self.stdout.write(f"  left, changed since: {changed_since}")
