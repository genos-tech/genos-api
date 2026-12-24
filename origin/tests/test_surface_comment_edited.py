"""A comment edited on a note or a task body shows its current first line (MIP-3659).

`PATCH /api/v3/activities/surface-comment/` rewrites the line on the rows that announced the
comment. It pages nobody: no new row, no push, and read rows stay read. A feed sync carries the
rewritten row to a client that already holds it.
"""

from __future__ import annotations

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone

from origin.models.chat.unified_models import Activity
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services.v3_activity import _surface_comment_rows
from origin.tests.test_surface_comment_removed import (
    COMMENT_URL,
    FEED_URL,
    MENTION_URL,
    UNREAD_URL,
    Base,
)

User = get_user_model()


class EditBase(Base):
    def _edit(self, person, comment_id, line, *, surface=6, meta=None, team=None):
        self.authenticate(person)
        return self._patch(
            {
                "surface_type": surface,
                "team_id": str((team or self.team).team_id),
                "meta": meta if meta is not None else {"noteId": self.note.note_id},
                "comment_id": comment_id,
                "first_line": line,
            }
        )

    def _patch(self, payload):
        """Sent as ASCII JSON, so a lone surrogate travels as its escape, as a client sends it."""
        return self.client.patch(COMMENT_URL, json.dumps(payload), content_type="application/json")

    def _feed(self, person, **params):
        self.authenticate(person)
        res = self.client.get(FEED_URL, {"team_id": str(self.team.team_id), **params})
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def _lines(self, feed):
        return sorted(row["meta"]["firstLineContent"] for row in feed["activities"])


class NoteCommentEditedTests(EditBase):
    def test_every_row_of_the_comment_takes_the_new_line(self):
        self._comment(self.user2, "c1", "old line", mention=[self.user])
        self._comment(self.user2, "c2", "kept")

        res = self._edit(self.user2, "c1", "new line")

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(self._words().count("new line"), 2)
        self.assertNotIn("old line", self._words())
        self.assertEqual(self._words().count("kept"), 2)

    def test_the_feed_and_the_unread_list_show_the_new_line(self):
        self._comment(self.user2, "c1", "old line", mention=[self.user])

        self._edit(self.user2, "c1", "new line")

        self.authenticate(self.user)
        for url in (FEED_URL, UNREAD_URL):
            res = self.client.get(url, {"team_id": str(self.team.team_id)})
            self.assertEqual(res.status_code, 200, res.content)
            self.assertIn("new line", res.content.decode(), url)
            self.assertNotIn("old line", res.content.decode(), url)

    def test_an_edit_tells_nobody_again(self):
        self._comment(self.user2, "c1", "old line", mention=[self.user])
        Activity.objects.filter(recipient=self.user).update(is_read=True)
        before = sorted(Activity.objects.values_list("id", "is_read", "ts_created_at"))

        with (
            patch("origin.services.webpush_dispatch.schedule_push_for_activities") as push,
            patch("origin.services.realtime_push.push_activities") as live,
        ):
            res = self._edit(self.user2, "c1", "new line")

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(
            sorted(Activity.objects.values_list("id", "is_read", "ts_created_at")), before
        )
        push.assert_not_called()
        live.assert_not_called()

    def test_the_rest_of_the_rows_meta_stays(self):
        self._comment(self.user2, "c1", "old line")
        before = Activity.objects.filter(recipient=self.user).get().meta

        self._edit(self.user2, "c1", "new line")

        after = Activity.objects.filter(recipient=self.user).get().meta
        self.assertEqual(
            {k: after.get(k) for k in before}, {**before, "firstLineContent": "new line"}
        )

    def test_nobody_rewrites_a_comment_somebody_else_wrote(self):
        self._comment(self.user2, "c1", "theirs")

        for person in (self.user, self.viewer):
            res = self._edit(person, "c1", "not theirs")
            self.assertEqual(res.status_code, 204, res.content)

        self.assertEqual(self._words(), ["theirs", "theirs"])

    def test_a_reader_rewrites_their_own_comment(self):
        self._comment(self.viewer, "c1", "mine")

        self._edit(self.viewer, "c1", "mine, edited")

        self.assertEqual(self._words(), ["mine, edited", "mine, edited"])

    def test_only_the_named_notes_rows_change(self):
        other = self._note("Other")
        self._comment(self.user2, "c1", "elsewhere", meta={"noteId": other.note_id, "noteType": 1})

        self._edit(self.user2, "c1", "new line")

        self.assertEqual(self._words(), ["elsewhere", "elsewhere"])

    def test_a_mention_in_the_note_body_keeps_its_line(self):
        self.authenticate(self.user2)
        body = self._body(
            f"note:1:{self.note.note_id}",
            "in the body",
            newly_mentioned_user_ids=[str(self.user.id)],
        )
        self.client.post(MENTION_URL, body, format="json")

        self._edit(self.user2, "c1", "new line")

        self.assertEqual(self._words(), ["in the body"])

    def test_a_very_long_line_is_cut(self):
        self._comment(self.user2, "c1", "old line")

        res = self._edit(self.user2, "c1", "x" * 5000)

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual({len(line) for line in self._words()}, {2000})

    def test_a_line_may_be_empty(self):
        self._comment(self.user2, "c1", "old line")

        res = self._edit(self.user2, "c1", "")

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(self._words(), ["", ""])

    def test_characters_the_database_cannot_keep_are_left_out(self):
        self._comment(self.user2, "c1", "old line")

        res = self._edit(self.user2, "c1", "a\x00b\ud800c")

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(self._words(), ["abc", "abc"])

    def test_the_time_of_an_edit_is_the_time_of_its_write(self):
        self._comment(self.user2, "c1", "old line")
        read_at = []

        def rows(**kwargs):
            found = _surface_comment_rows(**kwargs)
            read_at.append(timezone.now().timestamp())
            return found

        with patch("origin.services.v3_activity._surface_comment_rows", rows):
            self._edit(self.user2, "c1", "new line")

        for row in Activity.objects.all():
            self.assertGreaterEqual(row.meta["lineEditedTs"], read_at[0])

    def test_a_person_who_cannot_open_the_note_gets_not_found(self):
        self._comment(self.user2, "c1", "old line")
        NotePermissionMaster.objects.filter(user=self.user2, note_id=self.note.note_id).delete()

        res = self._edit(self.user2, "c1", "new line")

        self.assertEqual(res.status_code, 404, res.content)
        self.assertEqual(self._words(), ["old line", "old line"])

    def test_a_person_outside_the_team_is_refused(self):
        self._comment(self.user2, "c1", "old line")
        outsider = User.objects.create_user(
            username="outsider", email="outsider@example.com", password="pw123456!"
        )

        res = self._edit(outsider, "c1", "new line")

        self.assertEqual(res.status_code, 403, res.content)
        self.assertEqual(self._words(), ["old line", "old line"])

    def test_a_malformed_request_is_400(self):
        self.authenticate(self.user)
        good = {
            "surface_type": 6,
            "team_id": str(self.team.team_id),
            "meta": {"noteId": self.note.note_id},
            "comment_id": "c1",
            "first_line": "words",
        }
        for field, value in (
            ("surface_type", 1),
            ("surface_type", "six"),
            ("team_id", ""),
            ("team_id", "not-a-uuid"),
            ("comment_id", ""),
            ("comment_id", 1),
            ("comment_id", ["c1"]),
            ("comment_id", "c\x00"),
            ("comment_id", "c\ud800"),
            ("first_line", None),
            ("first_line", 1),
            ("first_line", ["words"]),
        ):
            with self.subTest(field=field, value=value):
                res = self._patch({**good, field: value})
                self.assertEqual(res.status_code, 400, res.content)


