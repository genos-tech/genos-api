"""The briefing reads each thing once and only what it uses (MIP-3854).

Each saving here is a second way of getting an answer that already had one, so each is pinned
against the first: counting a day's events finds what telling them finds, the page's half of the
blockers is that half, and nothing remembered for one request is seen by the next.
"""

from __future__ import annotations

from unittest import mock

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from origin.models.common.team_models import TeamMembers
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.task.task_delivery_models import TaskDelivery
from origin.models.task.task_models import (
    TaskCommentMentionFact,
    TaskCommentReactionFact,
    TaskDependency,
)
from origin.search_engine.agent.label_acl import LabelAccess
from origin.search_engine.agent.tools.get_my_blockers import GET_MY_BLOCKERS, blocked_on_me
from origin.services import item_activity, item_lines, read_scope, task_ancestry
from origin.tests.test_item_lines import LineBase, body_with, chip, text_inline


class ReadScope(SimpleTestCase):
    def setUp(self):
        self.loaded = 0

    def load(self):
        self.loaded += 1
        return self.loaded

    def test_nothing_is_remembered_outside_a_read(self):
        self.assertEqual([read_scope.once("k", self.load), read_scope.once("k", self.load)], [1, 2])

    def test_one_read_loads_once_and_the_next_read_loads_again(self):
        with read_scope.reading():
            self.assertEqual(read_scope.once("k", self.load), 1)
            with read_scope.reading():
                self.assertEqual(read_scope.once("k", self.load), 1)
            self.assertEqual(read_scope.once("k", self.load), 1)
        with read_scope.reading():
            self.assertEqual(read_scope.once("k", self.load), 2)

    def test_a_failed_read_forgets_too(self):
        with self.assertRaises(RuntimeError), read_scope.reading():
            read_scope.once("k", self.load)
            raise RuntimeError("boom")
        self.assertEqual(read_scope.once("k", self.load), 2)


class CountingFindsWhatTellingFinds(LineBase):
    """`read_events(words=False)` makes no text; the events and their columns are the same."""

    def setUp(self):
        super().setUp()
        self.task = self.make_task()
        self.chat = self.channel([self.user, self.user2])

    def seed(self):
        task = self.task
        second = self.make_task("Second")
        hidden = self.hidden_task()
        self.activity(task, self.user2, 1)
        self.activity(task, None, 2)
        self.activity(task, self.user, 3, action="description_edited", old=None, new=None)
        self.activity(task, self.user2, 4, action="sprint_changed")
        self.activity(
            task, self.user2, 4, action="assignee_changed", old=None, new=str(self.user.id)
        )
        own = self.comment(task, self.user2, 5, text="hello")
        self.comment(second, self.user, 6, body=body_with(chip(task.task_id)))
        self.comment(hidden, self.user2, 7, body=body_with(chip(task.task_id)))
        self.comment(task, self.user2, 8, deleted=True)
        TaskCommentMentionFact.objects.create(
            task=task, comment_id=own.comment_id, mentioned_user=self.user
        )
        TaskCommentReactionFact.objects.create(
            team=self.team,
            task=task,
            comment_id=own.comment_id,
            reaction_id=1,
            reaction_emoji="👍",
            sender=self.user,
        )
        TaskCommentReactionFact.objects.all().update(ts_created_at=self.at(9))
        TaskDelivery.objects.create(
            team=self.team,
            task=task,
            created_by=self.user,
            repo_owner="genos-tech",
            repo_name="x",
            pr_url="https://github.com/genos-tech/x/pull/1",
            pr_number=1,
            pr_title="A change",
            state="merged",
            source="manual",
            merged_at=self.at(10),
        )
        note = self.task_note(task)
        self.version(2, note, self.user2, 11, body=body_with(text_inline("words")))
        self.version(2, note, self.user2, 12, body=body_with(chip(second.task_id)))
        mine = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="Mine", body=[]
        )
        self.version(1, mine, self.user, 13, body=body_with(chip(task.task_id)))
        theirs = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user2, title="Private", body=[]
        )
        self.version(1, theirs, self.user2, 14, body=body_with(chip(task.task_id)))
        root = self.message(self.chat, self.user2, 15, text="thread")
        self.link_thread(task, root)
        self.message(self.chat, self.user, 16, text="reply", root=root)
        self.message(self.chat, self.user2, 17, body=body_with(chip(second.task_id)))
        for t in (task, second):
            t.refresh_from_db()
        return {task.task_id: task, second.task_id: second}

    def read(self, tasks, words):
        found, capped = item_lines.read_events(
            self.ctx, LabelAccess(self.ctx), tasks, self.since, self.until, words=words
        )
        me = str(self.user.id)
        return (
            {
                task_id: sorted(
                    (
                        e.sort_key(),
                        e.source,
                        str(e.actor or ""),
                        e.automated,
                        e.via,
                        e.what,
                        item_activity.classify(e, me) or "",
                    )
                    for e in events
                )
                for task_id, events in found.items()
            },
            capped,
            found,
        )

    def test_the_same_events_in_the_same_columns(self):
        tasks = self.seed()
        told, told_capped, _ = self.read(tasks, True)
        counted, counted_capped, events = self.read(tasks, False)
        self.assertEqual(counted, told)
        self.assertEqual(counted_capped, told_capped)
        self.assertIn("assigned_to_you", {row[5] for rows in told.values() for row in rows})
        sources = {row[1] for rows in told.values() for row in rows}
        self.assertEqual(
            sources, {"activity", "comment", "reaction", "delivery", "note", "message"}
        )
        self.assertEqual([e.text for found in events.values() for e in found if e.text], [])

    def test_counting_makes_no_names_and_reads_no_mentions(self):
        tasks = self.seed()
        with CaptureQueriesContext(connection) as captured:
            self.read(tasks, False)
        sql = " ".join(q["sql"] for q in captured.captured_queries)
        self.assertNotIn("origin_messagemention", sql)
        self.assertNotIn("origin_taskcommentmentionfact", sql)


