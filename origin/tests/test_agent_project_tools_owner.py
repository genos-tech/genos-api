"""Every tool that answers for a project answers its members and its owner while on the team, the
people `list_tasks` lets filter by that project (MIP-3675).
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.search_engine.agent.tools import ToolForbidden
from origin.search_engine.agent.tools.get_milestone_assignee_counts import (
    GET_MILESTONE_ASSIGNEE_COUNTS,
)
from origin.search_engine.agent.tools.get_milestone_summary import GET_MILESTONE_SUMMARY
from origin.search_engine.agent.tools.get_my_blockers import GET_MY_BLOCKERS
from origin.search_engine.agent.tools.get_my_focus_tasks import GET_MY_FOCUS_TASKS
from origin.search_engine.agent.tools.get_my_schedule import GET_MY_SCHEDULE
from origin.search_engine.agent.tools.get_my_task_summary import GET_MY_TASK_SUMMARY
from origin.search_engine.agent.tools.get_my_throughput import GET_MY_THROUGHPUT
from origin.search_engine.agent.tools.get_project_activity_ranking import (
    GET_PROJECT_ACTIVITY_RANKING,
)
from origin.search_engine.agent.tools.get_project_summary import GET_PROJECT_SUMMARY
from origin.search_engine.agent.tools.get_sprint_summary import GET_SPRINT_SUMMARY
from origin.search_engine.agent.tools.get_stale_tasks import GET_STALE_TASKS
from origin.search_engine.agent.tools.get_task_blockers import GET_TASK_BLOCKERS
from origin.search_engine.agent.tools.get_task_throughput_stats import GET_TASK_THROUGHPUT_STATS
from origin.search_engine.agent.tools.get_team_task_summary import GET_TEAM_TASK_SUMMARY
from origin.search_engine.agent.tools.get_top_task_closers import GET_TOP_TASK_CLOSERS
from origin.search_engine.agent.tools.get_workload_distribution import GET_WORKLOAD_DISTRIBUTION
from origin.search_engine.agent.tools.list_milestones import LIST_MILESTONES
from origin.search_engine.agent.tools.list_my_milestones import LIST_MY_MILESTONES
from origin.search_engine.agent.tools.list_project_members import LIST_PROJECT_MEMBERS
from origin.search_engine.agent.tools.list_projects import LIST_PROJECTS
from origin.search_engine.agent.tools.list_task_dependencies import LIST_TASK_DEPENDENCIES
from origin.tests.test_list_tasks_filter_scope import FilterBase


class OwnedProjectBase(FilterBase):
    """A project owned with no member row, holding a milestone, a sprint and two linked tasks."""

    def setUp(self):
        super().setUp()
        self.sprint = Sprint.objects.create(
            team=self.team,
            project=self.owned,
            name="Sprint 1",
            sequence_number=1,
            start_date="2026-10-01",
            end_date="2026-10-14",
        )
        self.milestone = MilestoneMaster.objects.create(
            team=self.team,
            project=self.owned,
            sprint=self.sprint,
            title="Ship",
            reporter=self.user,
        )
        MilestoneAssignees.objects.create(team=self.team, milestone=self.milestone, user=self.owner)
        today = timezone.now().date()
        extra = {"project": self.owned, "sprint": self.sprint, "milestone": self.milestone}
        self.mine = self.held("mine", assignee=self.owner, due_date=today, **extra)
        self.theirs = self.held("theirs", **extra)
        TaskDependency.objects.create(
            team=self.team, blocker_task=self.theirs, blocked_task=self.mine
        )
        for action, value in (
            (TaskActivityActionType.CREATED, None),
            (TaskActivityActionType.STATUS, "Closed"),
        ):
            TaskActivity.objects.create(
                team=self.team,
                project=self.owned,
                task=self.mine,
                actor=self.owner,
                action_type=action.value,
                new_value=value,
            )
        long_ago = timezone.now() - timedelta(days=30)
        TaskMaster.objects.filter(pk=self.theirs.pk).update(
            ts_updated_at=long_ago, last_progress_at=None
        )

    def finish_mine(self):
        """The close logged above counts only for a task that is closed (`task_closes`)."""
        TaskMaster.objects.filter(pk=self.mine.pk).update(status="Closed")

    def run_tool(self, tool, user, **args):
        return tool.run(args, self.ctx_of(user))


class OwnerWithNoMemberRow(OwnedProjectBase):
    def test_the_projects_are_listed_and_the_members_of_one(self):
        projects = self.run_tool(LIST_PROJECTS, self.owner)["projects"]
        self.assertEqual([p["project_id"] for p in projects], [self.owned.project_id])
        out = self.run_tool(LIST_PROJECT_MEMBERS, self.owner, project_id=self.owned.project_id)
        self.assertEqual(out["members"], [])

    def test_the_summaries_of_the_project_its_sprint_and_its_milestone(self):
        project = self.run_tool(GET_PROJECT_SUMMARY, self.owner, project_id=self.owned.project_id)
        self.assertEqual(project["total_tasks"], 2)
        sprint = self.run_tool(GET_SPRINT_SUMMARY, self.owner, sprint_id=self.sprint.sprint_id)
        self.assertEqual(sprint["total_tasks"], 2)
        milestone = self.run_tool(
            GET_MILESTONE_SUMMARY, self.owner, milestone_id=self.milestone.milestone_id
        )
        self.assertEqual(milestone["total_tasks"], 2)

    def test_the_milestones_and_who_owns_them(self):
        for args in ({}, {"project_id": self.owned.project_id}):
            listed = self.run_tool(LIST_MILESTONES, self.owner, **args)["milestones"]
            self.assertEqual(
                [m["milestone_id"] for m in listed], [self.milestone.milestone_id], args
            )
            counts = self.run_tool(GET_MILESTONE_ASSIGNEE_COUNTS, self.owner, **args)["assignees"]
            self.assertEqual([a["user_id"] for a in counts], [str(self.owner.id)], args)
        mine = self.run_tool(LIST_MY_MILESTONES, self.owner)["milestones"]
        self.assertEqual([m["milestone_id"] for m in mine], [self.milestone.milestone_id])

    def test_the_dependencies_by_project_milestone_and_task(self):
        for args in (
            {"project_id": self.owned.project_id},
            {"milestone_id": self.milestone.milestone_id},
        ):
            edges = self.run_tool(LIST_TASK_DEPENDENCIES, self.owner, **args)["dependencies"]
            self.assertEqual([e["blocker_task_id"] for e in edges], [self.theirs.task_id], args)
        one = self.run_tool(GET_TASK_BLOCKERS, self.owner, task_id=self.mine.task_id)
        self.assertEqual([e["task_id"] for e in one["blocked_by"]], [self.theirs.task_id])
        self.assertEqual(one["redacted_count"], 0)

    def test_the_project_wide_counts(self):
        pid = self.owned.project_id
        stale = self.run_tool(GET_STALE_TASKS, self.owner, stale_days=7, project_id=pid)
        self.assertEqual([t["task_id"] for t in stale["tasks"]], [self.theirs.task_id])
        load = self.run_tool(GET_WORKLOAD_DISTRIBUTION, self.owner, project_id=pid)
        self.assertIn(str(self.owner.id), [a["user_id"] for a in load["assignees"]])
        ranked = self.run_tool(GET_PROJECT_ACTIVITY_RANKING, self.owner, metric="task_count")
        self.assertEqual([p["project_id"] for p in ranked["projects"]], [pid])
        self.finish_mine()
        flow = self.run_tool(GET_TASK_THROUGHPUT_STATS, self.owner, days=7, project_id=pid)
        # The two tasks' own "created" rows and the one written here.
        self.assertEqual((flow["created_total"], flow["closed_total"]), (3, 1))
        closers = self.run_tool(GET_TOP_TASK_CLOSERS, self.owner, days=7, project_id=pid)
        self.assertEqual([c["user_id"] for c in closers["closers"]], [str(self.owner.id)])

    def test_the_callers_own_work(self):
        summary = self.run_tool(GET_MY_TASK_SUMMARY, self.owner)
        self.assertEqual(summary["total"], 1)
        team = self.run_tool(GET_TEAM_TASK_SUMMARY, self.owner)
        self.assertEqual((team["project_count"], team["total_tasks"]), (1, 2))
        focus = self.run_tool(GET_MY_FOCUS_TASKS, self.owner)["tasks"]
        self.assertEqual([t["task_id"] for t in focus], [self.mine.task_id])
        due = self.run_tool(GET_MY_SCHEDULE, self.owner)["tasks_due"]
        self.assertEqual([t["task_id"] for t in due], [self.mine.task_id])
        blockers = self.run_tool(GET_MY_BLOCKERS, self.owner)
        self.assertEqual(
            (blockers["blocked_on_me_count"], blockers["redacted_count"]),
            (1, 0),
        )
        self.finish_mine()
        flow = self.run_tool(GET_MY_THROUGHPUT, self.owner, days=7)
        self.assertEqual((flow["created_total"], flow["closed_total"]), (1, 1))


class OnlyTheMembersAndTheOwner(OwnedProjectBase):
    def by_id(self):
        pid = self.owned.project_id
        return (
            (LIST_PROJECT_MEMBERS, {"project_id": pid}),
            (GET_PROJECT_SUMMARY, {"project_id": pid}),
            (GET_SPRINT_SUMMARY, {"sprint_id": self.sprint.sprint_id}),
            (GET_MILESTONE_SUMMARY, {"milestone_id": self.milestone.milestone_id}),
            (LIST_MILESTONES, {"project_id": pid}),
            (GET_MILESTONE_ASSIGNEE_COUNTS, {"project_id": pid}),
            (LIST_TASK_DEPENDENCIES, {"project_id": pid}),
            (LIST_TASK_DEPENDENCIES, {"milestone_id": self.milestone.milestone_id}),
            (GET_STALE_TASKS, {"stale_days": 7, "project_id": pid}),
            (GET_TASK_THROUGHPUT_STATS, {"days": 7, "project_id": pid}),
            (GET_WORKLOAD_DISTRIBUTION, {"project_id": pid}),
            (GET_TOP_TASK_CLOSERS, {"days": 7, "project_id": pid}),
        )

    def assertRefused(self, user):
        for tool, args in self.by_id():
            with self.subTest(tool.name), self.assertRaises(ToolForbidden):
                self.run_tool(tool, user, **args)
        self.assertEqual(self.run_tool(LIST_PROJECTS, user)["projects"], [])

    def test_a_team_member_with_no_part_in_the_project_is_refused(self):
        self.assertRefused(self.holder)

    def test_an_owner_who_left_the_team_is_refused(self):
        self.remove(self.owner)
        ProjectMaster.objects.filter(pk=self.owned.pk).update(owner=self.owner)
        ProjectMembers.objects.filter(project=self.owned).delete()
        self.assertRefused(self.owner)

    def test_a_deleted_project_is_not_listed_for_its_owner(self):
        ProjectMaster.objects.filter(pk=self.owned.pk).update(is_deleted=True)
        self.assertEqual(self.run_tool(LIST_PROJECTS, self.owner)["projects"], [])
        self.assertEqual(self.run_tool(GET_TEAM_TASK_SUMMARY, self.owner)["total_tasks"], 0)
