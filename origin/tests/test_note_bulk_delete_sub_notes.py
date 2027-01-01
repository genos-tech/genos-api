"""A folder delete and an account erasure leave no sub-note without its parent (MIP-4225).

Both delete one person's notes in bulk. Another person's sub-note under one of them stays, and
moves up to the nearest note that stays, or to the top of its author's My Notes."""

from __future__ import annotations

from unittest import mock

from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.services.account_deletion import delete_account
from origin.services.note_delete import delete_personal_folder
from origin.tests.test_note_delete_sub_notes import SubNoteBase


class BulkDeleteBase(SubNoteBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("origin.services.note_delete.purge_notes_from_index")
        patcher.start()
        self.addCleanup(patcher.stop)

    def folder(self, owner):
        return PersonalNoteFolder.objects.create(
            team=self.team, name="F", scope=PersonalNoteFolder.SCOPE_PERSONAL, owner=owner
        )

    def place(self, note):
        note.refresh_from_db()
        return note.parent_note_id, note.folder_id

    def exists(self, note):
        return PersonalNoteMaster.objects.filter(note_id=note.note_id).exists()


class FolderDelete(BulkDeleteBase):
    def test_another_persons_sub_note_moves_to_the_top(self):
        folder = self.folder(self.user)
        top = self.personal(folder_id=folder.folder_id)
        mine = self.personal(top)
        theirs = self.personal(mine, owner=self.user2)
        below = self.personal(theirs, owner=self.user2)

        with mock.patch("origin.services.note_delete.refresh_personal_notes") as refresh:
            delete_personal_folder(
                team_id=self.team.team_id, owner_id=self.user.id, folder_id=folder.folder_id
            )

        self.assertFalse(self.exists(top) or self.exists(mine))
        self.assertEqual(self.place(theirs), (None, None))
        self.assertEqual(self.place(below), (theirs.note_id, None))
        # Both are indexed again: who reads them follows their place.
        refresh.assert_called_once_with({theirs.note_id, below.note_id})


class AccountErasure(BulkDeleteBase):
    def erase(self):
        with self.captureOnCommitCallbacks(execute=True):
            delete_account(self.user2)

    def test_a_sub_note_moves_past_every_note_that_goes(self):
        top = self.personal(owner=self.user2, folder_id=self.folder(self.user2).folder_id)
        middle = self.personal(top, owner=self.user2)
        theirs = self.personal(middle)

        self.erase()

        self.assertFalse(self.exists(top) or self.exists(middle))
        self.assertEqual(self.place(theirs), (None, None))

    def test_it_stays_under_a_note_that_stays(self):
        keeper = self.personal()
        gone = self.personal(keeper, owner=self.user2)
        theirs = self.personal(gone)

        self.erase()

        self.assertFalse(self.exists(gone))
        self.assertEqual(self.place(theirs), (keeper.note_id, None))
