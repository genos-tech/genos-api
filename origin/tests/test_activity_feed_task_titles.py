"""MIP-4365: a row of the feed about a task carries its title, so a client can name it."""

from __future__ import annotations

from origin.models.project.prj_models import ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_activity_feed_surface_access import TASK_NOTE, SurfaceBase


class TaskTitles(SurfaceBase):
    def title_of(self, row):
        data = self.feed()
        (found,) = [a for a in data["activities"] if a["id"] == str(row.id)]
        return found.get("taskTitle")

    def test_a_task_the_reader_opens_is_named_with_its_title_of_now(self):
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.reader)
        task = self.mk_task()
        row = self.task_row(task)
        self.assertEqual(self.title_of(row), "A task")
        TaskMaster.objects.filter(pk=task.pk).update(title="Opening hours")
        self.assertEqual(self.title_of(row), "Opening hours")

    def test_a_task_the_reader_cannot_open_is_not_named(self):
        # Their own note about a task they are not on: the row stays, the title does not come.
        note = self.task_note()
        self.grant(note, 2, self.reader)
        task = self.mk_task()
        row = self.row(TASK_NOTE, {"noteId": note.note_id, "noteType": 2, "taskId": task.task_id})
        self.assertIsNone(self.title_of(row))