class AFailedReadIsNotRemembered(LineBase):
    def setUp(self):
        super().setUp()
        self.task = self.make_task()

    def test_tasks_are_asked_again_after_a_failed_read(self):
        access = LabelAccess(self.ctx, remember_tasks=True)
        with mock.patch.object(access, "_read_tasks", side_effect=RuntimeError("timeout")):
            with self.assertRaises(RuntimeError):
                access.tasks([self.task.task_id], listing=True)
        found = access.tasks([self.task.task_id], listing=True)
        self.assertEqual(set(found), {self.task.task_id})

    def test_a_project_is_asked_again_after_a_failed_read(self):
        def fail(execute, sql, params, many, context):
            raise RuntimeError("timeout")

        project, team = self.task.project_id, self.team.team_id
        with read_scope.reading():
            with connection.execute_wrapper(fail), self.assertRaises(RuntimeError):
                task_ancestry.project_rows([project], team)
            rows = task_ancestry.project_rows([project], team)
        self.assertIn(self.task.task_id, [row[0] for row in rows])


class ThePageHalfOfTheBlockers(LineBase):
    def setUp(self):
        super().setUp()
        self.task = self.make_task()

    def test_it_is_the_tools_blocked_on_me(self):
        blocker = self.make_task("Blocker", assignee=self.user2)
        waiting = self.make_task("Waits")
        TaskDependency.objects.create(blocked_task=self.task, blocker_task=blocker)
        TaskDependency.objects.create(blocked_task=waiting, blocker_task=self.task)
        full = GET_MY_BLOCKERS.run({}, self.ctx)
        self.assertTrue(full["blocked_on_me"] and full["blocking_others"])
        self.assertEqual(blocked_on_me(self.ctx), full["blocked_on_me"])


class AListedTaskIsReadOnce(LineBase):
    def setUp(self):
        super().setUp()
        self.task = self.make_task()

    def test_only_when_asked_for_and_only_what_may_be_opened(self):
        hidden = self.hidden_task()
        ids = [self.task.task_id, hidden.task_id]
        access = LabelAccess(self.ctx, remember_tasks=True)
        self.assertEqual(set(access.tasks(ids, listing=True)), {self.task.task_id})
        with self.assertNumQueries(0):
            found = access.tasks(ids, listing=True)
            self.assertEqual(found[self.task.task_id].display_id, self.task.display_id)
        # The next object, and so the next request, asks again.
        type(self.task).objects.filter(pk=self.task.pk).update(is_deleted=True)
        again = LabelAccess(self.ctx, remember_tasks=True)
        self.assertEqual(again.tasks(ids, listing=True), {})

    def test_by_default_every_call_reads(self):
        access = LabelAccess(self.ctx)
        access.tasks([self.task.task_id], listing=True)
        type(self.task).objects.filter(pk=self.task.pk).update(title="Renamed")
        found = access.tasks([self.task.task_id], listing=True)
        self.assertEqual(found[self.task.task_id].title, "Renamed")


class AncestryRowsAreReadOncePerProject(LineBase):
    def setUp(self):
        super().setUp()
        self.task = self.make_task()

    def test_both_readers_share_one_read_and_each_gets_its_own_rows(self):
        project = self.task.project_id
        other = self.make_task("Another team's row")
        stranger = type(self.team).objects.create(team_name="Elsewhere", owner=self.user2)
        TeamMembers.objects.create(team=stranger, attendee=self.user2)
        type(other).objects.filter(pk=other.pk).update(team=stranger)
        with read_scope.reading():
            with self.assertNumQueries(1):
                every = task_ancestry.project_rows([project], self.team.team_id)
                ours = task_ancestry.project_rows([project], self.team.team_id, own_team_only=True)
        ids = [row[0] for row in ours]
        self.assertIn(self.task.task_id, ids)
        self.assertNotIn(other.task_id, ids)
        self.assertIn(other.task_id, [row[0] for row in every])

    def test_a_later_read_sees_the_change(self):
        with mock.patch.object(read_scope, "once", wraps=read_scope.once) as once:
            task_ancestry.project_rows([self.task.project_id], self.team.team_id)
        self.assertTrue(once.called)
        type(self.task).objects.filter(pk=self.task.pk).update(is_deleted=True)
        rows = task_ancestry.project_rows([self.task.project_id], self.team.team_id)
        self.assertNotIn(self.task.task_id, [row[0] for row in rows])
