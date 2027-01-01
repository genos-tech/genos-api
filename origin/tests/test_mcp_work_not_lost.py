"""Work that is lost or not noticed, through the MCP endpoint, on invented work: open tasks under
a closed parent (MIP-4247), a ticked checklist line (MIP-4252), a "check again" date (MIP-4216)
and the decision a new task goes against (MIP-4242)."""

from __future__ import annotations

import os
from datetime import timedelta
from importlib import import_module
from unittest import mock

from django.db import connection
from django.utils import timezone

from origin.models.chat.todo_models import ToDoItem, ToDoItemReminder
from origin.models.common.agent_call_models import AgentCall
from origin.models.common.api_key_models import ApiKey
from origin.models.common.inbox_models import InboxItems
from origin.models.note.common_note_models import NoteTag, NoteTagLink
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.version_note_models import NoteVersionMaster
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import checklist_ticks, note_tags, pr_merge_comment, todo_reminders
from origin.tests.test_mcp_open_work import OpenWorkBase
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, NOTE_TYPE_TASK

PR = "https://github.com/acme/app/pull/7"


class Base(OpenWorkBase):
    def _ok(self, tool, args):
        res = self._result(self._call(tool, args))
        self.assertFalse(res["isError"], res["content"][0]["text"])
        return res["structuredContent"]

    def _entry(self, body, kind):
        return next((s for s in body.get("suggestions", []) if s["kind"] == kind), None)

    def _comments(self, task):
        rows = TaskComments.objects.filter(task=task).order_by("comment_id")
        return [str(row.comment_body) for row in rows]


class HiddenOpenWorkTests(Base):
    def setUp(self):
        super().setUp()
        self.parent = self._task("Print run", milestone=None)
        self.child = self._task("Order paper", parent_task_id=self.parent.task_id, milestone=None)
        self.grandchild = self._task(
            "Pick weight", parent_task_id=self.child.task_id, milestone=None
        )
        done = self._task("Old proof", "Closed", parent_task_id=self.parent.task_id, milestone=None)
        # Out of sight before the close: not news.
        self._task("Under the old proof", parent_task_id=done.task_id, milestone=None)

    def _named(self, body):
        entry = self._entry(body, "hidden_open_work")
        return None if entry is None else [c["title"] for c in entry["candidates"]]

    def test_closing_a_parent_names_the_open_work_under_it(self):
        body = self._ok("update_task", {"task_id": self.parent.task_id, "status": "Closed"})
        self.assertEqual(self._named(body), ["Order paper", "Pick weight"])
        message = self._entry(body, "hidden_open_work")["message"]
        self.assertIn("2 tasks are open under what is now Closed", message)

    def test_rejecting_says_rejected_and_a_second_close_says_nothing(self):
        body = self._ok("update_task", {"task_id": self.parent.task_id, "status": "Rejected"})
        self.assertIn("now Rejected", self._entry(body, "hidden_open_work")["message"])
        body = self._ok("update_task", {"task_id": self.parent.task_id, "status": "Closed"})
        self.assertIsNone(self._named(body))

    def test_a_leaf_and_an_open_status_say_nothing(self):
        for task, status in ((self.grandchild, "Closed"), (self.parent, "Pending")):
            body = self._ok("update_task", {"task_id": task.task_id, "status": status})
            self.assertIsNone(self._named(body))

    def test_a_batch_does_not_name_what_it_closed_itself(self):
        rows = [
            {"task_id": t.task_id, "status": "Closed", "rationale": "Shipped."}
            for t in (self.parent, self.child)
        ]
        body = self._ok("update_tasks_bulk", {"updates": rows})
        self.assertEqual(self._named(body), ["Pick weight"])

    def test_closing_a_milestone_names_its_open_tasks(self):
        milestone = self._milestone("Flyers")
        self._task("Fold", milestone=milestone)
        body = self._ok(
            "manage_milestone",
            {"action": "update", "milestone_id": milestone.milestone_id, "status": "Closed"},
        )
        self.assertEqual(self._named(body), ["Fold"])

    def test_the_merge_comment_lists_work_at_any_depth(self):
        TaskMaster.objects.filter(task_id=self.parent.task_id).update(status="Closed")
        self.assertTrue(
            pr_merge_comment.post_merge_comment(
                self.parent, owner="acme", repo="app", number=7, title="Print", pr_url=PR
            )
        )
        (said,) = self._comments(self.parent)
        self.assertIn("Open sub-tasks (2)", said)
        self.assertIn("drop out of open lists", said)
        # Only what is directly under it is named; deeper work is counted.
        self.assertIn(str(self.child.display_id), said)
        self.assertNotIn(str(self.grandchild.display_id), said)
        self.assertIn("and 1 more", said)

    def test_list_tasks_can_leave_out_what_a_parent_closed(self):
        TaskMaster.objects.filter(task_id=self.parent.task_id).update(status="Closed")
        args = {"project_id": self.project.project_id, "status": ["Open"], "limit": 50}
        shown = {r["title"] for r in self._ok("list_tasks", args)["tasks"]}
        self.assertIn("Order paper", shown)
        hidden = self._ok("list_tasks", {**args, "hide_closed_by_ancestor": True})
        left = {r["title"] for r in hidden["tasks"]}
        self.assertEqual(shown - left, {"Order paper", "Pick weight", "Under the old proof"})


