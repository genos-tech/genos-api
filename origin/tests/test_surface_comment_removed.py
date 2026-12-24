"""A comment deleted on a note or a task body leaves the activity feed (MIP-3603).

`DELETE /api/v3/activities/surface-comment/` names the deleted comments, and the rows that
announced them (they hold the comment's first line) go.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model

from origin.models.chat.unified_models import Activity
from origin.models.common.team_models import TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase
from origin.views.utils.note_role import ROLE_EDITOR, ROLE_OWNER, ROLE_VIEWER

User = get_user_model()

COMMENT_URL = "/api/v3/activities/surface-comment/"
MENTION_URL = "/api/v3/activities/surface/"
FEED_URL = "/api/v3/activities/"
UNREAD_URL = "/api/v3/activities/unread/"


class Base(BaseAPITestCase):
    """`user` owns the note; `user2` edits it; `viewer` may only read it."""

    def setUp(self):
        super().setUp()
        self.viewer = User.objects.create_user(
            username="viewer", email="viewer@example.com", password="pw123456!"
        )
        TeamMembers.objects.create(team=self.team, attendee=self.viewer)
        self.note = self._note("Plan")

    def _note(self, title):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title=title, body=[]
        )
        for person, role in (
            (self.user, ROLE_OWNER),
            (self.user2, ROLE_EDITOR),
            (self.viewer, ROLE_VIEWER),
        ):
            NotePermissionMaster.objects.create(
                team=self.team, user=person, note_type=1, note_id=note.note_id, role_id=role
            )
        return note

    def _body(self, key, words, *, surface=6, meta=None, **extra):
        meta = meta or {"noteId": self.note.note_id, "noteType": 1}
        return {
            "surface_type": surface,
            "team_id": str(self.team.team_id),
            "entity_key": key,
            "meta": {**meta, "firstLineContent": words},
            **extra,
        }

    def _comment(self, author, comment_id, words, *, mention=(), **where):
        """What the editor sends for a new comment: the people it concerns, then its mentions."""
        self.authenticate(author)
        res = self.client.post(
            COMMENT_URL,
            self._body(
                f"comment-participant:{comment_id}",
                words,
                mentioned_user_ids=[str(u.id) for u in mention],
                **where,
            ),
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        if mention:
            body = self._body(
                f"comment:{comment_id}",
                words,
                newly_mentioned_user_ids=[str(u.id) for u in mention],
                removed_user_ids=[],
                **where,
            )
            body["meta"]["isComment"] = True
            res = self.client.post(MENTION_URL, body, format="json")
            self.assertEqual(res.status_code, 201, res.data)

    def _remove(self, person, *comment_ids, surface=6, meta=None, team=None):
        self.authenticate(person)
        return self.client.delete(
            COMMENT_URL,
            {
                "surface_type": surface,
                "team_id": str((team or self.team).team_id),
                "meta": meta if meta is not None else {"noteId": self.note.note_id},
                "comment_ids": list(comment_ids),
            },
            format="json",
        )

    def _words(self):
        return sorted(row.meta["firstLineContent"] for row in Activity.objects.all())


class NoteCommentRemovedTests(Base):
    def test_every_row_of_the_deleted_comment_goes(self):
        self._comment(self.user2, "c1", "secret plan", mention=[self.user])
        self._comment(self.user2, "c2", "kept")
        self.assertEqual(self._words().count("secret plan"), 2)

        res = self._remove(self.user2, "c1")

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(self._words(), ["kept", "kept"])

    def test_the_feed_and_the_unread_list_no_longer_have_its_words(self):
        self._comment(self.user2, "c1", "secret plan", mention=[self.user])
        self.authenticate(self.user)
        for url in (FEED_URL, UNREAD_URL):
            res = self.client.get(url, {"team_id": str(self.team.team_id)})
            self.assertIn("secret plan", res.content.decode(), url)

        self._remove(self.user2, "c1")

        self.authenticate(self.user)
        for url in (FEED_URL, UNREAD_URL):
            res = self.client.get(url, {"team_id": str(self.team.team_id)})
            self.assertEqual(res.status_code, 200, res.content)
            self.assertNotIn("secret plan", res.content.decode(), url)

    def test_a_mention_in_the_note_body_stays(self):
        self.authenticate(self.user2)
        body = self._body(
            f"note:1:{self.note.note_id}",
            "in the body",
            newly_mentioned_user_ids=[str(self.user.id)],
        )
        self.client.post(MENTION_URL, body, format="json")
        self._comment(self.user2, "c1", "secret plan")

        self._remove(self.user2, "c1")

        self.assertEqual(self._words(), ["in the body"])

    def test_the_owner_clears_a_comment_somebody_else_wrote(self):
        self._comment(self.user2, "c1", "secret plan")

        res = self._remove(self.user, "c1")

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(self._words(), [])

    def test_a_reader_clears_their_own_comment_and_no_other(self):
        self._comment(self.user2, "c1", "theirs")
        self._comment(self.viewer, "c2", "mine")

        res = self._remove(self.viewer, "c1", "c2")

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(self._words(), ["theirs", "theirs"])

    def test_only_the_named_notes_rows_go(self):
        other = self._note("Other")
        self._comment(self.user2, "c1", "on the plan")
        self._comment(self.user2, "c2", "elsewhere", meta={"noteId": other.note_id, "noteType": 1})

        self._remove(self.user2, "c1", "c2")

        self.assertEqual(self._words(), ["elsewhere", "elsewhere"])

    def test_a_person_who_cannot_open_the_note_gets_not_found(self):
        self._comment(self.user2, "c1", "secret plan")
        stranger = User.objects.create_user(
            username="stranger", email="stranger@example.com", password="pw123456!"
        )
        TeamMembers.objects.create(team=self.team, attendee=stranger)

        res = self._remove(stranger, "c1")

        self.assertEqual(res.status_code, 404, res.content)
        self.assertEqual(len(self._words()), 2)

    def test_a_person_outside_the_team_is_refused(self):
        self._comment(self.user2, "c1", "secret plan")
        outsider = User.objects.create_user(
            username="outsider", email="outsider@example.com", password="pw123456!"
        )

        res = self._remove(outsider, "c1")

        self.assertEqual(res.status_code, 403, res.content)
        self.assertEqual(len(self._words()), 2)

    def test_a_malformed_request_is_400(self):
        self.authenticate(self.user)
        good = {
            "surface_type": 6,
            "team_id": str(self.team.team_id),
            "meta": {"noteId": self.note.note_id},
            "comment_ids": ["c1"],
        }
        for field, value in (
            ("surface_type", 1),
            ("surface_type", "six"),
            ("team_id", ""),
            ("team_id", "not-a-uuid"),
            ("comment_ids", []),
            ("comment_ids", "c1"),
            ("comment_ids", [1]),
            ("comment_ids", ["c"] * 201),
        ):
            with self.subTest(field=field, value=value):
                res = self.client.delete(COMMENT_URL, {**good, field: value}, format="json")
                self.assertEqual(res.status_code, 400, res.content)


class TaskBodyCommentRemovedTests(Base):
    def setUp(self):
        super().setUp()
        project = ProjectMaster.objects.create(
            team=self.team, project_name="Apollo", owner=self.user
        )
        for person in (self.user, self.user2):
            ProjectMembers.objects.create(team=self.team, project=project, attendee=person)
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=project,
            title="Ship",
            reporter=self.user,
            assignee=self.user,
        )
        self.meta = {"taskId": self.task.task_id}

    def test_its_rows_go_for_anyone_who_can_open_the_task(self):
        self._comment(self.user2, "c1", "secret plan", surface=5, meta=self.meta)
        self.assertEqual(self._words(), ["secret plan"])

        res = self._remove(self.user, "c1", surface=5, meta=self.meta)

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(self._words(), [])

    def test_a_person_without_the_task_gets_not_found(self):
        self._comment(self.user2, "c1", "secret plan", surface=5, meta=self.meta)

        res = self._remove(self.viewer, "c1", surface=5, meta=self.meta)

        self.assertEqual(res.status_code, 404, res.content)
        self.assertEqual(self._words(), ["secret plan"])
