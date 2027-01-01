"""A note with sub-notes is not deleted: they would keep a parent that does not exist (MIP-4207).

The three delete routes refuse it. A delete that must not be held back (a reported note, a skill,
the test team reset) moves the sub-notes up into the note's place instead."""

from __future__ import annotations

from unittest import mock

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services.note_delete import DeleteRefused, delete_note
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import ROLE_OWNER


class SubNoteBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        for target in ("purge_note", "refresh_personal_notes"):
            patcher = mock.patch(f"origin.services.note_delete.{target}")
            patcher.start()
            self.addCleanup(patcher.stop)

    def owned(self, model, code, **fields):
        fields.setdefault("owner", self.user)
        note = model.objects.create(team=self.team, title="n", body=[], **fields)
        NotePermissionMaster.objects.create(
            team=self.team,
            user=fields["owner"],
            note_id=note.note_id,
            note_type=code,
            role_id=ROLE_OWNER,
        )
        return note

    def personal(self, parent=None, **fields):
        if parent is not None:
            fields["parent_note_id"] = parent.note_id
        return self.owned(PersonalNoteMaster, 1, **fields)


class TheDeleteRoutesRefuse(SubNoteBase):
    def families(self):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="P",
            code="PRJ",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        task = TaskMaster.objects.create(
            team=self.team, project=project, reporter=self.user, title="T"
        )
        dm = Channel.objects.create(team=self.team, kind=ChannelKind.DM, title="DM")
        ChannelMember.objects.create(channel=dm, user=self.user)
        yield "personal", PersonalNoteMaster, 1, {}
        yield "task", TaskNoteMaster, 2, {"project": project, "task": task}
        yield "chat", ChatNoteMaster, 3, {"chat_type": 1, "channel": dm, "is_thread": False}

    def delete(self, family, note):
        return self.client.delete(
            f"/api/v2/note/{family}/?team_id={self.team.team_id}&note_id={note.note_id}"
        )

    def test_a_note_with_sub_notes_is_refused_until_they_are_gone(self):
        self.authenticate(self.user)
        for family, model, code, fields in self.families():
            with self.subTest(family=family):
                parent = self.owned(model, code, **fields)
                subs = [
                    self.owned(model, code, parent_note_id=parent.note_id, **fields)
                    for _ in range(2)
                ]

                res = self.delete(family, parent)

                self.assertEqual(res.status_code, 409, res.data)
                self.assertEqual(
                    res.data,
                    {
                        "error": "Delete the sub-pages first.",
                        "code": "has_children",
                        "children": 2,
                    },
                )
                self.assertTrue(model.objects.filter(note_id=parent.note_id).exists())
                self.assertTrue(
                    NotePermissionMaster.objects.filter(
                        note_type=code, note_id=parent.note_id
                    ).exists()
                )

                for note in (*subs, parent):
                    self.assertEqual(self.delete(family, note).status_code, 204)
                    self.assertFalse(model.objects.filter(note_id=note.note_id).exists())


class TheSubNotesMoveUp(SubNoteBase):
    def remove(self, note, **how):
        delete_note(team_id=self.team.team_id, family="personal", note_id=note.note_id, **how)

    def place(self, note):
        note.refresh_from_db()
        return note.parent_note_id, note.folder_id

    def my_folder(self, **fields):
        fields.setdefault("owner", self.user)
        return PersonalNoteFolder.objects.create(
            team=self.team, name="F", scope=PersonalNoteFolder.SCOPE_PERSONAL, **fields
        )

    def test_the_service_refuses_unless_asked(self):
        parent = self.personal()
        self.personal(parent)
        with self.assertRaises(DeleteRefused) as caught:
            self.remove(parent)
        self.assertEqual(caught.exception.status, 409)

    def test_under_the_parent_of_the_note_that_goes(self):
        top = self.personal()
        middle = self.personal(top)
        leaf = self.personal(middle)
        self.remove(middle, move_sub_notes_up=True)
        self.assertEqual(self.place(leaf), (top.note_id, None))

    def test_into_its_authors_folder_only(self):
        folder = self.my_folder()
        top = self.personal(folder_id=folder.folder_id)
        mine = self.personal(top)
        theirs = self.personal(top, owner=self.user2)
        self.remove(top, move_sub_notes_up=True)
        self.assertEqual(self.place(mine), (None, folder.folder_id))
        self.assertEqual(self.place(theirs), (None, None))

    def test_a_skill_body_goes_and_leaves_nothing_hanging(self):
        body = self.personal()
        old = self.personal(body)
        self.remove(body, skill_body=True)
        self.assertEqual(self.place(old), (None, None))