class CheckAgainTests(Base):
    def setUp(self):
        super().setUp()
        self.waits = self._task("Order paper", "WIP")
        self.day = self.today + timedelta(days=10)

    def _update(self, **args):
        return self._ok("update_task", {"task_id": self.waits.task_id, **args})

    def _pending(self, **args):
        return self._update(
            status="Pending",
            reason="The printer has not answered.",
            check_again=self.day.isoformat(),
            **args,
        )

    def _todos(self, **over):
        return ToDoItem.objects.filter(group__user=self.user, **over)

    def test_a_to_do_a_reminder_and_the_date_on_the_task(self):
        body = self._pending()
        self.assertEqual(
            body["check_again"], {"date": self.day.isoformat(), "todo": "added", "reminder": True}
        )
        (item,) = self._todos()
        self.assertEqual(item.group.local_date, self.day)
        self.assertTrue(item.title.startswith("Check again: "), item.title)
        self.assertEqual(item.notes[0]["id"], f"genos-check-again:{self.waits.task_id}")
        self.assertIn(f"/task/{self.waits.task_id}", str(item.notes[0]))
        self.assertEqual(ToDoItemReminder.objects.filter(item=item).count(), 1)
        (said,) = self._comments(self.waits)
        self.assertIn(f"Check again: {self.day.isoformat()}.", said)

    def test_a_new_date_moves_the_one_to_do_and_says_so_on_the_task(self):
        self._pending()
        later = self.day + timedelta(days=5)
        body = self._update(check_again=later.isoformat())
        self.assertEqual(body["check_again"]["todo"], "moved")
        (item,) = self._todos()
        self.assertEqual(item.group.local_date, later)
        pending = ToDoItemReminder.objects.filter(
            item=item, cancelled_at__isnull=True, fired_at__isnull=True
        )
        self.assertEqual(pending.count(), 1)
        self.assertIn(f"Check again: {later.isoformat()}.", self._comments(self.waits)[-1])

    def test_the_same_date_again_adds_nothing(self):
        self._pending()
        body = self._update(check_again=self.day.isoformat())
        self.assertEqual(body["check_again"]["todo"], "unchanged")
        self.assertEqual(self._todos().count(), 1)
        self.assertEqual(len(self._comments(self.waits)), 1)

    def test_resuming_ticks_the_to_do(self):
        self._pending()
        self._update(status="WIP", reason="The printer answered.")
        (item,) = self._todos()
        self.assertTrue(item.is_completed)
        self.assertFalse(
            ToDoItemReminder.objects.filter(item=item, cancelled_at__isnull=True).exists()
        )

    def test_the_reminder_fires_while_the_task_waits(self):
        self._pending()
        self.assertTrue(todo_reminders.fire(ToDoItemReminder.objects.get()))
        self.assertEqual(InboxItems.objects.filter(receiver=self.user).count(), 1)

    def test_a_task_resumed_in_the_app_reminds_nobody(self):
        self._pending()
        TaskMaster.objects.filter(task_id=self.waits.task_id).update(status="Closed")
        self.assertFalse(todo_reminders.fire(ToDoItemReminder.objects.get()))
        self.assertFalse(InboxItems.objects.filter(receiver=self.user).exists())
        self.assertTrue(self._todos().get().is_completed)

    def test_a_made_up_to_do_learns_nothing_about_a_task_it_may_not_read(self):
        hidden = ProjectMaster.objects.create(
            team=self.team,
            project_name="Secret",
            code="SEC",
            owner=self.user2,
            project_system_user=self.user2,
        )
        theirs = self._task(
            "Theirs",
            "Closed",
            project=hidden,
            milestone=None,
            assignee=None,
            reporter_id=self.user2.id,
        )
        self._pending()
        item = self._todos().get()
        item.notes = [{**item.notes[0], "id": f"genos-check-again:{theirs.task_id}"}]
        item.save()
        self.assertTrue(todo_reminders.fire(ToDoItemReminder.objects.get()))
        self.assertFalse(self._todos().get().is_completed)

    def test_a_date_that_cannot_be_used_never_stops_the_change(self):
        body = self._update(
            status="Pending",
            reason="Waits.",
            check_again=(self.today - timedelta(days=1)).isoformat(),
        )
        self.assertEqual(body["status"], "Pending")
        self.assertIn("no reminder was set", self._entry(body, "check_again")["message"])
        self.assertFalse(self._todos().exists())

    def test_on_a_task_that_does_not_wait_nothing_is_set(self):
        body = self._update(check_again=self.day.isoformat())
        self.assertIn("this one is WIP", self._entry(body, "check_again")["message"])
        self.assertFalse(self._todos().exists())
        self.assertEqual(self._comments(self.waits), [])

    def test_not_a_date_is_refused_before_anything_is_written(self):
        text, is_error = self._tool_text(
            self._call(
                "update_task",
                {"task_id": self.waits.task_id, "status": "Pending", "check_again": "Friday"},
            )
        )
        self.assertTrue(is_error, text)
        self.waits.refresh_from_db()
        self.assertEqual(self.waits.status, "WIP")

    def test_no_date_is_required(self):
        body = self._update(status="Pending", reason="Waits.")
        self.assertNotIn("check_again", body)
        self.assertFalse(self._todos().exists())


