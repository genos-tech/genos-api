"""A surface activity row takes the names and the chat route it shows from the stored task or
note (MIP-3619). The request says which of them the row carries; the server says what they are.
"""

from __future__ import annotations

import uuid

from origin.models.chat.unified_models import Activity, Channel, ChannelKind
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.task.task_models import TaskMaster
from origin.tests.test_surface_row_task import COMMENT_URL, MENTION_URL, SurfaceRowBase
from origin.views.utils.note_role import ROLE_EDITOR

OTHER = "another name"


class SurfaceRowNames(SurfaceRowBase):
    def row(self, url, surface, meta):
        key = self.next_key(url)
        return self.filed(self.post(url, surface, key, meta)).meta

    def setUp(self):
        super().setUp()
        # A comment on a task body is filed for the task's assignee.
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=self.recipient)

    def both(self, surface, meta):
        """The `meta` stored by each of the two routes."""
        stored = []
        for url in (MENTION_URL, COMMENT_URL):
            Activity.objects.all().delete()
            stored.append(self.row(url, surface, meta))
        return stored

    def chat_note(self, *, thread=False):
        note = self.make_note(8)
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Room", owner=self.actor
        )
        root = uuid.uuid4() if thread else None
        ChatNoteMaster.objects.filter(pk=note.pk).update(
            title="Minutes", channel=channel, is_thread=thread, thread_root_id=root
        )
        note.refresh_from_db()
        return note

    def test_a_task_body_row_names_the_tasks_project(self):
        for meta in self.both(5, {"taskId": self.task.task_id, "projectName": OTHER}):
            self.assertEqual(meta["projectName"], self.project.project_name)

    def test_a_task_body_row_carries_no_note_and_no_chat_route(self):
        sent = {
            "taskId": self.task.task_id,
            "noteId": 1,
            "noteType": 1,
            "noteTitle": OTHER,
            "chatType": 2,
            "chatId": OTHER,
            "threadId": OTHER,
        }
        for meta in self.both(5, sent):
            self.assertEqual(
                set(meta) & {"noteId", "noteType", "noteTitle", "chatType", "chatId", "threadId"},
                set(),
            )

    def test_a_note_row_takes_its_title_and_type_from_the_note(self):
        for surface, note_type in ((6, 1), (7, 2), (8, 3)):
            note = self.make_note(surface)
            sent = {
                "noteId": str(note.note_id),
                "noteType": 9,
                "noteTitle": OTHER,
                "projectName": OTHER,
            }
            for meta in self.both(surface, sent):
                self.assertEqual(
                    (meta["noteId"], meta["noteType"], meta["noteTitle"]),
                    (note.note_id, note_type, "n"),
                )
                self.assertNotIn("projectName", meta)

    def test_a_chat_note_row_takes_its_chat_route_from_the_note(self):
        for thread in (False, True):
            note = self.chat_note(thread=thread)
            sent = {"noteId": note.note_id, "chatType": 3, "chatId": OTHER, "threadId": OTHER}
            for meta in self.both(8, sent):
                self.assertEqual(
                    (meta["chatType"], meta["chatId"], meta["threadId"]),
                    (2, str(note.channel_id), str(note.thread_root_id) if thread else 0),
                )

    def test_a_chat_note_whose_chat_is_gone_has_no_route(self):
        note = self.make_note(8)
        sent = {"noteId": note.note_id, "chatType": 2, "chatId": OTHER, "threadId": 0}
        for meta in self.both(8, sent):
            self.assertEqual(set(meta) & {"chatType", "chatId", "threadId"}, set())

    def test_a_task_note_row_names_no_other_task_than_the_notes(self):
        other_project, other_task = self.make_task(self.team, "Elsewhere", members=[self.actor])
        note = self.make_note(7)
        sent = {
            "noteId": note.note_id,
            "taskId": other_task.task_id,
            "projectId": other_project.project_id,
        }
        for meta in self.both(7, sent):
            self.assertEqual(set(meta) & {"taskId", "displayId", "projectId"}, set())

    def test_a_note_with_no_task_takes_its_project_from_the_note(self):
        other_project, _ = self.make_task(self.team, "Elsewhere", members=[self.actor])
        note = TaskNoteMaster.objects.create(
            team=self.team, project=self.project, owner=self.actor, title="n"
        )
        for user in (self.actor, self.recipient):
            NotePermissionMaster.objects.create(
                team=self.team,
                user=user,
                note_id=note.note_id,
                note_type=2,
                role_id=ROLE_EDITOR,
            )
        sent = {"noteId": note.note_id, "projectId": other_project.project_id}
        for meta in self.both(7, sent):
            self.assertEqual(meta["projectId"], self.project.project_id)

    def test_a_name_the_request_leaves_out_is_not_added(self):
        note = self.chat_note()
        for meta in self.both(8, {"noteId": note.note_id}):
            self.assertEqual(
                set(meta) & {"noteTitle", "noteType", "chatType", "chatId", "threadId"}, set()
            )
        for meta in self.both(5, {"taskId": self.task.task_id}):
            self.assertNotIn("projectName", meta)

    def test_what_the_web_app_sends_is_stored_as_sent(self):
        note = self.chat_note(thread=True)
        chat_note = {
            "firstLineContent": "x",
            "tsSent": "2026-01-01T00:00:00Z",
            "noteId": note.note_id,
            "noteType": 3,
            "noteTitle": "Minutes",
            "chatType": 2,
            "chatId": str(note.channel_id),
            "threadId": str(note.thread_root_id),
        }
        for meta in self.both(8, chat_note):
            meta.pop("isCommentParticipant", None)
            meta.pop("isComment", None)
            self.assertEqual(meta, chat_note)
        task_body = {
            "firstLineContent": "x",
            "tsSent": "2026-01-01T00:00:00Z",
            "taskId": self.task.task_id,
            "projectId": self.project.project_id,
            "projectName": self.project.project_name,
        }
        for meta in self.both(5, task_body):
            meta.pop("isCommentParticipant", None)
            meta.pop("isComment", None)
            self.assertEqual(meta, {**task_body, "displayId": self.task.display_id})
