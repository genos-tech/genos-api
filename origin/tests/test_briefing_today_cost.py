"""The Today page reads nothing it does not show (MIP-3854).

The request was slow for a member with a lot of work. Most of its time went into reading whole
rows for thousands of tasks, task history and note versions: the task's body, the description an agent's
rewrite kept on its history row, the text of a note. None of it is on the page. These tests keep
those columns out of the queries and keep the answer as it was.
"""

from __future__ import annotations

import re
from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import MessageMention
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskComments, TaskDependency
from origin.services import briefing
from origin.tests.test_briefing import BriefingBase

URL = "/api/v2/briefing/today/"


def paragraphs(text):
    return [{"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}]}]


def chip_to(task_id):
    chip = {"type": "hashTask", "props": {"taskId": str(task_id)}}
    return [{"type": "paragraph", "content": [chip]}]


# The columns that hold what a task or a note says. No line of the page shows any of them.
UNSHOWN = [
    f'"origin_taskmaster"."{name}"'
    for name in ("content", "custom_field_values", "links", "mentioned_user_ids")
] + [f'"{model._meta.db_table}"."body"' for model in (NoteVersionMaster, TaskNoteMaster)]


# Taking the task chips out of a body in Postgres sends back the chips only, never the text. The
# week's roll-up does that for the days before today (`item_activity.fill_forward`).
CHIPS_ONLY = re.compile(r"""jsonb_path_query_array\("\w+"\."\w+", '[^']*'\)""")


def selected(sql):
    """The SELECT list of a query, without the reads of the chips."""
    return CHIPS_ONLY.sub("", sql.split(" FROM ")[0])


class TodayReadsNoBodies(BriefingBase):
    def setUp(self):
        super().setUp()
        self.client.credentials()
        self.client.force_authenticate(user=self.user)
        self.user.timezone = "UTC"
        self.user.save(update_fields=["timezone"])

    def seed(self):
        """A task in every list of the page, with a body, and a rewrite that kept the old one."""
        today = timezone.now().date()
        content = paragraphs("THE BODY NOBODY ASKED FOR")
        late = self.make_task("Late", due_date=today - timedelta(days=1), content=content)
        given = self.make_task(
            "Given away", reporter=self.user, assignee=self.user2, content=content
        )
        self.activity(
            late,
            self.user2,
            action="description_edited",
            old=paragraphs("THE BODY THAT WAS REPLACED"),
            new=None,
            at=self.ago(minutes=5),
            previousBodyKept=True,
        )
        self.activity(given, self.user2, at=self.ago(minutes=4))
        self.comment(late, self.user2, at=self.ago(minutes=3))
        # Another task blocks the late one, and a comment there names it.
        blocker = self.make_task("Blocker", assignee=self.user2, content=content)
        TaskDependency.objects.create(blocked_task=late, blocker_task=blocker)
        chip = self.comment(blocker, self.user2, at=self.ago(minutes=2))
        TaskComments.objects.filter(pk=chip.pk).update(comment_body=chip_to(late.task_id))
        # A colleague edited a note on the late task.
        note = TaskNoteMaster.objects.create(
            team=self.team,
            project=late.project,
            owner=self.user,
            task=late,
            title="Notes on it",
            body=paragraphs("WHAT THE NOTE SAYS"),
        )
        version = NoteVersionMaster.objects.create(
            team=self.team,
            note_type=2,
            note_id=note.note_id,
            version_no=1,
            editor=self.user2,
            title=note.title,
            body=note.body,
        )
        NoteVersionMaster.objects.filter(pk=version.pk).update(ts_updated_at=self.ago(minutes=1))
        return late, given

    def test_nothing_it_does_not_show_is_read_and_the_answer_holds(self):
        self.check_reads_and_answer()

    def test_the_same_when_what_happened_was_yesterday(self):
        # As in a run just after midnight: the page also rolls yesterday up (MIP-4295).
        self.now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        queries = self.check_reads_and_answer()
        self.assertTrue(
            [q for q in queries if CHIPS_ONLY.search(q["sql"])], "yesterday was not rolled up"
        )

    def check_reads_and_answer(self):
        late, given = self.seed()
        with CaptureQueriesContext(connection) as captured:
            res = self.client.get(
                URL, {"team_id": str(self.team.team_id), "since": self.ago(hours=1).isoformat()}
            )

        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual([t["taskId"] for t in body["overdue"]], [late.task_id])
        self.assertEqual([t["taskId"] for t in body["delegated"]], [given.task_id])
        changed = {c["taskId"]: c for c in body["changed"]["items"] if c.get("taskId")}
        self.assertEqual(set(changed), {late.task_id, given.task_id})
        self.assertNotIn("THE BODY", res.content.decode())
        for column in UNSHOWN:
            reading = [
                q["sql"]
                for q in captured.captured_queries
                if q["sql"].startswith("SELECT") and column in selected(q["sql"])
            ]
            self.assertEqual(reading, [], f"{column} was read")
        return captured.captured_queries

    def test_more_edited_notes_ask_no_more_questions(self):
        late, _given = self.seed()
        params = {"team_id": str(self.team.team_id), "since": self.ago(hours=1).isoformat()}

        def edited_note(k):
            note = TaskNoteMaster.objects.create(
                team=self.team,
                project=late.project,
                owner=self.user2,
                task=late,
                title=f"Theirs {k}",
                body=[],
            )
            NoteVersionMaster.objects.create(
                team=self.team,
                note_type=2,
                note_id=note.note_id,
                version_no=1,
                editor=self.user2,
                title=note.title,
                body=[],
            )

        def ask():
            with CaptureQueriesContext(connection) as captured:
                body = self.client.get(URL, params).json()
            notes = [c for c in body["changed"]["items"] if c["type"] == "note"]
            return len(captured), notes

        edited_note(0)
        ask()  # the first request writes what later ones only read
        few, notes = ask()
        self.assertTrue(notes)
        for k in range(1, 11):
            edited_note(k)
        many, more = ask()
        self.assertGreater(len(more), len(notes))
        self.assertEqual(many, few)

    def test_a_history_row_keeps_every_value_but_a_replaced_body(self):
        late, _given = self.seed()
        rows = briefing.history_rows(TaskActivity.objects.filter(task_id__in=[late.task_id]))
        by_action = {r.action_type: r for r in rows}
        self.assertIsNone(by_action["description_edited"].old_value)
        self.assertEqual(by_action["description_edited"].metadata, {"previousBodyKept": True})
        # A read of history must not touch what is stored.
        kept = TaskActivity.objects.get(pk=by_action["description_edited"].pk)
        self.assertEqual(kept.old_value, paragraphs("THE BODY THAT WAS REPLACED"))

        self.activity(late, self.user2, old="Open", new="Closed", at=self.ago(minutes=1))
        status = TaskActivity.objects.filter(
            action_type="status_changed", task_id=late.task_id
        ).order_by("pk")
        stored = list(status.values_list("old_value", "new_value"))
        self.assertIn(("Open", "Closed"), stored)
        # One query: the column left unread is never fetched row by row afterwards.
        with self.assertNumQueries(1):
            rows = briefing.history_rows(status)
            self.assertEqual([(r.old_value, r.new_value) for r in rows], stored)


class AMentionIsAnsweredByTheNewestWordThere(BriefingBase):
    """The reply check asks for the caller's newest message per chat and thread."""

    def mention(self, channel, at, root=None):
        row = self.message(channel, self.user2, "@testuser?", root=root, at=at)
        MessageMention.objects.create(message=row, mentioned_user=self.user)
        return row

    def waiting(self):
        return [m["message_id"] for m in self.brief()["waiting_on_me"]["mentions"]]

    def test_only_a_later_message_in_the_same_place_answers(self):
        channel = self.channel([self.user, self.user2])
        root = self.message(channel, self.user2, "thread", at=self.ago(hours=20))
        other = self.message(channel, self.user2, "another", at=self.ago(hours=20))
        self.message(channel, self.user, "earlier", at=self.ago(hours=10))
        self.message(channel, self.user, "earlier", root=root, at=self.ago(hours=10))
        top = self.mention(channel, self.ago(hours=5))
        threaded = self.mention(channel, self.ago(hours=5), root=root)
        elsewhere = self.mention(channel, self.ago(hours=4), root=other)
        self.assertEqual(
            sorted(self.waiting()), sorted(str(m.id) for m in (top, threaded, elsewhere))
        )

        self.message(channel, self.user, "answer", root=root, at=self.ago(hours=2))
        self.message(channel, self.user, "older again", root=root, at=self.ago(hours=15))
        self.assertEqual(sorted(self.waiting()), sorted(str(m.id) for m in (top, elsewhere)))

        self.message(channel, self.user, "answer", at=self.ago(hours=1))
        self.assertEqual(self.waiting(), [str(elsewhere.id)])
