"""`list_tasks`' filters read the same projects as its unfiltered list (MIP-3626): the tag names and
the closed-ancestor rule come from the projects of the tasks the caller may read, and a project's
owner passes `project_id`, `milestone_id` and `sprint_id` as `can_access_task` reads them.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from origin.models.project.prj_models import ProjectMaster, ProjectMembers, ProjectTags
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolError, ToolForbidden
from origin.tests.test_agent_tools_holder_rule import ToolBase

ANCESTOR_RULE_ON = override_settings(
    SEARCH_ENGINE={**settings.SEARCH_ENGINE, "AGENT_CLOSED_ANCESTOR_RULE": True}
)


class FilterBase(ToolBase):
    """`owner` owns `self.owned` with no member row; `holder` is on the team and on no project."""

    def setUp(self):
        super().setUp()
        self.owner = self.person("project_owner")
        self.owned = self.make_project("Owned", "OWN")
        ProjectMembers.objects.filter(project=self.owned).delete()
        ProjectMaster.objects.filter(pk=self.owned.pk).update(owner=self.owner)
        self.owned.refresh_from_db()

    def tag(self, project, name, tag_id):
        ProjectTags.objects.create(
            team=self.team,
            project=project,
            tag_id=tag_id,
            tag_name=name,
            tag_color="red",
            tag_text_color="white",
        )

    def tagged(self, title, name, **extra):
        return self.held(title, tags=[{"tagName": name}], **extra)


class TagFilter(FilterBase):
    def test_a_holder_filters_by_a_tag_of_a_task_they_hold(self):
        self.tag(self.other, "urgent", 1)
        task = self.tagged("held", "urgent", project=self.other, assignee=self.holder)
        self.tagged("not held", "urgent", project=self.other)
        self.assertEqual(self.listed(self.holder, tag=["URGENT"]), {task.task_id})

    def test_an_owner_filters_by_a_tag_of_their_project(self):
        self.tag(self.owned, "release", 1)
        task = self.tagged("owned", "release", project=self.owned)
        self.assertEqual(self.listed(self.owner, tag=["release"]), {task.task_id})
        self.assertEqual(
            self.listed(self.owner, tag=["release"], project_id=self.owned.project_id),
            {task.task_id},
        )

    def test_a_task_with_no_project_is_found_by_its_tag(self):
        task = self.tagged("loose", "errand", assignee=self.holder)
        TaskMaster.objects.filter(pk=task.pk).update(project=None)
        self.assertEqual(self.listed(self.holder, tag=["errand"]), {task.task_id})

    def test_a_holder_is_told_only_the_tags_on_tasks_they_can_read(self):
        self.tag(self.other, "on-mine", 1)
        self.tag(self.other, "on-theirs", 2)
        self.tagged("held", "on-mine", project=self.other, assignee=self.holder)
        with self.assertRaisesMessage(ToolError, "Tags in scope: 'on-mine'. "):
            self.listed(self.holder, tag=["on-theirs"])

    def test_the_tag_of_a_deleted_task_is_named_only_when_deleted_is_asked_for(self):
        task = self.tagged(
            "gone", "old", project=self.other, assignee=self.holder, status="Deleted"
        )
        with self.assertRaisesMessage(ToolError, "unknown tag(s) 'old'"):
            self.listed(self.holder, tag=["old"])
        self.assertEqual(self.listed(self.holder, tag=["old"], status=["Deleted"]), {task.task_id})


@ANCESTOR_RULE_ON
class OverdueFilter(FilterBase):
    def overdue_pair(self, project, **held):
        """Two overdue tasks of `project`, the second under a Closed parent."""
        past = (timezone.now() - timedelta(days=30)).date()
        parent = self.held("done", project=project, status="Closed")
        live = self.held("late", project=project, due_date=past, **held)
        under = self.held(
            "under done", project=project, due_date=past, parent_task_id=parent.task_id, **held
        )
        return live, under

    def test_a_holder_does_not_see_a_task_under_a_closed_parent_as_overdue(self):
        live, _under = self.overdue_pair(self.other, assignee=self.holder)
        self.assertEqual(self.listed(self.holder, overdue_only=True), {live.task_id})

    def test_an_owner_does_not_see_a_task_under_a_closed_parent_as_overdue(self):
        live, _under = self.overdue_pair(self.owned)
        self.assertEqual(self.listed(self.owner, overdue_only=True), {live.task_id})


class ProjectFilters(FilterBase):
    def setUp(self):
        super().setUp()
        self.milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.owned, title="Ship", reporter=self.user
        )
        self.sprint = Sprint.objects.create(
            team=self.team,
            project=self.owned,
            name="Sprint 1",
            sequence_number=1,
            start_date="2026-10-01",
            end_date="2026-10-14",
        )
        self.task = self.held(
            "in scope",
            project=self.owned,
            assignee=self.holder,
            milestone=self.milestone,
            sprint=self.sprint,
        )

    def filters(self):
        return (
            {"project_id": self.owned.project_id},
            {"milestone_id": self.milestone.milestone_id},
            {"sprint_id": self.sprint.sprint_id},
        )

    def test_the_owner_filters_by_their_project_milestone_and_sprint(self):
        for args in self.filters():
            with self.subTest(args):
                self.assertEqual(self.listed(self.owner, **args), {self.task.task_id})

    def test_a_holder_is_refused_the_three_filters(self):
        for args in self.filters():
            with self.subTest(args):
                self.assertIn(self.task.task_id, self.listed(self.holder))
                with self.assertRaises(ToolForbidden):
                    self.listed(self.holder, **args)

    def test_an_owner_who_left_the_team_is_refused_the_three_filters(self):
        self.remove(self.owner)
        ProjectMaster.objects.filter(pk=self.owned.pk).update(owner=self.owner)
        for args in self.filters():
            with self.subTest(args):
                with self.assertRaises(ToolForbidden):
                    self.listed(self.owner, **args)