class EditedRowSyncTests(EditBase):
    """A client that already holds the row hears of the edit on its next sync."""

    def setUp(self):
        super().setUp()
        self._comment(self.user2, "c1", "old line")
        self._comment(self.user2, "c2", "kept")
        self.since = timezone.now().isoformat()

    def test_a_sync_serves_the_edited_row_again(self):
        self.assertEqual(self._feed(self.user, since=self.since)["activities"], [])

        self._edit(self.user2, "c1", "new line")

        for flags in ({}, {"read_state": "1"}):
            with self.subTest(flags=flags):
                feed = self._feed(self.user, since=self.since, **flags)
                self.assertEqual(self._lines(feed), ["new line"])

    def test_a_later_sync_does_not_serve_it_again(self):
        self._edit(self.user2, "c1", "new line")

        later = timezone.now().isoformat()

        self.assertEqual(self._feed(self.user, since=later)["activities"], [])

    def test_an_edit_that_changes_nothing_serves_nothing(self):
        self._edit(self.user2, "c1", "old line")

        self.assertEqual(self._feed(self.user, since=self.since)["activities"], [])

    def test_a_later_page_of_the_sync_serves_it_too(self):
        self._edit(self.user2, "c1", "new line")
        self._comment(self.user2, "c3", "newer")

        with patch("origin.views.chat.activity_views_v3._MAX_ROWS", 1):
            first = self._feed(self.user, since=self.since)
            second = self._feed(self.user, since=self.since, cursor=first["next_cursor"])

        self.assertEqual(self._lines(first), ["newer"])
        self.assertEqual(self._lines(second), ["new line"])

    def test_a_note_the_person_lost_is_not_served(self):
        self._edit(self.user2, "c1", "new line")
        NotePermissionMaster.objects.filter(user=self.viewer, note_id=self.note.note_id).delete()

        feed = self._feed(self.viewer, since=self.since)

        self.assertEqual(feed["activities"], [])
        self.assertEqual(len(feed["tombstones"]), 2)


class TaskBodyCommentEditedTests(EditBase):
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

    def test_the_writer_rewrites_their_comments_line(self):
        self._comment(self.user2, "c1", "old line", surface=5, meta=self.meta)

        res = self._edit(self.user2, "c1", "new line", surface=5, meta=self.meta)

        self.assertEqual(res.status_code, 204, res.content)
        self.assertEqual(self._words(), ["new line"])

    def test_a_person_without_the_task_gets_not_found(self):
        self._comment(self.user2, "c1", "old line", surface=5, meta=self.meta)

        res = self._edit(self.viewer, "c1", "new line", surface=5, meta=self.meta)

        self.assertEqual(res.status_code, 404, res.content)
        self.assertEqual(self._words(), ["old line"])
