"""`get_open_work` (MIP-4215), through the MCP endpoint, on invented work."""

from __future__ import annotations

import json
from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.common.team_models import TeamMembers
from origin.models.note.common_note_models import NoteTag, NoteTagLink
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneFolder, MilestoneMaster
from origin.models.task.task_delivery_models import TaskDelivery
from origin.models.task.task_models import TaskComments, TaskDependency, TaskMaster
from origin.search_engine.agent.tools.blocknote_md import markdown_to_blocks
from origin.services.user_time import today_for_user_id
from origin.tests.test_mcp_endpoint import McpBase

HANDOFF = """**1. Why it waits:** the printer has not answered, and the sample is still with them.
**2. Who:** Sam. **3. What:** choose the paper and answer by number.
**4. When:** check again {day}. **5. Next:** the order goes out."""


class OpenWorkBase(McpBase):
    def setUp(self):
        super().setUp()
        self._key()
        self.today = today_for_user_id(self.user.id)
        self.folder = MilestoneFolder.objects.create(
            team=self.team, project=self.project, name="Launch"
        )
        self.milestone = self._milestone("Posters")

    def _milestone(self, title, folder=True, status="WIP"):
        milestone = MilestoneMaster.objects.create(
            team=self.team,
            project=self.project,
            title=title,
            status=status,
            folder=self.folder if folder else None,
        )
        backing = self._task(title, milestone=milestone, is_milestone=True, status=status)
        milestone.task = backing
        milestone.save()
        return milestone

    def _task(self, title, status="Open", assignee="me", **extra):
        self.number = getattr(self, "number", 100) + 1
        extra.setdefault("milestone", getattr(self, "milestone", None))
        extra.setdefault("project", self.project)
        return TaskMaster.objects.create(
            team=self.team,
            title=title,
            status=status,
            reporter=self.user,
            assignee=self.user if assignee == "me" else assignee,
            project_task_number=self.number,
            **extra,
        )

    def _comment(self, task, markdown, sender="me"):
        number = TaskComments.objects.filter(task=task).count() + 1
        return TaskComments.objects.create(
            task=task,
            sender=self.user if sender == "me" else sender,
            comment_id=number,
            comment_body=markdown_to_blocks(markdown),
        )

    def _decision(self, title, project=None):
        return TaskNoteMaster.objects.create(
            team=self.team, project=project or self.project, owner=self.user, title=title
        )

    def _open_work(self, **args):
        args = args or {"milestone_id": self.milestone.milestone_id}
        text, is_error = self._tool_text(self._call("get_open_work", args))
        self.assertFalse(is_error, text)
        self.text = text
        return json.loads(text[text.index("\n{") + 1 :])

    def _rows(self, body):
        """`{title: row}` over every milestone group."""
        rows = {}
        for group in body["milestones"]:
            for row in group.get("tasks", []):
                rows[row["task"].split("](")[0].split(" ", 1)[1]] = row
        return rows


