"""A surface activity row names a task only when the person who files it may name it: a task of
the team that they can open, or the task of the task note the row is about. Otherwise the row is
filed with no `taskId`, `displayId` or `projectId`."""

from __future__ import annotations

from unittest import mock

from django.contrib.auth import get_user_model

from origin.models.chat.unified_models import Activity
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services.note_comment_notify import notify_note_comment
from origin.services.webpush_dispatch import _push_spec
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import ROLE_EDITOR

User = get_user_model()
MENTION_URL = "/api/v3/activities/surface/"
COMMENT_URL = "/api/v3/activities/surface-comment/"
TASK_KEYS = ("taskId", "displayId", "projectId")
# surface type -> note type
NOTE_SURFACES = {6: 1, 7: 2, 8: 3}


class SurfaceRowBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.actor = self.user2
        self.recipient = self.user
        self.project, self.task = self.make_task(self.team, "Shared", members=[self.actor])
        self.closed_project, self.closed_task = self.make_task(self.team, "Closed", members=[])
        stranger = User.objects.create_user(username="s", email="s@example.com", password="x")
        self.other_team = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=stranger
        )
        TeamMembers.objects.create(team=self.other_team, attendee=stranger)
        _, self.other_team_task = self.make_task(self.other_team, "Theirs", members=[stranger])
        self.comment_id = 0
        push = mock.patch("origin.services.webpush_dispatch.schedule_push_for_activities")
        self.push = push.start()
        self.addCleanup(push.stop)

    def make_task(self, team, name, members):
        owner = members[0] if team != self.team else self.recipient
        project = ProjectMaster.objects.create(
            team=team, project_name=name, owner=owner, project_system_user=owner
        )
        for member in {owner, *members}:
            ProjectMembers.objects.create(team=team, project=project, attendee=member)
        task = TaskMaster.objects.create(team=team, project=project, title=name, status="Open")
        return project, task

    def make_note(self, surface, task=None):
        """A note of this surface that both the actor and the recipient can open."""
        if surface == 6:
            note = PersonalNoteMaster.objects.create(team=self.team, owner=self.actor, title="n")
        elif surface == 7:
            task = task or self.task
            note = TaskNoteMaster.objects.create(
                team=self.team, project=task.project, task=task, owner=self.actor, title="n"
            )
        else:
            note = ChatNoteMaster.objects.create(
                team=self.team, owner=self.actor, title="n", chat_type=2, is_thread=False
            )
        for user in (self.actor, self.recipient):
            NotePermissionMaster.objects.create(
                team=self.team,
                user=user,
                note_id=note.note_id,
                note_type=NOTE_SURFACES[surface],
                role_id=ROLE_EDITOR,
            )
        return note

    def post(self, url, surface, key, meta):
        self.authenticate(self.actor)
        body = {
            "surface_type": surface,
            "team_id": str(self.team.team_id),
            "entity_key": key,
            "meta": meta,
        }
        if url == MENTION_URL:
            body["newly_mentioned_user_ids"] = [str(self.recipient.id)]
        return self.client.post(url, body, format="json")

    def next_key(self, url):
        self.comment_id += 1
        kind = "comment" if url == MENTION_URL else "comment-participant"
        return f"{kind}:{self.comment_id}"

    def filed(self, res):
        """The `meta` of the one row the request filed, as stored, as answered (what the live
        event carries) and as handed to the push."""
        self.assertEqual(res.status_code, 201, res.content)
        answered = res.json()["activities"]
        self.assertEqual(len(answered), 1, answered)
        row = Activity.objects.get(id=answered[0]["id"])
        (pushed,) = self.push.call_args.args[0]
        self.assertEqual(pushed.meta, row.meta)
        self.assertEqual(answered[0]["meta"], row.meta)
        return row

    def assert_names_no_task(self, row):
        self.assertEqual({k: row.meta[k] for k in TASK_KEYS if k in row.meta}, {})
        spec = _push_spec(row)
        self.assertNotIn("/task", spec["url"])
        # Nothing of the task: a mention says only that it is in a note, a comment says nothing.
        self.assertEqual(spec["body"], "" if "commented" in spec["title"] else "In a note")

    def assert_names(self, row, task):
        self.assertEqual(row.meta["taskId"], task.task_id)
        self.assertEqual(row.meta["displayId"], task.display_id)
        self.assertEqual(row.meta["projectId"], task.project_id)

    def note_cases(self):
        for url in (MENTION_URL, COMMENT_URL):
            for surface in NOTE_SURFACES:
                yield url, surface, self.make_note(surface)