class RelatedDecisionTests(Base):
    TITLE = "Refuse adding members to archived projects"

    def setUp(self):
        super().setUp()
        note_tags.ensure_default_tags(self.team.team_id)
        self.tag = NoteTag.objects.get(team=self.team, default_key="decision")
        self.wanted = self._tagged(
            "Decision: archived project allows access management, refuses content changes"
        )
        for title in (
            "Decision: the huddle camera background is blurred by default",
            "Decision: reminders go to the Inbox once",
            "Decision: posters are printed on recycled paper",
            "Decision: members are told of a new project by email",
            "Decision: a project keeps its members when it is renamed",
            "Decision: members may leave a project at any time",
            "Decision: the project list shows members as pictures",
        ):
            self._tagged(title)  # "member" and "project" are common words here, as in real use

    def _tagged(self, title):
        note = self._decision(title)
        NoteTagLink.objects.create(tag=self.tag, note_type=NOTE_TYPE_TASK, note_id=note.note_id)
        return note

    def _ids(self, rows):
        return [row["note_id"] for row in rows]

    def test_a_new_task_names_the_decision_it_goes_against(self):
        body = self._ok("create_task", {"project_id": self.project.project_id, "title": self.TITLE})
        found = self._entry(body, "decisions")["candidates"]
        self.assertEqual(self._ids(found), [self.wanted.note_id])

    def test_a_plan_names_it_once(self):
        body = self._ok(
            "create_task_plan",
            {
                "project_id": self.project.project_id,
                "tasks": [{"title": self.TITLE}, {"title": "Archived project refuses uploads"}],
            },
        )
        found = self._entry(body, "decisions")["candidates"]
        self.assertEqual(self._ids(found), [self.wanted.note_id])

    def test_an_unrelated_task_names_none(self):
        body = self._ok(
            "create_task", {"project_id": self.project.project_id, "title": "Order new ink"}
        )
        self.assertIsNone(self._entry(body, "decisions"))

    def test_someone_elses_private_decision_is_not_named(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user2, title="Decision: archived project members refused"
        )
        NoteTagLink.objects.create(tag=self.tag, note_type=NOTE_TYPE_PERSONAL, note_id=note.note_id)
        body = self._ok("create_task", {"project_id": self.project.project_id, "title": self.TITLE})
        found = self._entry(body, "decisions")["candidates"]
        self.assertEqual(self._ids(found), [self.wanted.note_id])

    def test_the_first_read_names_it_and_a_later_one_does_not(self):
        task = self._task(self.TITLE)
        with mock.patch.dict(os.environ, {"AGENT_CALL_LOG": "1"}):
            first = self._ok("get_task", {"task_id": task.task_id})
            self.assertEqual(self._ids(first["related_decisions"]["notes"]), [self.wanted.note_id])
            AgentCall.objects.all().delete()
            AgentCall.objects.create(
                user=self.user,
                team=self.team,
                credential_kind="api_key",
                credential_id=str(ApiKey.objects.get(user=self.user).id),
                app_family="other",
                run_id="r1",
                tool="get_task",
                op="read",
                outcome="ok",
                targets=[{"type": "task", "id": str(task.task_id)}],
            )
            again = self._ok("get_task", {"task_id": task.task_id})
        self.assertNotIn("related_decisions", again)


