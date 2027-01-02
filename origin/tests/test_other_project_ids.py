"""MIP-4327: a milestone or parent task of another project is answered by the project's read rule.

`create_task`, `create_task_plan`, `update_task` and `update_tasks_bulk` take an id the caller
typed. When it is in another project of the team, only that project's people are told which one;
anyone else gets the answer for an id that does not exist.
"""

from __future__ import annotations

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools.base import ToolForbidden
from origin.search_engine.agent.tools.create_task import _run as create_task_run
from origin.search_engine.agent.tools.create_task_plan import _run as create_task_plan_run
from origin.search_engine.agent.tools.update_task import _run as update_task_run
from origin.search_engine.agent.tools.update_tasks_bulk import _run as update_bulk_run
from origin.services.task_milestone_move import milestone_move_error
from origin.tests.test_project_tools_same_not_found import MISSING, shape
from origin.tests.test_project_tools_same_not_found import Base as ProjectBase


class Base(ProjectBase):
    def setUp(self):
        super().setUp()
        # Same team as `self.project`; `self.user` is not on it.
        self.closed = ProjectMaster.objects.create(
            team=self.team,
            project_name="Not mine",
            owner=self.user2,
            project_system_user=self.user2,
        )
        ProjectMembers.objects.create(team=self.team, project=self.closed, attendee=self.user2)
        self.closed_milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.closed, title="M", reporter=self.user2
        )
        self.closed_task = TaskMaster.objects.create(
            team=self.team,
            project=self.closed,
            title="T",
            reporter=self.user2,
            assignee=self.user2,
        )
        self.mine = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="Mine",
            reporter=self.user,
            assignee=self.user,
        )

    def join_the_other_project(self):
        ProjectMembers.objects.create(team=self.team, project=self.closed, attendee=self.user)

    # -- one call per tool that takes a milestone id --------------------------

    def milestone_calls(self):
        here = self.project.project_id
        yield (
            "create_task",
            lambda mid: create_task_run(
                {"title": "t", "project_id": here, "milestone_id": mid}, self.ctx
            ),
        )
        yield (
            "create_task_plan",
            lambda mid: create_task_plan_run(
                {"project_id": here, "existing_milestone_id": mid, "tasks": [{"title": "a"}]},
                self.ctx,
            ),
        )
        yield (
            "update_task",
            lambda mid: update_task_run(
                {"task_id": self.mine.task_id, "milestone_id": mid}, self.ctx
            ),
        )
        yield (
            "update_tasks_bulk",
            lambda mid: update_bulk_run(
                {"updates": [{"task_id": self.mine.task_id, "milestone_id": mid}]}, self.ctx
            ),
        )

    def answer(self, call, value) -> str:
        """What the caller reads. The bulk tool reports a row's refusal instead of raising it."""
        try:
            return str(call(value))
        except Exception as e:  # noqa: BLE001
            return str(e)


class MilestoneOfAnotherProject(Base):
    def test_to_someone_outside_it_reads_as_missing(self):
        for name, call in self.milestone_calls():
            with self.subTest(tool=name):
                missing = self.answer(call, MISSING)
                closed = self.answer(call, self.closed_milestone.milestone_id)
                self.assertIn(f"Milestone {MISSING} not found.", missing)
                self.assertEqual(shape(closed), shape(missing))
                self.assertNotIn("belongs to project", closed)
        self.assertEqual(TaskMaster.objects.filter(project=self.project).count(), 1)

    def test_a_hidden_or_deleted_project_reads_the_same(self):
        for change in ({"is_private": True, "is_hidden": True}, {"is_deleted": True}):
            ProjectMaster.objects.filter(pk=self.closed.pk).update(**change)
            for name, call in self.milestone_calls():
                with self.subTest(tool=name, **change):
                    self.assertEqual(
                        shape(self.answer(call, self.closed_milestone.milestone_id)),
                        shape(self.answer(call, MISSING)),
                    )

    def test_a_deleted_project_reads_as_missing_to_its_own_people_too(self):
        self.join_the_other_project()
        ProjectMaster.objects.filter(pk=self.closed.pk).update(is_deleted=True)
        for name, call in self.milestone_calls():
            with self.subTest(tool=name):
                self.assertEqual(
                    shape(self.answer(call, self.closed_milestone.milestone_id)),
                    shape(self.answer(call, MISSING)),
                )

    def test_its_own_people_are_still_told_which_project(self):
        self.join_the_other_project()
        for name, call in self.milestone_calls():
            with self.subTest(tool=name):
                self.assertIn(
                    f"belongs to project {self.closed.project_id}",
                    self.answer(call, self.closed_milestone.milestone_id),
                )

    def test_the_move_check_names_no_project_when_it_is_not_told_who_asks(self):
        self.join_the_other_project()
        mid = self.closed_milestone.milestone_id
        self.assertEqual(
            milestone_move_error(self.mine, mid, self.team.team_id),
            f"Milestone {mid} not found.",
        )


class ParentOfAnotherProject(Base):
    def parent_calls(self):
        here = self.project.project_id
        yield (
            "create_task",
            lambda tid: create_task_run(
                {"title": "t", "project_id": here, "parent_task_id": tid}, self.ctx
            ),
        )
        yield (
            "create_task_plan",
            lambda tid: create_task_plan_run(
                {"project_id": here, "parent_task_id": tid, "tasks": [{"title": "a"}]}, self.ctx
            ),
        )
        yield (
            "update_task",
            lambda tid: update_task_run(
                {"task_id": self.mine.task_id, "parent_task_id": tid}, self.ctx
            ),
        )

    def test_to_someone_outside_it_the_project_is_not_named(self):
        for name, call in self.parent_calls():
            with self.subTest(tool=name):
                refused = self.refusal(call, self.closed_task.task_id)
                self.assertIsInstance(refused, ToolForbidden)
                self.assertEqual(
                    str(refused),
                    f"Not authorized to file a task under task {self.closed_task.task_id}.",
                )

    def test_in_a_hidden_project_it_reads_as_missing(self):
        ProjectMaster.objects.filter(pk=self.closed.pk).update(is_private=True, is_hidden=True)
        for name, call in self.parent_calls():
            with self.subTest(tool=name):
                self.assertEqual(
                    shape(self.refusal(call, self.closed_task.task_id)),
                    shape(self.refusal(call, MISSING)),
                )

    def test_a_deleted_one_is_not_told_apart(self):
        TaskMaster.objects.filter(pk=self.closed_task.pk).update(is_deleted=True)
        for name, call in self.parent_calls():
            with self.subTest(tool=name):
                self.assertNotIn("deleted", str(self.refusal(call, self.closed_task.task_id)))

    def test_its_own_people_are_still_told_which_project(self):
        self.join_the_other_project()
        for name, call in self.parent_calls():
            with self.subTest(tool=name):
                self.assertIn(
                    f"project {self.closed.project_id}",
                    str(self.refusal(call, self.closed_task.task_id)),
                )
