"""`written_by` on MCP `get_note` (MIP-4244): who made a note and saved it last, through what."""

from __future__ import annotations

from origin.models.note.version_note_models import NoteVersionMaster
from origin.tests.test_mcp_note_tags import Base


class WrittenByTests(Base):
    def _note(self):
        return self.make(title="Watch", content_text="one")

    def _read(self, note_id):
        return self.ok("get_note", note_type="personal", note_id=note_id)

    def test_a_note_made_with_a_key_names_it_to_its_owner(self):
        written = self._read(self._note()["note_id"])["written_by"]
        for entry in (written["created"], written["last_saved"]):
            self.assertEqual(entry["by"], self.user.username)
            self.assertEqual(entry["via"]["kind"], "api_key")
            self.assertEqual(entry["via"]["key_name"], "mcp")

    def test_a_note_with_no_via_and_no_first_version_guesses_nothing(self):
        note_id = self._note()["note_id"]
        NoteVersionMaster.objects.filter(note_id=note_id).update(version_no=3, via=None)
        written = self._read(note_id)["written_by"]
        self.assertNotIn("created", written)
        self.assertNotIn("via", written["last_saved"])

    def test_a_note_with_no_versions_says_nothing(self):
        note_id = self._note()["note_id"]
        NoteVersionMaster.objects.filter(note_id=note_id).delete()
        self.assertNotIn("written_by", self._read(note_id))

    def test_the_copy_kept_before_an_edit_is_nobodys_write(self):
        note_id = self._note()["note_id"]
        NoteVersionMaster.objects.filter(note_id=note_id).update(editor=None)
        self.assertNotIn("written_by", self._read(note_id))
