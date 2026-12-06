"""A task of a Hidden project reads like a missing id to a teammate who is not in the project.

The task tools answered "Not authorized to ... task N." for a task the caller may not open and
"Task N not found." for an id nobody has. For a Hidden project (nobody outside learns it is there)
both now say the second, with the class unchanged for the refusal alarm. A private project that is
not Hidden keeps its own answer, and a member still reads the task.
"""

from __future__ import annotations

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import task_access
from origin.search_engine.agent.tools.base import ToolContext, ToolForbidden
from origin.search_engine.agent.tools.task_parent import require_readable_parent
from origin.services import change_reads
from origin.tests.test_project_tools_same_not_found import MISSING
from origin.tests.test_task_tools_same_not_found import (
    PR,
    Base,
    add_comment_run,
    add_delivery_run,
    assign_task_run,
    fetch_task_run,
    progress_history_run,
    remove_delivery_run,
    task_blockers_run,
    task_history_run,
    update_task_run,
)


class HiddenTaskReadsLikeMissing(Base):
    def setUp(self):
        super().setUp()
        self.hidden = ProjectMaster.objects.create(
            team=self.team,
            project_name="Quiet",
            owner=self.user2,
            project_system_user=self.user2,
            is_private=True,
            is_hidden=True,
        )
        ProjectMembers.objects.create(team=self.team, project=self.hidden, attendee=self.user2)
        self.hidden_task = TaskMaster.objects.create(
            team=self.team,
            project=self.hidden,
            title="Secret",
            reporter=self.user2,
            assignee=self.user2,
        )
        self.private = ProjectMaster.objects.create(
            team=self.team,
            project_name="Closed",
            owner=self.user2,
            project_system_user=self.user2,
            is_private=True,
        )
        ProjectMembers.objects.create(team=self.team, project=self.private, attendee=self.user2)
        self.private_task = TaskMaster.objects.create(
            team=self.team,
            project=self.private,
            title="Closed task",
            reporter=self.user2,
            assignee=self.user2,
        )

    def cases(self):
        me = str(self.user.id)
        c = self.ctx
        yield "add_comment", lambda t: add_comment_run({"task_id": t, "body_text": "x"}, c)
        yield "add_task_delivery", lambda t: add_delivery_run({"task_id": t, "pr_url": PR}, c)
        yield "remove_task_delivery", lambda t: remove_delivery_run({"task_id": t, "pr_url": PR}, c)
        yield "assign_task", lambda t: assign_task_run({"task_id": t, "assignee_id": me}, c)
        yield "fetch_task", lambda t: fetch_task_run({"task_id": t}, c)
        yield "get_task_blockers", lambda t: task_blockers_run({"task_id": t}, c)
        yield "get_task_history", lambda t: task_history_run({"task_id": t}, c)
        yield "get_progress_history", lambda t: progress_history_run({"task_id": t}, c)
        yield "update_task", lambda t: update_task_run({"task_id": t, "title": "x"}, c)
        yield "load_task", lambda t: task_access.load_task(t, c, action="x")
        yield "change_reads", lambda t: change_reads._task(t, c)
        yield "parent", lambda t: require_readable_parent(t, c)

    def refuse(self, call, task_id):
        try:
            call(task_id)
        except ToolForbidden as e:
            return str(e)
        except Exception as e:  # a missing id is a plain ToolError
            return str(e)
        self.fail("expected a refusal")

    def test_a_hidden_projects_task_gives_the_words_of_a_missing_id(self):
        for name, call in self.cases():
            if name == "parent":
                continue  # a missing parent is left to the structural checks
            with self.subTest(tool=name):
                missing = self.refuse(call, MISSING)
                hidden = self.refuse(call, self.hidden_task.task_id)
                self.assertEqual(missing.replace(str(MISSING), "N"), "Task N not found.")
                self.assertEqual(
                    hidden.replace(str(self.hidden_task.task_id), "N"),
                    missing.replace(str(MISSING), "N"),
                )

    def test_the_hidden_refusal_keeps_the_class_the_alarm_counts(self):
        for name, call in self.cases():
            with self.subTest(tool=name):
                with self.assertRaises(ToolForbidden) as raised:
                    call(self.hidden_task.task_id)
                self.assertNotIn("Not authorized", str(raised.exception))

    def test_a_private_project_that_is_not_hidden_keeps_its_answer(self):
        with self.assertRaises(ToolForbidden) as raised:
            fetch_task_run({"task_id": self.private_task.task_id}, self.ctx)
        self.assertIn("Not authorized to read task", str(raised.exception))

    def test_a_member_still_reads_it(self):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.user2.id))
        out = fetch_task_run({"task_id": self.hidden_task.task_id}, ctx)
        self.assertEqual(out["task_id"], self.hidden_task.task_id)
