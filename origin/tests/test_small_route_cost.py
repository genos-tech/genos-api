"""MIP-2748: what the activity feed and the task note meta list read from the database."""

from __future__ import annotations

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Channel, ChannelKind, Message
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_activity_feed_tombstone import FeedBase
from origin.tests.test_task_note_meta_ancestors import Base


class ActivityFeedTaskColumns(FeedBase):
    def test_a_task_message_names_its_task_without_reading_the_large_columns(self):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="P",
            code="FEED",
            owner=self.user,
            project_system_user=self.user2,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        pm = Channel.objects.get(kind=ChannelKind.PM, project=project)
        task = TaskMaster.objects.create(
            team=self.team,
            project=project,
            title="t",
            status="Open",
            project_task_number=7,
            content=[{"type": "paragraph"}],
        )
        row = self.activity(pm)
        Message.objects.filter(pk=row.message_id).update(task=task)

        with CaptureQueriesContext(connection) as ctx:
            data = self.get()

        message = data["activities"][0]["message"]
        self.assertEqual((message["displayId"], message["taskStatus"]), ("FEED-7", "Open"))
        sql = " ".join(q["sql"] for q in ctx.captured_queries)
        for column in ("content", "custom_field_values", "mentioned_user_ids"):
            self.assertNotIn(f'"origin_taskmaster"."{column}"', sql)


class TaskNoteMetaQueries(Base):
    def test_which_notes_are_visible_costs_no_query_of_its_own(self):
        self.note(self.task("mine"), title="mine")
        other = ProjectMaster.objects.create(
            team=self.team,
            project_name="Other",
            code="OT",
            owner=self.user2,
            project_system_user=self.user2,
        )
        outside = TaskMaster.objects.create(
            team=self.team, project=other, title="theirs", project_task_number=1
        )
        shared = self.note(outside, title="shared")
        shared.project = other
        shared.save()
        hidden = self.note(outside, title="hidden")
        hidden.project = other
        hidden.save()
        NotePermissionMaster.objects.create(
            team=self.team, user=self.user, note_type=2, note_id=shared.note_id, role_id=1
        )

        with CaptureQueriesContext(connection) as ctx:
            rows = self.meta()

        self.assertEqual(set(rows), {"mine", "shared"})
        # One statement names the notes: the list itself (the other reads are auth and parents).
        reads = [q["sql"] for q in ctx.captured_queries if "origin_tasknotemaster" in q["sql"]]
        self.assertEqual(len(reads), 1)
