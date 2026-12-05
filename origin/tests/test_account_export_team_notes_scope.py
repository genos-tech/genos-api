"""The export holds team notes only of teams the person is still in (MIP-2848)."""

from origin.models.common.team_models import TeamMembers
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.services.account_export import build_export
from origin.tests.test_base import BaseAPITestCase


class ExportTeamNotesScopeTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        TeamMembers.objects.get_or_create(team=self.team, attendee=self.user2)
        folder = PersonalNoteFolder.objects.create(
            team=self.team, owner=self.user, name="Shared", scope=PersonalNoteFolder.SCOPE_TEAM
        )
        root = self._note("team root", folder_id=folder.folder_id)
        self._note("team child", parent_note_id=root.note_id)
        self._note("my own")

    def _note(self, title, **kw):
        return PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user2, title=title, body=[], **kw
        )

    def _titles(self):
        return {n["title"] for n in build_export(self.user2)["personal_notes"]}

    def test_a_member_gets_both_spaces(self):
        self.assertEqual(self._titles(), {"team root", "team child", "my own"})

    def test_after_leaving_only_their_own_notes_remain(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user2).update(is_deleted=True)
        self.assertEqual(self._titles(), {"my own"})