class SurfaceRowTask(SurfaceRowBase):
    def test_a_note_row_leaves_out_a_task_of_another_team(self):
        for url, surface, note in self.note_cases():
            with self.subTest(url=url, surface=surface):
                meta = {"noteId": note.note_id, "taskId": self.other_team_task.task_id}
                row = self.filed(self.post(url, surface, self.next_key(url), meta))
                self.assert_names_no_task(row)
                self.assertEqual(row.meta["noteId"], note.note_id)

    def test_a_note_row_leaves_out_a_task_the_actor_cannot_open(self):
        for url, surface, note in self.note_cases():
            with self.subTest(url=url, surface=surface):
                meta = {"noteId": note.note_id, "taskId": self.closed_task.task_id}
                row = self.filed(self.post(url, surface, self.next_key(url), meta))
                self.assert_names_no_task(row)

    def test_the_task_fields_sent_with_such_a_task_are_left_out_too(self):
        note = self.make_note(7)
        for url in (MENTION_URL, COMMENT_URL):
            with self.subTest(url=url):
                meta = {
                    "noteId": note.note_id,
                    "taskId": self.other_team_task.task_id,
                    "displayId": "ABC-1",
                    "projectId": self.other_team_task.project_id,
                }
                row = self.filed(self.post(url, 7, self.next_key(url), meta))
                self.assert_names_no_task(row)

    def test_a_note_row_names_a_task_the_actor_can_open(self):
        for url, surface, note in self.note_cases():
            with self.subTest(url=url, surface=surface):
                meta = {"noteId": note.note_id, "taskId": str(self.task.task_id)}
                row = self.filed(self.post(url, surface, self.next_key(url), meta))
                self.assert_names(row, self.task)

    def test_the_display_id_and_project_of_a_row_are_those_of_its_task(self):
        for url, surface, note in self.note_cases():
            with self.subTest(url=url, surface=surface):
                meta = {
                    "noteId": note.note_id,
                    "taskId": self.task.task_id,
                    "displayId": "ABC-1",
                    "projectId": self.other_team_task.project_id,
                }
                row = self.filed(self.post(url, surface, self.next_key(url), meta))
                self.assert_names(row, self.task)

    def test_a_row_that_names_no_task_keeps_no_display_id(self):
        for url, surface, note in self.note_cases():
            with self.subTest(url=url, surface=surface):
                meta = {"noteId": note.note_id, "displayId": "ABC-1"}
                row = self.filed(self.post(url, surface, self.next_key(url), meta))
                self.assertNotIn("displayId", row.meta)

    def test_a_task_note_row_keeps_its_project_when_the_note_has_no_task(self):
        note = TaskNoteMaster.objects.create(
            team=self.team, project=self.project, owner=self.actor, title="n"
        )
        NotePermissionMaster.objects.create(
            team=self.team,
            user=self.recipient,
            note_id=note.note_id,
            note_type=2,
            role_id=ROLE_EDITOR,
        )
        meta = {"noteId": note.note_id, "projectId": self.project.project_id}
        row = self.filed(self.post(MENTION_URL, 7, self.next_key(MENTION_URL), meta))
        self.assertEqual(row.meta["projectId"], self.project.project_id)

    def test_a_deleted_task_is_not_named_on_its_note(self):
        note = self.make_note(7, task=self.closed_task)
        self.closed_task.is_deleted = True
        self.closed_task.save()
        meta = {"noteId": note.note_id, "taskId": self.closed_task.task_id}
        row = self.filed(self.post(MENTION_URL, 7, self.next_key(MENTION_URL), meta))
        self.assert_names_no_task(row)

    def test_a_value_that_is_not_a_task_number_names_no_task(self):
        note = self.make_note(6)
        values = ["abc", self.other_team_task.task_id + 0.5, True, [1], {"id": 1}, 10**30]
        for url in (MENTION_URL, COMMENT_URL):
            for value in values:
                with self.subTest(url=url, value=value):
                    meta = {"noteId": note.note_id, "taskId": value}
                    row = self.filed(self.post(url, 6, self.next_key(url), meta))
                    self.assert_names_no_task(row)

    def test_a_task_note_row_names_the_notes_own_task(self):
        """A note can be shared with someone who is not on its task's project."""
        note = self.make_note(7, task=self.closed_task)
        for url in (MENTION_URL, COMMENT_URL):
            with self.subTest(url=url):
                meta = {"noteId": note.note_id, "taskId": self.closed_task.task_id}
                row = self.filed(self.post(url, 7, self.next_key(url), meta))
                self.assert_names(row, self.closed_task)

    def test_the_notes_own_task_is_of_the_team_too(self):
        note = self.make_note(7, task=self.other_team_task)
        meta = {"noteId": note.note_id, "taskId": self.other_team_task.task_id}
        row = self.filed(self.post(MENTION_URL, 7, self.next_key(MENTION_URL), meta))
        self.assert_names_no_task(row)

    def test_a_note_comment_made_by_an_ai_app_names_the_notes_own_task(self):
        note = self.make_note(7, task=self.closed_task)
        with mock.patch("origin.services.realtime_push.push_activities"):
            created = notify_note_comment(
                note, note_type=2, actor_id=str(self.actor.id), comment_id="c1", text="hi"
            )
        self.assertEqual(created, 1)
        self.assert_names(Activity.objects.get(recipient=self.recipient), self.closed_task)

    def test_a_task_body_row_needs_a_task_the_actor_can_open(self):
        for url in (MENTION_URL, COMMENT_URL):
            for task in (self.closed_task, self.other_team_task):
                with self.subTest(url=url, task=task.title):
                    res = self.post(url, 5, self.next_key(url), {"taskId": task.task_id})
                    self.assertEqual(res.status_code, 404)
        self.assertFalse(Activity.objects.exists())

    def test_a_task_body_task_is_of_the_team_its_project_belongs_to(self):
        task = TaskMaster.objects.create(
            team=self.team,
            project=self.other_team_task.project,
            title="Elsewhere",
            status="Open",
            assignee=self.actor,
        )
        ProjectMembers.objects.create(
            team=self.other_team, project=task.project, attendee=self.actor
        )
        for url in (MENTION_URL, COMMENT_URL):
            with self.subTest(url=url):
                res = self.post(url, 5, self.next_key(url), {"taskId": task.task_id})
                self.assertEqual(res.status_code, 404)
        self.assertFalse(Activity.objects.exists())

    def test_a_task_body_key_does_not_take_another_value_as_its_task(self):
        for url in (MENTION_URL, COMMENT_URL):
            for value in (self.other_team_task.task_id + 0.5, "abc"):
                with self.subTest(url=url, value=value):
                    res = self.post(url, 5, f"task:{self.task.task_id}", {"taskId": value})
                    self.assertEqual(res.status_code, 404)
        self.assertFalse(Activity.objects.exists())

    def test_a_task_body_row_names_its_task(self):
        # A comment reaches the task's holders.
        self.task.assignee = self.recipient
        self.task.save()
        for url in (MENTION_URL, COMMENT_URL):
            with self.subTest(url=url):
                meta = {"taskId": self.task.task_id}
                row = self.filed(self.post(url, 5, self.next_key(url), meta))
                self.assert_names(row, self.task)
