"""The `meta` of a surface activity row holds the keys the app sends and what the server adds, and
a row on a task's body names its task."""

from __future__ import annotations

from unittest import mock

from origin.models.chat.unified_models import Activity, Channel, ChannelKind
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services.webpush_dispatch import _push_spec
from origin.tests.test_base import BaseAPITestCase

MENTION_URL = "/api/v3/activities/surface/"
COMMENT_URL = "/api/v3/activities/surface-comment/"

# Keys the server writes on a row, or adds to what it answers. A client's copy is left out.
SERVER_KEYS = {
    "taskClosed": True,
    "closedByPrMerge": True,
    "taskAssign": True,
    "ruleMove": True,
    "via": {"kind": "oauth", "app": "claude"},
    "appFamily": "claude",
    "taskUrl": "/workspace/tasks/project/1/task/1",
    "url": "/workspace",
    "items": [{"title": "x"}],
    "bulk": True,
    "emoji": "x",
    "somethingElse": "x",
}


class SurfaceRowMeta(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.actor = self.user2
        self.recipient = self.user
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Shared",
            owner=self.recipient,
            project_system_user=self.recipient,
        )
        for member in (self.recipient, self.actor):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=member)
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="Shared",
            status="Open",
            assignee=self.recipient,
        )
        push = mock.patch("origin.services.webpush_dispatch.schedule_push_for_activities")
        self.push = push.start()
        self.addCleanup(push.stop)
        self.authenticate(self.actor)

    def post(self, url, key, meta, surface=5):
        body = {
            "surface_type": surface,
            "team_id": str(self.team.team_id),
            "entity_key": key,
            "meta": meta,
        }
        if url == MENTION_URL:
            body["newly_mentioned_user_ids"] = [str(self.recipient.id)]
        return self.client.post(url, body, format="json")

    def filed(self, res):
        """The one row the request filed, checked against what was answered and pushed."""
        self.assertEqual(res.status_code, 201, res.content)
        answered = res.json()["activities"]
        self.assertEqual(len(answered), 1, answered)
        row = Activity.objects.get(id=answered[0]["id"])
        (pushed,) = self.push.call_args.args[0]
        self.assertEqual(pushed.meta, row.meta)
        self.assertEqual(answered[0]["meta"], row.meta)
        return row

    def app_meta(self, **extra):
        """What genos-sockets sends for a task body (`utils/activity_emitter.py`)."""
        return {
            "firstLineContent": "Mentioned in the task body: Shared",
            "tsSent": "2026-01-01T00:00:00Z",
            "taskId": self.task.task_id,
            "projectId": self.project.project_id,
            "projectName": "Shared",
            "displayId": self.task.display_id,
            **extra,
        }

    def test_a_mention_row_holds_no_server_key_of_the_client(self):
        meta = self.app_meta(isCommentParticipant=True, **SERVER_KEYS)
        row = self.filed(self.post(MENTION_URL, f"task:{self.task.task_id}", meta))
        self.assertEqual(row.meta, self.app_meta())
        spec = _push_spec(row)
        self.assertEqual(spec["category"], "mention_task")
        self.assertIn("mentioned you", spec["title"])
        self.assertEqual(spec["body"], self.task.display_id)

    def test_a_comment_row_holds_no_server_key_of_the_client(self):
        meta = self.app_meta(isComment=True, **SERVER_KEYS)
        row = self.filed(self.post(COMMENT_URL, "comment-participant:1", meta))
        self.assertEqual(row.meta, self.app_meta(isComment=True, isCommentParticipant=True))
        spec = _push_spec(row)
        self.assertEqual(spec["category"], "comments")
        self.assertTrue(spec["title"].endswith(" commented"), spec["title"])

    def test_every_key_the_app_sends_for_a_note_is_kept(self):
        from origin.models.note.chat_note_models import ChatNoteMaster
        from origin.models.note.common_note_models import NotePermissionMaster
        from origin.views.utils.note_role import ROLE_EDITOR

        channel = Channel.objects.create(
            id="b2f7c1de-0000-4000-8000-000000000001",
            team=self.team,
            kind=ChannelKind.GM,
            title="Room",
            owner=self.actor,
        )
        note = ChatNoteMaster.objects.create(
            team=self.team,
            owner=self.actor,
            title="n",
            chat_type=2,
            channel=channel,
            is_thread=True,
            thread_root_id="b2f7c1de-0000-4000-8000-000000000002",
        )
        for user in (self.actor, self.recipient):
            NotePermissionMaster.objects.create(
                team=self.team,
                user=user,
                note_id=note.note_id,
                note_type=3,
                role_id=ROLE_EDITOR,
            )
        meta = {
            "firstLineContent": "Mentioned in the chat note: n",
            "tsSent": "2026-01-01T00:00:00Z",
            "isComment": True,
            "noteId": note.note_id,
            "noteType": 3,
            "noteTitle": "n",
            "chatType": 2,
            "chatId": "b2f7c1de-0000-4000-8000-000000000001",
            "threadId": "b2f7c1de-0000-4000-8000-000000000002",
        }
        row = self.filed(self.post(MENTION_URL, f"note:3:{note.note_id}", meta, surface=8))
        self.assertEqual(row.meta, meta)

    def test_a_row_under_a_task_key_names_that_task(self):
        for url in (MENTION_URL, COMMENT_URL):
            with self.subTest(url=url):
                Activity.objects.all().delete()
                meta = {"firstLineContent": "x", "projectId": self.project.project_id + 999}
                row = self.filed(self.post(url, f"task:{self.task.task_id}", meta))
                self.assertEqual(row.meta["taskId"], self.task.task_id)
                self.assertEqual(row.meta["projectId"], self.project.project_id)
                self.assertEqual(row.meta["displayId"], self.task.display_id)

    def test_a_row_under_a_task_key_is_listed_in_the_recipients_feed(self):
        row = self.filed(self.post(MENTION_URL, f"task:{self.task.task_id}", {}))
        self.authenticate(self.recipient)
        res = self.client.get("/api/v3/activities/", {"team_id": str(self.team.team_id)})
        self.assertEqual([a["id"] for a in res.json()["activities"]], [str(row.id)])
