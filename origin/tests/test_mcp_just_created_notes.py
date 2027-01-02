"""MIP-4290: `search_workspace` also lists the notes written minutes ago, which the search index
does not hold yet, and only the ones the caller may open.

The search backend is a stub, as in `test_mcp_just_created.py`. Every note here is made up.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from django.utils import timezone

from origin.models.common.user_models import CustomUser
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteFolder, PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster
from origin.tests.test_mcp_just_created import _JustMade

TITLE = "Decision: how the parcel labels are printed"


class SearchListsJustCreatedNotesTests(_JustMade):
    def setUp(self):
        super().setUp()
        self.other = CustomUser.objects.create_user(
            email=f"{uuid.uuid4().hex}@example.com", username="colleague", password="x-made-up-1"
        )

    def _personal(self, title=TITLE, owner=None, **fields):
        return PersonalNoteMaster.objects.create(
            team=self.team, owner=owner or self.user, title=title, **fields
        )

    def _task_note(self, project, title=TITLE, task=None):
        return TaskNoteMaster.objects.create(
            team=self.team, project=project, owner=self.other, task=task, title=title
        )

    def _notes(self, query="parcel labels", **arguments):
        out = self._search(query, **arguments)["structuredContent"]
        return [(row["note_type"], row["note_id"]) for row in out.get("just_created_notes", [])]

    def test_a_note_the_index_does_not_hold_yet_is_listed(self):
        note = self._task_note(self.project, task=self.epic)

        result = self._search(TITLE)

        [row] = result["structuredContent"]["just_created_notes"]
        self.assertEqual(
            {k: row[k] for k in ("note_id", "note_type", "title", "task_id", "project_id")},
            {
                "note_id": note.note_id,
                "note_type": "task",
                "title": TITLE,
                "task_id": self.epic.task_id,
                "project_id": self.project.project_id,
            },
        )
        self.assertEqual(row["created"], "just now")
        self.assertIn("see `just_created_notes`", result["content"][0]["text"])

    def test_another_members_private_note_is_never_listed(self):
        self._personal(owner=self.other)
        mine = self._personal()

        self.assertEqual(self._notes(), [("personal", mine.note_id)])

    def test_a_task_note_of_a_project_the_caller_is_not_in_is_never_listed(self):
        closed = ProjectMaster.objects.create(
            team=self.team,
            project_name="Closed books",
            code="CLB",
            owner=self.other,
            project_system_user=self.other,
        )
        self._task_note(closed)

        self.assertEqual(self._notes(), [])

    def test_a_note_shared_with_the_caller_is_listed(self):
        note = self._personal(owner=self.other)
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_type=1, note_id=note.note_id, role_id=3
        )

        self.assertEqual(self._notes(), [("personal", note.note_id)])

    def test_the_owners_own_skill_text_is_not_listed(self):
        folder = PersonalNoteFolder.objects.create(
            team=self.team,
            owner=self.user,
            name="Skills",
            scope=PersonalNoteFolder.SCOPE_SKILL,
        )
        self._personal(folder_id=folder.folder_id)

        self.assertEqual(self._notes(), [])

    def test_a_note_the_search_found_is_not_listed_again(self):
        note = self._personal()
        hit = {"entity_type": "note", "note_type": "personal", "note_id": note.note_id}

        self.assertEqual(self._notes(hits=[hit]), [])

    def test_an_older_note_and_other_words_are_left_out(self):
        old = self._personal()
        PersonalNoteMaster.objects.filter(note_id=old.note_id).update(
            ts_created_at=timezone.now() - timedelta(minutes=45)
        )

        self.assertEqual(self._notes(), [])
        self._personal()
        self.assertEqual(self._notes("shipping box quotes"), [])

    def test_the_search_narrowing_arguments_apply(self):
        personal = self._personal()
        task_note = self._task_note(self.project)

        self.assertEqual(self._notes(entity_types=["task"]), [])
        self.assertEqual(
            self._notes(project_id=self.project.project_id), [("task", task_note.note_id)]
        )
        self.assertEqual(self._notes(person_id=str(self.user.id)), [("personal", personal.note_id)])
        self.assertEqual(self._notes(note_tags=["Decision"]), [])
