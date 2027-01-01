"""A sub-note in Team Notes is listed under its parent and takes the root note's folder role (MIP-2872)."""

from unittest.mock import patch

from origin.models.note.common_note_models import NoteFolderPermission, NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.search_engine.agent.acl import personal_note_acl_user_ids
from origin.services.note_delete import delete_note
from origin.tests.cross_team_fixtures import CrossTeamTestCase
from origin.views.utils.note_role import (
    NOTE_TYPE_PERSONAL,
    ROLE_EDITOR,
    ROLE_OWNER,
    ROLE_VIEWER,
    get_effective_role,
    personal_note_reader_pairs,
    readable_note_ids,
)
from origin.views.utils.personal_note_move import NoteMoveRefused, authorize_personal_note_move

NOTE_URL = "/api/v2/note/personal/"
TEAM_META_URL = "/api/v2/note/team/meta/"


class TeamSubNoteAccessTests(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        for user, role in ((self.a_editor, ROLE_EDITOR), (self.a_viewer, ROLE_VIEWER)):
            NoteFolderPermission.objects.create(
                team=self.team_a, folder=self.folder, user=user, role_id=role
            )
        self.root = self._note(folder_id=self.folder.folder_id)
        self.child = self._note(parent_note_id=self.root.note_id)
        self.grandchild = self._note(parent_note_id=self.child.note_id)
        self.nested = [self.child.note_id, self.grandchild.note_id]

    def _note(self, **fields):
        return PersonalNoteMaster.objects.create(
            team=self.team_a, owner=self.a_owner, title="n", body=[], **fields
        )

    def test_folder_readers_get_the_folders_role(self):
        for note_id in self.nested:
            for user, role in ((self.a_editor, ROLE_EDITOR), (self.a_viewer, ROLE_VIEWER)):
                self.assertEqual(get_effective_role(user.id, NOTE_TYPE_PERSONAL, note_id), role)
            self.assertIsNone(get_effective_role(self.c_owner.id, NOTE_TYPE_PERSONAL, note_id))

    def test_the_bulk_readers_agree(self):
        user = str(self.a_viewer.id)
        self.assertEqual(readable_note_ids(user, NOTE_TYPE_PERSONAL, self.nested), set(self.nested))
        pairs = personal_note_reader_pairs([user, self.c_owner.id], self.nested)
        self.assertEqual(pairs, {(user, n) for n in self.nested})
        for note_id in self.nested:
            acl = personal_note_acl_user_ids(owner_id=self.a_owner.id, note_id=note_id)
            self.assertIn(user, acl)

    def test_the_team_list_carries_sub_notes(self):
        self.authenticate(self.a_viewer)
        res = self.client.get(
            TEAM_META_URL,
            {"team_id": str(self.team_a.team_id), "user_id": str(self.a_viewer.id)},
        )
        rows = {n["noteId"]: n for n in res.data}
        self.assertEqual(set(rows), {self.root.note_id, *self.nested})
        self.assertEqual(rows[self.grandchild.note_id]["parentNoteId"], self.child.note_id)
        self.assertEqual(rows[self.grandchild.note_id]["roleId"], ROLE_VIEWER)

    def test_a_note_outside_the_team_space_grants_nothing_below(self):
        root = self._note()
        child = self._note(parent_note_id=root.note_id)
        self.assertIsNone(get_effective_role(self.a_viewer.id, NOTE_TYPE_PERSONAL, child.note_id))

    def _post(self, user, parent):
        self.authenticate(user)
        return self.client.post(
            NOTE_URL,
            {
                "team_id": str(self.team_a.team_id),
                "user_id": str(user.id),
                "title": "t",
                "body": [],
                "parent_note_id": parent.note_id,
            },
            format="json",
        )

    def test_adding_a_sub_note_takes_editor_on_the_folder(self):
        self.assertEqual(self._post(self.a_viewer, self.root).status_code, 400)
        self.assertEqual(self._post(self.a_viewer, self.child).status_code, 400)
        res = self._post(self.a_editor, self.child)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            get_effective_role(self.a_editor.id, NOTE_TYPE_PERSONAL, res.data["noteId"]),
            ROLE_OWNER,
        )
        NotePermissionMaster.objects.all().delete()
        self.assertEqual(
            get_effective_role(self.a_viewer.id, NOTE_TYPE_PERSONAL, res.data["noteId"]),
            ROLE_VIEWER,
        )

    def test_a_removed_root_hands_its_sub_notes_to_the_folder(self):
        with (
            patch("origin.services.note_delete.purge_note") as purge,
            patch("origin.services.note_delete.refresh_personal_notes") as refresh,
        ):
            delete_note(
                team_id=self.team_a.team_id,
                family="personal",
                note_id=self.root.note_id,
                move_sub_notes_up=True,
            )
        self.assertEqual(
            {call.args[1] for call in purge.call_args_list}, {self.root.note_id, *self.nested}
        )
        refresh.assert_called_once_with(set(self.nested))
        self.child.refresh_from_db()
        self.assertEqual(
            (self.child.parent_note_id, self.child.folder_id), (None, self.folder.folder_id)
        )
        for note_id in self.nested:
            self.assertEqual(
                get_effective_role(self.a_viewer.id, NOTE_TYPE_PERSONAL, note_id), ROLE_VIEWER
            )

    def test_a_move_does_not_take_someone_elses_sub_note_into_team_notes(self):
        mine = self._note()
        theirs = PersonalNoteMaster.objects.create(
            team=self.team_a,
            owner=self.a_editor,
            title="t",
            body=[],
            parent_note_id=mine.note_id,
        )
        with self.assertRaises(NoteMoveRefused):
            authorize_personal_note_move(
                user_id=self.a_owner.id,
                team_id=self.team_a.team_id,
                note=mine,
                target_folder_id=self.folder.folder_id,
            )
        theirs.owner = self.a_owner
        theirs.save()
        authorize_personal_note_move(
            user_id=self.a_owner.id,
            team_id=self.team_a.team_id,
            note=mine,
            target_folder_id=self.folder.folder_id,
        )
