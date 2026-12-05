"""My Notes lists hold personal-space notes only (MIP-2844).

A sub-note has no folder of its own, so its space is its root's.
"""

from urllib.parse import urlencode

from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.tests.test_base import BaseAPITestCase

URLS = ("/api/v2/note/personal/all/", "/api/v2/note/personal/meta/")


class MyNotesListScopeTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.authenticate()
        folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user,
            name="Shared",
            scope=PersonalNoteFolder.SCOPE_TEAM,
        )
        root = self._note("shared root", folder_id=folder.folder_id)
        child = self._note("shared child", parent=root)
        self._note("shared grandchild", parent=child)
        mine = self._note("my root")
        self._note("my child", parent=mine)
        # Under a teammate's note in the team folder: the same space, whoever wrote the root.
        theirs = self._note("their root", folder_id=folder.folder_id, owner=self.user2)
        self._note("shared child of theirs", parent=theirs)

    def _note(self, title, *, folder_id=None, parent=None, owner=None):
        return PersonalNoteMaster.objects.create(
            team=self.team,
            owner=owner or self.user,
            title=title,
            body=[],
            folder_id=folder_id,
            parent_note_id=parent.note_id if parent else None,
        )

    def test_sub_notes_follow_the_space_of_their_root(self):
        query = urlencode({"team_id": self.team.team_id, "user_id": str(self.user.id)})
        for url in URLS:
            with self.subTest(url=url):
                res = self.client.get(f"{url}?{query}")
                self.assertEqual(res.status_code, 200)
                self.assertEqual({n["title"] for n in res.data}, {"my root", "my child"})
