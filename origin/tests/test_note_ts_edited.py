"""`tsEdited` is when a note's title or body last changed: the newest version row, not the note
row's own stamp (which a move bumps and a partial save leaves behind)."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase

TASK_NOTES = "/api/v2/note/task/"
SINGLE_TASK_NOTE = "/api/v2/note/task/single/"


class TaskNoteEditedTime(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Roadmap",
            code="RM",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="A", project_task_number=1
        )
        self.authenticate(self.user)
        self.now = timezone.now()

    def note(self, title, row_stamp):
        note = TaskNoteMaster.objects.create(
            team=self.team, project=self.project, task=self.task, title=title, owner=self.user
        )
        TaskNoteMaster.objects.filter(pk=note.pk).update(ts_updated_at=row_stamp)
        return note

    def version(self, note, number, stamp, note_type=2):
        row = NoteVersionMaster.objects.create(
            team=self.team,
            note_type=note_type,
            note_id=note.note_id,
            version_no=number,
            title=note.title,
            body=[],
        )
        NoteVersionMaster.objects.filter(pk=row.pk).update(ts_updated_at=stamp)

    def listed(self):
        res = self.client.get(
            TASK_NOTES,
            {
                "team_id": str(self.team.team_id),
                "project_id": self.project.project_id,
                "task_id": self.task.task_id,
            },
        )
        self.assertEqual(res.status_code, 200, res.content)
        return {row["title"]: parse_datetime(row["tsEdited"]) for row in res.json()}

    def test_the_newest_version_row_wins_over_the_note_rows_own_stamp(self):
        # Moved yesterday (row stamp), last written three days ago.
        moved = self.note("Moved", self.now - timedelta(days=1))
        self.version(moved, 1, self.now - timedelta(days=9))
        self.version(moved, 2, self.now - timedelta(days=3))
        # Written by a path that leaves the row stamp behind.
        partial = self.note("Partial", self.now - timedelta(days=30))
        self.version(partial, 1, self.now - timedelta(hours=1))

        self.assertEqual(
            self.listed(),
            {
                "Moved": self.now - timedelta(days=3),
                "Partial": self.now - timedelta(hours=1),
            },
        )

    def test_a_note_with_no_version_row_falls_back_to_its_own_stamp(self):
        old = self.note("Old", self.now - timedelta(days=40))
        # Same note id in another note family: not this note's history.
        self.version(old, 1, self.now, note_type=1)

        self.assertEqual(self.listed(), {"Old": self.now - timedelta(days=40)})

    def test_opening_one_note_carries_it_too(self):
        note = self.note("One", self.now - timedelta(days=1))
        self.version(note, 1, self.now - timedelta(days=5))

        res = self.client.get(
            SINGLE_TASK_NOTE, {"team_id": str(self.team.team_id), "note_id": note.note_id}
        )

        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        row = body[0] if isinstance(body, list) else body
        self.assertEqual(parse_datetime(row["tsEdited"]), self.now - timedelta(days=5))
