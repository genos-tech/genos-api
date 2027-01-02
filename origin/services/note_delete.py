"""Deleting notes and note folders: the pages' rules and the agent's (MIP-883).

Everything here is a HARD delete. A note goes with its permission rows, its version
history and its search chunks; there is no trash and no undo. A folder goes with
every folder below it and every note filed in any of them, and each such note's own
`parent_note_id` chain.

The three note tables share one shape, so one function deletes any of them. The two
folder spaces differ, and so do their rules, kept as the pages have them:

* **My Notes** (`delete_personal_folder`): the owner deletes the whole subtree. The
  page's confirm dialog is the only gate, and it removes notes that were shared with
  other people, too.
* **Team Notes** (`delete_team_folder`): only a folder's Owner, and it REFUSES (409,
  with counts) while anyone else's note or folder is inside, so one person can't
  destroy a colleague's work.

A note with sub-notes is refused (409, MIP-4207): they would keep a parent that does not exist.
A delete that must not be held back by them (a reported note, a skill, the test team reset) moves
them up into its place instead. A bulk delete (a folder, an account erasure) moves the sub-notes it
does not take, another person's, up past the notes that go (`move_survivors_up`, MIP-4225).

Each caller keeps its own authentication and its own extra refusals; a `DeleteRefused`
carries the message and status the page answers with.
"""

from __future__ import annotations

import logging

from django.core.files.storage import default_storage
from django.db import transaction

from origin.models.chat.unified_models import Activity
from origin.models.note.chat_note_models import ChatNoteAttachmentFact, ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.favorite_note_models import NoteFavoriteMaster
from origin.models.note.personal_note_models import (
    PersonalNoteAttachmentFact,
    PersonalNoteFolder,
    PersonalNoteMaster,
)
from origin.models.note.recent_note_models import NoteRecentMaster
from origin.models.note.task_note_models import TaskNoteAttachmentFact, TaskNoteMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.models.task.task_ai_ask_models import TaskAiAsk
from origin.search_engine.chunkers.note_chunker import refresh_personal_notes
from origin.search_engine.llm import spend
from origin.search_engine.purge import purge_note, purge_note_folders
from origin.services import collab_push
from origin.services.note_satellites import batched_note_cleanup
from origin.views.utils.note_acl_resync import (
    collect_folder_subtree_ids,
    collect_note_ids_in_folders,
    collect_note_subtree_ids,
    purge_notes_from_index,
)
from origin.views.utils.note_folder_role import get_folder_role
from origin.views.utils.note_role import (
    NOTE_TYPE_CHAT,
    NOTE_TYPE_PERSONAL,
    NOTE_TYPE_TASK,
    ROLE_OWNER,
    delete_note_permissions,
)
from origin.views.utils.note_version import delete_note_versions

logger = logging.getLogger(__name__)

# family label -> (table, the NOTE_TYPE_* the permission and version tables use)
FAMILIES = {
    "personal": (PersonalNoteMaster, NOTE_TYPE_PERSONAL),
    "task": (TaskNoteMaster, NOTE_TYPE_TASK),
    "chat": (ChatNoteMaster, NOTE_TYPE_CHAT),
}


# the `NOTE_TYPE_*` -> the table of that family's uploaded files (`api/v2/note/<family>/attachment/`)
ATTACHMENT_MODELS = {
    NOTE_TYPE_PERSONAL: PersonalNoteAttachmentFact,
    NOTE_TYPE_TASK: TaskNoteAttachmentFact,
    NOTE_TYPE_CHAT: ChatNoteAttachmentFact,
}


