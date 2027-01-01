"""The pictures typed into a new milestone's description move to the milestone (MIP-4161).

The web's create form saves an empty task when it opens, and a picture put into the description is
stored under that task (`tasks/<task id>/…`), so it is read by whoever can read that task. A
milestone made from the form keeps the text, not the task. The files the text names go to the
milestone's own task: the file, its row and the address in the text. Who can see the milestone can
then see them, wherever the milestone moves.
"""

import logging
from pathlib import PurePosixPath

from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone

from origin.models.task.task_models import TaskBodyAttachmentFact, TaskMaster
from origin.services.stored_files import mark_owner

logger = logging.getLogger(__name__)


def _strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def _replaced(node, moves):
    if isinstance(node, str):
        for old, new in moves:
            node = node.replace(old, new)
        return node
    if isinstance(node, dict):
        return {key: _replaced(value, moves) for key, value in node.items()}
    if isinstance(node, list):
        return [_replaced(value, moves) for value in node]
    return node


def move_to_milestone(draft_task_id, milestone) -> None:
    """Move the files `milestone.description` names from the draft to the milestone's task.

    The caller owns the transaction, and has checked that the draft is the person's own. A file
    that cannot be read is left where it is: the milestone is not refused for a picture."""
    text = list(_strings(milestone.description))
    moves = []
    facts = TaskBodyAttachmentFact.objects.filter(task_id=draft_task_id).select_related("uploader")
    for fact in facts:
        old = fact.body_attachment_url.name
        # The address as the editor got it from the upload, quoted by the storage.
        old_url = default_storage.url(old)
        if not any(old_url in part for part in text):
            continue
        try:
            with default_storage.open(old) as source:
                # Still their file: it stays in their storage total.
                if fact.uploader:
                    mark_owner(source, fact.uploader)
                new = default_storage.save(
                    f"tasks/{milestone.task_id}/{PurePosixPath(old).name}", source
                )
        except OSError:
            logger.warning("draft picture not moved: task=%s", draft_task_id, exc_info=True)
            continue
        fact.task_id = milestone.task_id
        fact.body_attachment_url = new
        fact.save(update_fields=["task", "body_attachment_url", "ts_updated_at"])
        moves.append((old_url, default_storage.url(new)))
        # Only once the move holds: a rolled-back create keeps the draft's file.
        transaction.on_commit(lambda name=old: default_storage.delete(name), robust=True)
    if not moves:
        return
    milestone.description = _replaced(milestone.description, moves)
    milestone.save(update_fields=["description", "ts_updated_at"])
    milestone.task.content = milestone.description
    # Not `save`: a moved address is not an edit of the description, and must not be listed as one.
    TaskMaster.objects.filter(pk=milestone.task_id).update(
        content=milestone.description, ts_updated_at=timezone.now()
    )
