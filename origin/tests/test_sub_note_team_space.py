"""A sub-note is stored in its parent's team, so it follows its root's space (MIP-2857)."""

from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.services.external_grants import add_external_participants
from origin.services.note_role_revoke import revoke_team_roles
from origin.services.note_spaces import team_space_note_ids
from origin.tests.cross_team_fixtures import CrossTeamTestCase
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, ROLE_OWNER

NOTE_URL = "/api/v2/note/personal/"
MY_NOTES_URL = "/api/v2/note/personal/meta/"


class SubNoteTeamSpaceTests(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.grant = self.active_folder_grant()
        add_external_participants(self.grant, [self.b_editor.id], self.b_owner)
        self.root = PersonalNoteMaster.objects.create(
            team=self.team_a,
            owner=self.a_owner,
            folder_id=self.folder.folder_id,
            title="root",
            body=[],
        )
        NotePermissionMaster.objects.create(
            team=self.team_a,
            user=self.b_editor,
            note_id=self.root.note_id,
            note_type=NOTE_TYPE_PERSONAL,
            role_id=ROLE_OWNER,
        )

    def _post(self, user, team, parent_note_id, **extra):
        self.authenticate(user)
        return self.client.post(
            NOTE_URL,
            {
                "team_id": str(team.team_id),
                "user_id": str(user.id),
                "title": "child",
                "body": [{"type": "paragraph", "content": []}],
                "parent_note_id": parent_note_id,
                **extra,
            },
            format="json",
        )

    def test_a_sub_note_takes_its_parents_team(self):
        res = self._post(self.b_editor, self.team_b, self.root.note_id)

        self.assertEqual(res.status_code, 201, res.data)
        child = PersonalNoteMaster.objects.get(note_id=res.data["noteId"])
        self.assertEqual(child.team_id, self.team_a.team_id)
        self.assertIn(child.note_id, team_space_note_ids([self.team_a.team_id]))

        listed = self.client.get(
            MY_NOTES_URL, {"team_id": str(self.team_b.team_id), "user_id": str(self.b_editor.id)}
        )
        self.assertNotIn(child.note_id, [n["noteId"] for n in listed.data])

        revoke_team_roles(user_id=self.b_editor.id, team_id=self.team_a.team_id)
        self.assertFalse(
            NotePermissionMaster.objects.filter(
                user=self.b_editor, note_id=child.note_id, note_type=NOTE_TYPE_PERSONAL
            ).exists()
        )

    def test_a_parent_the_caller_cannot_write_is_not_found(self):
        before = PersonalNoteMaster.objects.count()

        res = self._post(self.c_owner, self.team_c, self.root.note_id)

        self.assertEqual(res.status_code, 400)
        self.assertEqual(PersonalNoteMaster.objects.count(), before)

    def test_a_parent_that_does_not_exist_is_not_found(self):
        for parent in (999999, "abc"):
            res = self._post(self.a_owner, self.team_a, parent)
            self.assertEqual(res.status_code, 400, parent)

    def test_a_folder_of_another_team_than_the_parent_is_refused(self):
        mine = PersonalNoteMaster.objects.create(
            team=self.team_b, owner=self.b_editor, title="mine", body=[]
        )
        NotePermissionMaster.objects.create(
            team=self.team_b,
            user=self.b_editor,
            note_id=mine.note_id,
            note_type=NOTE_TYPE_PERSONAL,
            role_id=ROLE_OWNER,
        )

        res = self._post(
            self.b_editor, self.team_b, mine.note_id, folder_id=self.folder.folder_id
        )

        self.assertEqual(res.status_code, 400)