class DeleteRefused(Exception):
    """A delete the rules do not allow. `status` is the HTTP code the page answers
    with; `extra` is whatever else that answer carries (the team folder's counts)."""

    def __init__(self, message: str, status: int = 400, extra: dict | None = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra or {}


_FORGET_BATCH = 500


def forget_deleted_notes(code: int, note_ids) -> None:
    """Drop what other people still hold about notes that are gone (MIP-1489, MIP-1514): their
    "recently opened" and favorite rows, and the @mention / comment `Activity` rows the notes
    wrote for them (surface types 6/7/8, `meta.noteId`), which a full resync of the feed would
    otherwise bring back, pointing at a note that no longer exists. `code` is the `NOTE_TYPE_*`
    of the family.

    EVERY path that removes note rows calls this with the ids it removed: the page and agent
    deletes here, a project or a task delete (the notes cascade), the account erasure and the
    demo team's cleanup. A path that deletes note rows and does not is the bug. The same paths
    call `forget_note_attachments` (MIP-1720), but BEFORE the delete."""
    ids = sorted({int(n) for n in note_ids})
    for start in range(0, len(ids), _FORGET_BATCH):
        _forget_batch(code, ids[start : start + _FORGET_BATCH])
    # The collaborative document is the last copy of the text once the row is gone (MIP-1937).
    label = next(name for name, (_model, c) in FAMILIES.items() if c == code)
    collab_push.forget_documents_after_commit(
        collab_push.note_document_name(label, note_id) for note_id in ids
    )


def forget_note_attachments(code: int, note_ids) -> int:
    """Delete the uploaded files of notes that are about to be deleted (MIP-1720): the rows now,
    in the caller's transaction, and the files in storage AFTER it commits. Returns the number of
    rows removed. `code` is the `NOTE_TYPE_*` of the family.

    Call it BEFORE the note rows go, never after: an attachment points at its note with a
    `SET_NULL` foreign key, so once the note is deleted the row has `note = NULL` and nothing can
    find it, or the file it names, again (no route lists attachments, and the media route
    authorizes a path by its note). Everything else in this module is called after the delete;
    this is the one that must come first. EVERY path that removes note rows calls it, from the
    same places as `forget_deleted_notes`.

    The files go after the commit, like a chat's (`channel_delete._forget`): a file delete cannot
    be rolled back, so a delete that fails must not have touched storage. It is best-effort; a
    file that cannot be removed is logged (by family, never by name: the name is the uploader's
    text) and the row is already gone, which is what `purge_detached_note_attachments` is for."""
    model = ATTACHMENT_MODELS[code]
    ids = sorted({int(n) for n in note_ids})
    files: list[str] = []
    removed = 0
    for start in range(0, len(ids), _FORGET_BATCH):
        rows = list(
            model.objects.filter(note_id__in=ids[start : start + _FORGET_BATCH]).values_list(
                "pk", "note_attachment_url"
            )
        )
        # By primary key: a row uploaded between the read and the delete is not deleted
        # without its file being known.
        removed += model.objects.filter(pk__in=[pk for pk, _ in rows]).delete()[0]
        files.extend(name for _pk, name in rows if name)
    if files:
        label = next(label for label, (_model, c) in FAMILIES.items() if c == code)
        transaction.on_commit(lambda: remove_stored_files(files, family=label), robust=True)
    return removed


def remove_stored_files(names, *, family) -> int:
    """Delete these stored files, best-effort. Returns how many could not be deleted."""
    failed = 0
    for name in names:
        try:
            default_storage.delete(name)
        except Exception:  # noqa: BLE001 - a missing or unreachable file must not undo a delete
            failed += 1
            logger.warning(
                "could not remove an attachment file of a deleted note (family %s)", family
            )
    return failed


def _forget_batch(code: int, ids: list[int]) -> None:
    from origin.services.v3_activity import (
        SURFACE_CHAT_NOTE,
        SURFACE_PERSONAL_NOTE,
        SURFACE_TASK_NOTE,
    )

    # An ask keeps its own copy of the words typed in a comment (MIP-4343).
    TaskAiAsk.objects.filter(surface="note", note_type=code, note_id__in=ids).delete()
    NoteRecentMaster.objects.filter(note_type=code, note_id__in=ids).delete()
    NoteFavoriteMaster.objects.filter(note_type=code, note_id__in=ids).delete()
    surface = {
        NOTE_TYPE_PERSONAL: SURFACE_PERSONAL_NOTE,
        NOTE_TYPE_TASK: SURFACE_TASK_NOTE,
        NOTE_TYPE_CHAT: SURFACE_CHAT_NOTE,
    }[code]
    # The id is routing data the client wrote: a number, or the same number as text.
    Activity.objects.filter(
        surface_type=surface, meta__noteId__in=ids + [str(n) for n in ids]
    ).delete()


def delete_note(
    *,
    team_id,
    family: str,
    note_id,
    skill_body: bool = False,
    index_after_commit: bool = False,
    move_sub_notes_up: bool = False,
) -> None:
    """Hard-delete one note of `family` ("personal", "task" or "chat").

    The body of a Genos Skill is not deletable as a note (MIP-2043): the skill row points at it, and
    a co-editor holds an Editor role on it. Only the skills service, deleting the skill with it,
    passes `skill_body=True`.

    `index_after_commit` is for a caller that has a transaction open around this: the search index
    is then changed once that has committed.

    A note with sub-notes is refused, unless `move_sub_notes_up`: they then take its place, under
    its parent or, for a top note, in its folder. A skill's body always does that, as nothing could
    delete the note once the skill is gone."""
    model, code = FAMILIES[family]
    if family == "personal" and not skill_body:
        from origin.models.skills.skill_models import Skill  # noqa: PLC0415

        if Skill.objects.filter(note_id=note_id).exists():
            raise DeleteRefused("This note is the text of a skill: delete the skill instead.", 409)
    with transaction.atomic():
        try:
            note = model.objects.get(team=team_id, note_id=note_id)
        except model.DoesNotExist:
            raise DeleteRefused("Note not found.", 404)
        children = child_note_count(team_id=team_id, family=family, note_id=note_id)
        if children and not (move_sub_notes_up or skill_body):
            raise DeleteRefused(
                "Delete the sub-pages first.",
                409,
                {"code": "has_children", "children": children},
            )
        forget_note_attachments(code, [note_id])
        # Sub-notes that move up are indexed again: their place, and so their readers, can change.
        below = (
            collect_note_subtree_ids(note.note_id, team_id) - {note.note_id}
            if family == "personal"
            else set()
        )
        if children:
            _move_sub_notes_up(model, note, team_id)
        note.delete()
        delete_note_permissions(code, note_id)
        delete_note_versions(code, note_id)
        forget_deleted_notes(code, [note_id])

    # Best-effort, after the commit: chunkers never revisit deleted rows, and the
    # orphan sweep in the reindex cron retries if this fails.
    def forget_in_the_index() -> None:
        for gone in (note_id, *sorted(below)):
            purge_note(family, gone)
        if below:
            # Their authors still find them: put them back with the narrower access.
            with spend.spend_context(surface="index"), spend.spend_purpose("index"):
                refresh_personal_notes(below)

    if index_after_commit:
        transaction.on_commit(forget_in_the_index, robust=True)
    else:
        forget_in_the_index()


def _move_sub_notes_up(model, note, team_id) -> None:
    """Hang the sub-notes of a note that is about to go where that note hangs."""
    sub_notes = model.objects.filter(team=team_id, parent_note_id=note.note_id)
    folder_id = getattr(note, "folder_id", None)
    if note.parent_note_id is None and folder_id is not None:
        folder = PersonalNoteFolder.objects.filter(folder_id=folder_id, team=team_id).first()
        # A top note's folder passes to them where they are listed in it: a Team Notes folder
        # (so they keep its readers), or a My Notes folder that is their author's own.
        if folder is not None and folder.scope == PersonalNoteFolder.SCOPE_TEAM:
            sub_notes.update(parent_note_id=None, folder_id=folder_id)
            return
        if folder is not None and folder.scope == PersonalNoteFolder.SCOPE_PERSONAL:
            sub_notes.filter(owner=folder.owner_id).update(parent_note_id=None, folder_id=folder_id)
    sub_notes.update(parent_note_id=note.parent_note_id)


def child_note_count(*, team_id, family: str, note_id) -> int:
    """How many notes hang directly off this one (`parent_note_id`)."""
    model, _code = FAMILIES[family]
    return model.objects.filter(team=team_id, parent_note_id=note_id).count()


def _personal_subtree(folder: PersonalNoteFolder, team_id, owner_id) -> tuple[set, set]:
    """The folder, every My Notes folder below it, and the owner's notes filed in any
    of them with their child chains. Owner-filtered: a My Notes tree is one person's."""
    folder_ids = {folder.folder_id}
    frontier = [folder.folder_id]
    while frontier:
        child_ids = list(
            PersonalNoteFolder.objects.filter(
                team=team_id,
                owner=owner_id,
                scope=PersonalNoteFolder.SCOPE_PERSONAL,
                parent_folder_id__in=frontier,
            )
            .exclude(folder_id__in=folder_ids)
            .values_list("folder_id", flat=True)
        )
        if not child_ids:
            break
        folder_ids.update(child_ids)
        frontier = child_ids

    note_ids = set(
        PersonalNoteMaster.objects.filter(
            team=team_id, owner=owner_id, folder_id__in=folder_ids
        ).values_list("note_id", flat=True)
    )
    frontier = list(note_ids)
    while frontier:
        child_notes = list(
            PersonalNoteMaster.objects.filter(
                team=team_id, owner=owner_id, parent_note_id__in=frontier
            )
            .exclude(note_id__in=note_ids)
            .values_list("note_id", flat=True)
        )
        if not child_notes:
            break
        note_ids.update(child_notes)
        frontier = child_notes
    return folder_ids, note_ids


def personal_folder_contents(*, team_id, owner_id, folder_id) -> tuple[set, set]:
    """What deleting this My Notes folder would remove: `(folder_ids, note_ids)`."""
    folder = _owned_personal_folder(team_id, owner_id, folder_id)
    return _personal_subtree(folder, team_id, owner_id)


def _owned_personal_folder(team_id, owner_id, folder_id) -> PersonalNoteFolder:
    try:
        return PersonalNoteFolder.objects.get(
            folder_id=folder_id,
            team=team_id,
            owner=owner_id,
            scope=PersonalNoteFolder.SCOPE_PERSONAL,
        )
    except (PersonalNoteFolder.DoesNotExist, ValueError, TypeError):
        raise DeleteRefused("Folder not found.", 404)


def move_survivors_up(note_ids) -> set[int]:
    """Before a bulk delete of these My Notes / Team Notes rows: hang every sub-note that stays
    under the nearest note above it that stays, or at the top of its author's My Notes when there
    is none (MIP-4225). Returns the notes whose place changed, with everything under them."""
    going = set(note_ids)
    stranded = list(
        PersonalNoteMaster.objects.filter(parent_note_id__in=going)
        .exclude(note_id__in=going)
        .values_list("note_id", "parent_note_id")
    )
    if not stranded:
        return set()
    above = dict(
        PersonalNoteMaster.objects.filter(note_id__in=going).values_list(
            "note_id", "parent_note_id"
        )
    )
    for parent in {p for _n, p in stranded}:
        target, seen = parent, set()
        while target in going and target not in seen:
            seen.add(target)
            target = above.get(target)
        here = PersonalNoteMaster.objects.filter(
            note_id__in=[n for n, p in stranded if p == parent]
        )
        if target is None or target in going:
            # A sub-note's `folder_id` means nothing; a top note's must not name a folder.
            here.update(parent_note_id=None, folder_id=None)
        else:
            here.update(parent_note_id=target)
    moved = {n for n, _p in stranded}
    frontier = set(moved)
    while frontier:
        frontier = (
            set(
                PersonalNoteMaster.objects.filter(parent_note_id__in=frontier).values_list(
                    "note_id", flat=True
                )
            )
            - moved
        )
        moved |= frontier
    return moved


def reindex_moved_notes(note_ids) -> None:
    """Index notes that `move_survivors_up` moved again, with the access of their new place.
    For after the commit; best-effort, like `delete_note`'s."""
    if not note_ids:
        return
    for note_id in sorted(note_ids):
        purge_note("personal", note_id)
    with spend.spend_context(surface="index"), spend.spend_purpose("index"):
        refresh_personal_notes(note_ids)


def _hard_delete(note_ids: set, folder_ids: set) -> set[int]:
    """Delete these notes and folders. Returns the notes that moved up (`move_survivors_up`)."""
    moved = move_survivors_up(note_ids)
    forget_note_attachments(NOTE_TYPE_PERSONAL, note_ids)  # before the notes: see its note
    with batched_note_cleanup():  # the receiver's pass over the satellites, once (MIP-1517)
        PersonalNoteMaster.objects.filter(note_id__in=note_ids).delete()
    NotePermissionMaster.objects.filter(note_type=NOTE_TYPE_PERSONAL, note_id__in=note_ids).delete()
    NoteVersionMaster.objects.filter(note_type=NOTE_TYPE_PERSONAL, note_id__in=note_ids).delete()
    forget_deleted_notes(NOTE_TYPE_PERSONAL, note_ids)
    # NoteFolderPermission and NoteFolderTagLink cascade on the folder FK.
    PersonalNoteFolder.objects.filter(folder_id__in=folder_ids).delete()
    return moved


def delete_personal_folder(*, team_id, owner_id, folder_id) -> tuple[set, set]:
    """Delete a My Notes folder and everything under it. Returns the ids removed,
    `(folder_ids, note_ids)`, which the page uses to close tabs and drop caches."""
    with transaction.atomic():
        folder = _owned_personal_folder(team_id, owner_id, folder_id)
        folder_ids, note_ids = _personal_subtree(folder, team_id, owner_id)
        moved = _hard_delete(note_ids, folder_ids)
    purge_notes_from_index(note_ids)
    purge_note_folders(folder_ids)
    reindex_moved_notes(moved)
    return folder_ids, note_ids


def team_folder_contents(*, team_id, folder_id) -> tuple[set, set]:
    """What deleting this Team Notes folder would remove: `(folder_ids, note_ids)`,
    anyone's."""
    folder_ids = collect_folder_subtree_ids(folder_id, team_id)
    return folder_ids, collect_note_ids_in_folders(folder_ids, team_id)


def require_team_folder_owner(*, team_id, user_id, folder_id) -> None:
    if get_folder_role(user_id, folder_id, team_id) != ROLE_OWNER:
        raise DeleteRefused("Only the folder owner can delete it.", 403)


def team_folder_foreign_counts(*, user_id, folder_ids, note_ids) -> tuple[int, int]:
    """`(notes, folders)` in the subtree that belong to somebody else."""
    foreign_notes = (
        PersonalNoteMaster.objects.filter(note_id__in=note_ids).exclude(owner=user_id).count()
    )
    foreign_folders = (
        PersonalNoteFolder.objects.filter(folder_id__in=folder_ids).exclude(owner=user_id).count()
    )
    return foreign_notes, foreign_folders


def delete_team_folder(*, team_id, user_id, folder: PersonalNoteFolder) -> tuple[set, set]:
    """Delete a Team Notes folder (already resolved by the caller). Only its Owner may,
    and not while anyone else's note or folder is inside."""
    require_team_folder_owner(team_id=team_id, user_id=user_id, folder_id=folder.folder_id)

    folder_ids, note_ids = team_folder_contents(team_id=team_id, folder_id=folder.folder_id)
    foreign_notes, foreign_folders = team_folder_foreign_counts(
        user_id=user_id, folder_ids=folder_ids, note_ids=note_ids
    )
    if foreign_notes or foreign_folders:
        raise DeleteRefused(
            "This folder still holds content owned by other people.",
            409,
            {"foreignNoteCount": foreign_notes, "foreignFolderCount": foreign_folders},
        )

    with transaction.atomic():
        moved = _hard_delete(note_ids, folder_ids)
    purge_notes_from_index(note_ids)
    purge_note_folders(folder_ids)
    reindex_moved_notes(moved)
    return folder_ids, note_ids
