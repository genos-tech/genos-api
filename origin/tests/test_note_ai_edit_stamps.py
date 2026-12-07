"""A note changed by an AI app or the in-app agent moves `ts_updated_at` (MIP-3010).

The incremental search reindex picks notes by that stamp, and Django writes an `auto_now` field only
when it is named in `update_fields`. Pinned for `update_note` (title, body) and `edit_note_block`
(through the live editor and on the stored body); a folder-only move still leaves the stamp alone.
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.search_engine.agent.tools import ToolContext
from origin.search_engine.agent.tools.update_note import UPDATE_NOTE
from origin.search_engine.chunkers.note_chunker import iter_personal_note_chunks
from origin.tests.test_mcp_note_block_edit import EDIT, BlockBase


class StampBase(BlockBase):
    def setUp(self):
        super().setUp()
        self.old = timezone.now() - timedelta(days=30)
        # Past the incremental window, as a note nobody has touched for a month.
        PersonalNoteMaster.objects.filter(note_id=self.note.note_id).update(ts_updated_at=self.old)
        self.since = timezone.now() - timedelta(hours=1)

    def update_note(self, **changes):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user.id))
        return UPDATE_NOTE.run(self.args(**changes), ctx)

    def in_window(self) -> bool:
        wanted = f"note:personal:{self.note.note_id}"
        return any(e.entity_id == wanted for e in iter_personal_note_chunks(since=self.since))

    def assert_reindexed(self):
        self.assertGreaterEqual(self.fresh().ts_updated_at, self.since)
        self.assertTrue(self.in_window())


class UpdateNoteStampTests(StampBase):
    def test_a_body_edit_moves_the_stamp(self):
        self.assertFalse(self.in_window())
        self.update_note(content_text="new words")
        self.assert_reindexed()

    def test_a_title_edit_moves_the_stamp(self):
        self.update_note(title="Renamed")
        self.assert_reindexed()

    def test_a_folder_only_move_leaves_the_stamp(self):
        folder = PersonalNoteFolder.objects.create(team=self.team, owner=self.user, name="F")
        self.update_note(folder_id=folder.folder_id)
        note = self.fresh()
        self.assertEqual(note.folder_id, folder.folder_id)
        self.assertEqual(note.ts_updated_at, self.old)

    def test_the_same_text_again_leaves_the_stamp(self):
        self.update_note(title=self.note.title)
        self.assertEqual(self.fresh().ts_updated_at, self.old)


class EditNoteBlockStampTests(StampBase):
    def test_an_edit_through_the_live_editor_moves_the_stamp(self):
        self.collab_ok()
        self.ok(EDIT, block_id="b-para", op="replace", content_text="rewritten")
        self.assert_reindexed()

    def test_an_edit_of_a_note_nobody_opened_moves_the_stamp(self):
        self.no_doc()
        self.ok(EDIT, block_id="b-para", op="replace", content_text="rewritten")
        self.assert_reindexed()