def _line(block_id, task, text="Huddle: sound both ways", ticked=False, under=""):
    child = {
        "id": f"{block_id}-under",
        "type": "paragraph",
        "content": [{"type": "text", "text": under, "styles": {}}],
        "children": [],
    }
    return {
        "id": block_id,
        "type": "checkListItem",
        "props": {"checked": ticked},
        "content": [
            {"type": "text", "text": f"{text} ", "styles": {}},
            {
                "type": "hashTask",
                "props": {"taskId": str(task.task_id), "displayId": str(task.display_id)},
            },
        ],
        "children": [child] if under else [],
    }


class TickedLineTests(Base):
    def setUp(self):
        super().setUp()
        self.waits = self._task("Try the huddle", "Pending")
        self.note = self._decision("iPhone checklist")

    def _save(self, block, person=True, note=None, code=NOTE_TYPE_TASK):
        note = note or self.note
        body = [block]
        type(note).objects.filter(note_id=note.note_id).update(body=body)
        number = NoteVersionMaster.objects.filter(note_id=note.note_id, note_type=code).count() + 1
        NoteVersionMaster.objects.create(
            team=self.team,
            note_type=code,
            note_id=note.note_id,
            version_no=number,
            editor=self.user,
            body=body,
            via=None if person else {"kind": "api_key"},
        )

    def _read(self):
        return self._ok("get_task", {"task_id": self.waits.task_id})

    def test_the_lookup_uses_the_indexes_of_the_migration(self):
        """The query must repeat the indexed expression, or every recent note is read again
        (MIP-4288)."""
        migration = import_module("origin.migrations.0365_note_task_chip_ids_idx")
        self.assertEqual(
            checklist_ticks.CHIP_TASK_IDS_SQL.format(column="x"),
            migration.CHIP_TASK_IDS.format(column="x"),
        )
        for name, table in migration.INDEXES:
            ids = checklist_ticks.CHIP_TASK_IDS_SQL.format(column=f'"{table}"."body"')
            with self.subTest(table=table), connection.cursor() as cursor:
                cursor.execute("SET LOCAL enable_seqscan = off")
                cursor.execute(
                    f'EXPLAIN SELECT 1 FROM "{table}" WHERE {ids} @> %s::jsonb', ['["1"]']
                )
                self.assertIn(name, "\n".join(row[0] for row in cursor.fetchall()))

    def test_a_chip_that_holds_the_id_as_a_number_is_found_too(self):
        before, after = _line("a", self.waits), _line("a", self.waits, ticked=True)
        for line in (before, after):
            line["content"][1]["props"]["taskId"] = self.waits.task_id
        self._save(before, person=False)
        self._save(after)
        (row,) = self._read()["ticked_lines"]
        self.assertTrue(row["ticked"])

    def test_a_tick_by_a_person_is_shown_with_who_and_when(self):
        self._save(_line("a", self.waits), person=False)
        self._save(_line("a", self.waits, ticked=True))
        (row,) = self._read()["ticked_lines"]
        self.assertTrue(row["ticked"])
        self.assertEqual(row["by"], self.user.username)
        self.assertEqual((row["note_type"], row["note_id"]), ("task", self.note.note_id))
        self.assertIn("sound both ways", row["line"])
        self.assertTrue(row["at"])
        self.waits.refresh_from_db()
        self.assertEqual(self.waits.status, "Pending")

    def test_a_rewrite_with_new_block_ids_keeps_the_tick(self):
        self._save(_line("a", self.waits), person=False)
        self._save(_line("a", self.waits, ticked=True))
        self._save(_line("new-id", self.waits, ticked=True), person=False)
        self.assertEqual(len(self._read()["ticked_lines"]), 1)

    def test_a_line_reworded_as_it_is_ticked_is_still_seen(self):
        self._save(_line("a", self.waits), person=False)
        self._save(_line("a", self.waits, text="Huddle: sound both ways, yes", ticked=True))
        (row,) = self._read()["ticked_lines"]
        self.assertTrue(row["ticked"])

    def test_words_written_under_a_line_are_shown(self):
        self._save(_line("a", self.waits), person=False)
        self._save(_line("a", self.waits, under="No sound on the speaker"))
        (row,) = self._read()["ticked_lines"]
        self.assertNotIn("ticked", row)
        self.assertIn("No sound on the speaker", row["under"])

    def test_what_an_ai_app_added_is_not_credited_to_the_person(self):
        self._save(_line("a", self.waits), person=False)
        self._save(_line("a", self.waits, ticked=True))
        self._save(_line("a", self.waits, ticked=True, under="Checked all four"), person=False)
        (row,) = self._read()["ticked_lines"]
        self.assertTrue(row["ticked"])
        self.assertNotIn("under", row)

    def test_other_peoples_private_notes_do_not_crowd_mine_out(self):
        mine = PersonalNoteMaster.objects.create(team=self.team, owner=self.user, title="Mine")
        self._save(_line("a", self.waits), note=mine, code=NOTE_TYPE_PERSONAL)
        self._save(_line("a", self.waits, ticked=True), note=mine, code=NOTE_TYPE_PERSONAL)
        for n in range(checklist_ticks.MAX_NOTES + 2):
            theirs = PersonalNoteMaster.objects.create(
                team=self.team, owner=self.user2, title=f"Theirs {n}"
            )
            self._save(_line("a", self.waits), note=theirs, code=NOTE_TYPE_PERSONAL)
        (row,) = self._read()["ticked_lines"]
        self.assertEqual(row["note_id"], mine.note_id)

    def test_a_line_born_ticked_or_ticked_by_an_ai_app_is_not_news(self):
        self._save(_line("a", self.waits, ticked=True, under="Done in build 5"))
        self.assertNotIn("ticked_lines", self._read())
        self._save(_line("b", self.waits, text="Camera"), person=False)
        self._save(_line("b", self.waits, text="Camera", ticked=True), person=False)
        self.assertNotIn("ticked_lines", self._read())

    def test_a_finished_task_and_anothers_private_note_show_nothing(self):
        private = PersonalNoteMaster.objects.create(team=self.team, owner=self.user2, title="Mine")
        self._save(_line("a", self.waits), note=private, code=NOTE_TYPE_PERSONAL)
        self._save(_line("a", self.waits, ticked=True), note=private, code=NOTE_TYPE_PERSONAL)
        self.assertNotIn("ticked_lines", self._read())
        self._save(_line("a", self.waits))
        self._save(_line("a", self.waits, ticked=True))
        TaskMaster.objects.filter(task_id=self.waits.task_id).update(status="Closed")
        self.assertNotIn("ticked_lines", self._read())

    def test_my_own_private_checklist_counts(self):
        mine = PersonalNoteMaster.objects.create(team=self.team, owner=self.user, title="Mine")
        self._save(_line("a", self.waits), note=mine, code=NOTE_TYPE_PERSONAL)
        self._save(_line("a", self.waits, ticked=True), note=mine, code=NOTE_TYPE_PERSONAL)
        (row,) = self._read()["ticked_lines"]
        self.assertEqual(row["note_type"], "personal")

    def test_a_tick_after_my_last_read_is_a_change(self):
        self._save(_line("a", self.waits), person=False)
        with mock.patch.dict(os.environ, {"AGENT_CALL_LOG": "1"}):
            AgentCall.objects.create(
                user=self.user,
                team=self.team,
                credential_kind="api_key",
                credential_id=str(ApiKey.objects.get(user=self.user).id),
                app_family="other",
                run_id="r1",
                tool="get_task",
                op="read",
                outcome="ok",
                targets=[{"type": "task", "id": str(self.waits.task_id)}],
                ts=timezone.now() - timedelta(hours=1),
            )
            self._save(_line("a", self.waits, ticked=True))
            body = self._read()
        self.assertTrue(body["ticked_lines"][0]["new"])
        self.assertEqual(body["changed_since_your_last_read"]["state"], "changes")