class OpenWorkTests(OpenWorkBase):
    def test_the_newest_hand_off_and_what_came_after_it(self):
        task = self._task("Order paper", "Pending")
        self._comment(task, HANDOFF.format(day="2029-01-01"))
        self._comment(task, HANDOFF.format(day="2031-05-05"))
        self._comment(task, "The printer rang: Friday.")
        self._comment(task, "**Genos** (automatic note): merged.", sender=None)
        row = self._rows(self._open_work())["Order paper"]
        self.assertIn("Why: the printer has not answered", row["handoff"])
        self.assertIn("check again 2031-05-05", row["handoff"])
        self.assertIn("1 later, last", row["newer"])
        self.assertIn("The printer rang", row["newer"])
        self.assertNotIn("wrong", row)
        self.assertIn("/task/", row["task"])

    def test_a_newer_hand_off_with_other_labels_replaces_the_older_one(self):
        task = self._task("Order paper", "Pending")
        self._comment(task, HANDOFF.format(day="2031-01-01"))
        self._comment(
            task,
            "**Hand-off, 2031-02-02 (agent b).**\n\n1. **Why it waits:** the ink.\n"
            f"2. **{self.user.username}, now:** order it.\n3. **Closes it:** it arrives.",
        )
        row = self._rows(self._open_work())["Order paper"]
        self.assertIn("Why: the ink.", row["handoff"])
        self.assertIn(f"{self.user.username}, now: order it.", row["handoff"])
        self.assertNotIn("printer", row["handoff"])
        self.assertNotIn("newer", row)
        self.assertNotIn("wrong", row)

    def test_a_titled_hand_off_with_no_labels_is_shown_as_written(self):
        task = self._task("Order paper", "Pending")
        self._comment(task, HANDOFF.format(day="2031-01-01"))
        self._comment(task, "**Hand-off** (agent b). The sample is in the blue drawer.")
        row = self._rows(self._open_work())["Order paper"]
        self.assertIn("The sample is in the blue drawer.", row["handoff"])
        self.assertNotIn("printer", row["handoff"])
        self.assertNotIn("wrong", row)

    def test_a_later_comment_moves_the_check_date_on_but_never_back(self):
        moved = self._task("Moved on", "Pending")
        self._comment(moved, HANDOFF.format(day=(self.today - timedelta(days=3)).isoformat()))
        self._comment(moved, f"Check again: {self.today + timedelta(days=3)}.")
        told = self._task("Told about", "Pending")
        self._comment(told, HANDOFF.format(day=(self.today - timedelta(days=3)).isoformat()))
        self._comment(told, f"The check on {self.today - timedelta(days=2)} found nothing.")
        rows = self._rows(self._open_work())
        self.assertNotIn("wrong", rows["Moved on"])
        self.assertIn("passed", " ".join(rows["Told about"]["wrong"]))

    def test_a_status_reason_after_the_hand_off_is_shown(self):
        task = self._task("Order paper", "Pending")
        self._comment(task, HANDOFF.format(day="2031-05-05"))
        self._comment(task, "Status: Pending → WIP: Sam sent the sample.")
        row = self._rows(self._open_work())["Order paper"]
        self.assertIn("Sam sent the sample", row["newer"])

    def test_a_blocker_under_a_closed_milestone_blocks_nothing(self):
        closed = self._milestone("Old", status="Closed")
        blocker = self._task("Left over", milestone=closed)
        waits = self._task("Waits", "Blocked")
        TaskDependency.objects.create(
            team=self.team, blocker_task=blocker, blocked_task=waits, created_by=self.user
        )
        TaskMaster.objects.filter(task_id=waits.task_id).update(status="Blocked")
        row = self._rows(self._open_work())["Waits"]
        self.assertIn("Blocked, but no open task blocks it", row["wrong"])

    def test_none_found_is_said_with_the_status_reason(self):
        task = self._task("Order paper", "Pending")
        self._comment(task, "Status: WIP → Pending: waiting for the sample.")
        row = self._rows(self._open_work())["Order paper"]
        self.assertTrue(row["handoff"].startswith("none found; status reason "), row["handoff"])
        self.assertIn("waiting for the sample", row["handoff"])
        self.assertEqual(row["wrong"], ["Pending with no hand-off"])

    def test_a_hand_off_under_many_later_comments_is_still_found(self):
        task = self._task("Order paper", "Pending")
        self._comment(task, HANDOFF.format(day="2031-05-05"))
        for number in range(12):
            self._comment(task, f"Note {number}.")
        row = self._rows(self._open_work())["Order paper"]
        self.assertIn("check again 2031-05-05", row["handoff"])
        self.assertIn("12 later, last", row["newer"])

    def test_the_three_things_a_restart_found_by_luck(self):
        merged = self._task("Terms", "Pending")
        self._comment(merged, "**Who:** Sam. **Next:** merged: close this.")
        for number in (1, 2):
            TaskDelivery.objects.create(
                team=self.team,
                task=merged,
                repo_owner="o",
                repo_name="r",
                branch=f"b{number}",
                pr_number=number,
                state="merged",
                merged_at=timezone.now() - timedelta(days=3),
                source="webhook",
            )
        self._task("Release block", due_date=self.today - timedelta(days=1))
        self._decision("Decision: design rounds pause")
        body = self._open_work()
        rows = self._rows(body)
        self.assertIn("all 2 pull requests are merged", rows["Terms"]["wrong"][0])
        self.assertEqual(
            rows["Release block"]["wrong"],
            [f"due date {self.today - timedelta(days=1)} passed, not started"],
        )
        self.assertIn("design rounds pause", body["decisions"]["notes"][0])

    def test_an_open_or_unread_pull_request_is_not_all_merged(self):
        task = self._task("Terms", "Pending")
        for number, state in ((1, "merged"), (2, "unknown")):
            TaskDelivery.objects.create(
                team=self.team,
                task=task,
                repo_owner="o",
                repo_name="r",
                branch=f"b{number}",
                pr_number=number,
                state=state,
                source="manual",
            )
        self.assertNotIn("merged", json.dumps(self._rows(self._open_work())["Terms"]["wrong"]))

    def test_flags_and_their_near_misses(self):
        passed = self._task("Passed", "Pending")
        self._comment(passed, HANDOFF.format(day=self.today - timedelta(days=1)))
        today = self._task("Today", "Pending")
        self._comment(today, HANDOFF.format(day=self.today))
        later = self._task("Later", "Pending", due_date=self.today)
        self._comment(later, HANDOFF.format(day=self.today + timedelta(days=1)))
        self._task("Nobody", assignee=None)
        self._task("Stuck", "Blocked")
        blocker = self._task("Blocker", "WIP")
        waits = self._task("Waits")
        TaskDependency.objects.create(
            team=self.team, blocker_task=blocker, blocked_task=waits, created_by=self.user
        )
        held = self._task("Held", "Blocked")
        TaskDependency.objects.create(
            team=self.team, blocker_task=blocker, blocked_task=held, created_by=self.user
        )
        # A dependency turns an Open task Blocked; somebody set this one Open again.
        TaskMaster.objects.filter(task_id=waits.task_id).update(status="Open")
        rows = self._rows(self._open_work())
        self.assertEqual(
            rows["Passed"]["wrong"], [f"check date {self.today - timedelta(days=1)} passed"]
        )
        self.assertEqual(rows["Today"]["wrong"], ["check date is today"])
        self.assertNotIn("wrong", rows["Later"])
        self.assertEqual(rows["Nobody"]["wrong"], ["nobody assigned"])
        self.assertEqual(
            rows["Stuck"]["wrong"],
            ["Blocked, but no open task blocks it", "Blocked with no hand-off"],
        )
        self.assertEqual(rows["Waits"]["wrong"], ["Open, but waits for an open task"])
        self.assertIn("Blocker", rows["Waits"]["waits_for"][0])
        self.assertNotIn("wrong", rows["Held"])

    def test_a_blocker_of_another_project_is_not_named(self):
        other = ProjectMaster.objects.create(
            team=self.team, project_name="Vault", owner=self.user2, project_system_user=self.user2
        )
        secret = self._task("Quiet acquisition", project=other, milestone=None)
        waits = self._task("Waits", "Blocked")
        TaskDependency.objects.create(
            team=self.team, blocker_task=secret, blocked_task=waits, created_by=self.user
        )
        row = self._rows(self._open_work())["Waits"]
        self.assertNotIn("Quiet", self.text)
        self.assertNotIn("waits_for", row)
        self.assertNotIn("wrong", row)

    def test_scope_folder_project_and_sub_tasks(self):
        parent = self._task("Parent")
        self._task("Grandchild", parent_task_id=parent.task_id, milestone=None)
        other = self._milestone("Flyers", folder=False)
        self._task("Flyer", milestone=other)
        self._task("Done", "Closed")
        folder = self._rows(self._open_work(folder_id=self.folder.folder_id))
        self.assertEqual(set(folder), {"Parent", "Grandchild"})
        project = self._rows(self._open_work(project_id=self.project.project_id))
        self.assertEqual(set(project), {"Fix the login redirect", "Parent", "Grandchild", "Flyer"})

    def test_a_task_under_a_closed_milestone_is_only_counted(self):
        closed = self._milestone("Old", status="Closed")
        self._task("Left over", milestone=closed)
        body = self._open_work(folder_id=self.folder.folder_id)
        self.assertEqual(body["open_under_a_closed_parent"], 1)
        self.assertNotIn("Left over", self.text)

    def test_decisions_by_title_or_tag_only_of_this_project(self):
        self._decision("Decision: one")
        tagged = self._decision("What we chose")
        self._decision("A plan")
        tag, _ = NoteTag.objects.get_or_create(
            team=self.team, default_key="decision", defaults={"name": "Decision"}
        )
        NoteTagLink.objects.create(tag=tag, note_type=2, note_id=tagged.note_id)
        other = ProjectMaster.objects.create(
            team=self.team, project_name="Vault", owner=self.user, project_system_user=self.user
        )
        self._decision("Decision: elsewhere", project=other)
        notes = self._open_work()["decisions"]["notes"]
        self.assertEqual(len(notes), 2, notes)
        self.assertNotIn("elsewhere", self.text)

    def test_since_narrows_the_decisions(self):
        self._decision("Decision: one")
        tomorrow = (timezone.now() + timedelta(days=1)).date().isoformat()
        body = self._open_work(milestone_id=self.milestone.milestone_id, since=tomorrow)
        self.assertEqual(body["decisions"]["notes"], [])

    def test_exactly_one_scope(self):
        for args in ({}, {"project_id": 1, "folder_id": 1}):
            text, is_error = self._tool_text(self._call("get_open_work", args))
            self.assertTrue(is_error, text)

    def test_a_project_the_caller_is_not_on_reads_as_not_found(self):
        TeamMembers.objects.get_or_create(team=self.team, attendee=self.user2)
        self._task("Quiet acquisition")
        self._key(user=self.user2)
        for args, words in (
            ({"project_id": self.project.project_id}, "Project"),
            ({"folder_id": self.folder.folder_id}, "Folder"),
            ({"milestone_id": self.milestone.milestone_id}, "Milestone"),
        ):
            text, is_error = self._tool_text(self._call("get_open_work", args))
            self.assertTrue(is_error)
            self.assertIn(f"{words} {list(args.values())[0]} not found.", text)
            self.assertNotIn("Quiet", text)
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)
        self.assertFalse(self._tool_text(self._call("get_open_work", args))[1])

    def test_forty_long_hand_offs_fit_one_answer(self):
        for number in range(40):
            task = self._task(f"Poster number {number} for the spring launch", "Pending")
            self._comment(task, HANDOFF.format(day="2031-05-05") * 6)
        body = self._open_work()
        self.assertEqual(body["open_tasks"], 40)
        self.assertEqual(len(self._rows(body)), 40)
        self.assertNotIn("next_offset", body)
        self.assertNotIn("truncated", body)
        self.assertLess(len(self.text), 24_000)
        # A cut hand-off keeps the date to check again, and says how to read more.
        self.assertTrue(all("2031-05-05" in r["handoff"] for r in self._rows(body).values()))
        self.assertIn("milestone_id", body["cut"])

    def test_more_than_a_page_is_read_with_offset(self):
        for number in range(75):
            self._task(f"Poster {number}")
        first = self._open_work()
        second = self._open_work(
            milestone_id=self.milestone.milestone_id, offset=first["next_offset"]
        )
        seen = list(self._rows(first)) + list(self._rows(second))
        self.assertEqual(len(seen), 75)
        self.assertEqual(len(set(seen)), 75)
        self.assertLess(len(self.text), 24_000)

    def test_queries_do_not_grow_with_the_tasks(self):
        def add(count):
            for number in range(count):
                task = self._task(f"Poster {self.number}", "Pending")
                self._comment(task, HANDOFF.format(day="2031-05-05"))

        add(3)
        self._open_work()  # warms the per-user caches
        with CaptureQueriesContext(connection) as few:
            self._open_work()
        add(30)
        with CaptureQueriesContext(connection) as many:
            self._open_work()
        self.assertEqual(len(many), len(few), [q["sql"][:80] for q in many.captured_queries])

    def test_the_milestone_summary_points_here(self):
        self._task("A")
        self._task("B")
        self._task("C")
        text, _ = self._tool_text(
            self._call("get_milestone_summary", {"milestone_id": self.milestone.milestone_id})
        )
        self.assertIn("get_open_work", text)
