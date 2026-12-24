"""The agent and MCP tools that read or change tasks in bulk admit the people `can_access_task` admits
(MIP-3605): a task's assignee and reporter who are not on the project pass while they are on its team.

`list_tasks`, `update_tasks_bulk` and `update_task_dependencies` are each pinned against
`can_access_task` for every kind of person, and so are the other places that state the same rule: the
`list_tasks` parent filter, who `update_tasks_bulk` may assign, the tasks
`get_my_agent_track_record` counts, and a milestone's assignee.
"""

from __future__ import annotations

from django.conf import settings
from django.test import override_settings

from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.search_engine.agent.acl import milestone_acl_user_ids
from origin.search_engine.agent.label_acl import LabelAccess
from origin.search_engine.agent.tools import ToolError
from origin.search_engine.agent.tools.list_tasks import LIST_TASKS
from origin.search_engine.agent.tools.update_task_dependencies import UPDATE_TASK_DEPENDENCIES
from origin.search_engine.agent.tools.update_tasks_bulk import UPDATE_TASKS_BULK
from origin.search_engine.chunkers.milestone_chunker import iter_milestone_chunks
from origin.search_engine.models import SearchAclDirty
from origin.services.member_removal import clean_up_after_removal, mark_search_acl_dirty
from origin.tests.test_task_holder_read_rule import HolderBase
from origin.views.public.mcp.agent_record.get_my_agent_track_record import (
    GET_MY_AGENT_TRACK_RECORD,
)
from origin.views.utils.scope_guards import can_access_task


class ToolBase(HolderBase):
    def setUp(self):
        super().setUp()
        self.other = self.make_project("Elsewhere", "ELS")

    def make_project(self, name, code):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name=name,
            code=code,
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return project

    def departed(self, name="departed"):
        """Holds two tasks, then leaves the team and is a guest of another project."""
        user = self.person(name)
        tasks = [
            self.held(f"{name} assigned", assignee=user),
            self.held(f"{name} reported", reporter=user),
        ]
        self.remove(user)
        ProjectMembers.objects.create(team=self.team, project=self.other, attendee=user)
        for task, column in zip(tasks, ("assignee_id", "reporter_id")):
            task.refresh_from_db()
            self.assertEqual(getattr(task, column), user.id)  # still the holder
        return user, tasks

    def everyone(self):
        """`label -> (user, the tasks to ask about, whether they are admitted)`."""
        holder = self.person("outside_holder")
        member = self.person("member", on_project=True)
        guest = self.person("guest", on_team=False, on_project=True)
        project_owner = self.person("project_owner")
        owned = self.make_project("Owned", "OWN")
        ProjectMembers.objects.filter(project=owned).delete()
        ProjectMaster.objects.filter(pk=owned.pk).update(owner=project_owner)
        owned.refresh_from_db()
        team_owners = [self.held(f"o{i}", assignee=self.user) for i in range(2)]
        departed, departed_tasks = self.departed()
        stranger = self.person("stranger")
        return {
            "holder outside the project": (
                holder,
                [self.held("h1", assignee=holder), self.held("h2", reporter=holder)],
                True,
            ),
            "project member": (member, [self.held("m1"), self.held("m2")], True),
            "guest on the project": (
                guest,
                [self.held("g1", assignee=guest), self.held("g2")],
                True,
            ),
            "project owner with no member row": (
                project_owner,
                [self.held("p1", project=owned), self.held("p2", project=owned)],
                True,
            ),
            "team owner": (self.user, team_owners, True),
            "holder no longer on the team": (departed, departed_tasks, False),
            "team member with no part in it": (stranger, [self.held("s1"), self.held("s2")], False),
        }

    def assertRule(self, user, tasks, admitted):
        for task in tasks:
            self.assertEqual(can_access_task(task.task_id, user.id), admitted, task.title)

    def listed(self, user, **args):
        out = LIST_TASKS.run({"limit": 50, **args}, self.ctx_of(user))
        return {row["task_id"] for row in out["tasks"]}

    def bulk(self, user, task, **change):
        change = change or {"priority": "Critical"}
        return UPDATE_TASKS_BULK.run(
            {"updates": [{"task_id": task.task_id, "rationale": "why", **change}]},
            self.ctx_of(user),
        )

    def link(self, user, blocker, blocked, key="add"):
        return UPDATE_TASK_DEPENDENCIES.run(
            {key: [{"blocker_task_id": blocker.task_id, "blocked_task_id": blocked.task_id}]},
            self.ctx_of(user),
        )


class ListTasks(ToolBase):
    def test_it_lists_what_can_access_task_admits(self):
        for label, (user, tasks, admitted) in self.everyone().items():
            with self.subTest(label):
                self.assertRule(user, tasks, admitted)
                wanted = {t.task_id for t in tasks}
                self.assertEqual(self.listed(user) & wanted, wanted if admitted else set())

    def test_a_task_with_no_project_follows_the_tasks_own_team(self):
        task = self.held("loose", assignee=self.holder)
        TaskMaster.objects.filter(pk=task.pk).update(project=None)
        self.assertIn(task.task_id, self.listed(self.holder))
        self.remove(self.holder)
        ProjectMembers.objects.create(team=self.team, project=self.other, attendee=self.holder)
        self.assertNotIn(task.task_id, self.listed(self.holder))

    def test_the_parent_filter_answers_as_for_a_missing_task(self):
        parent = self.held("parent", assignee=self.holder)
        TaskMaster.objects.filter(pk=parent.pk).update(project=None)
        self.assertEqual(self.listed(self.holder, parent_task_id=parent.task_id), set())
        self.remove(self.holder)
        ProjectMembers.objects.create(team=self.team, project=self.other, attendee=self.holder)
        with self.assertRaisesMessage(ToolError, f"Task {parent.task_id} not found."):
            self.listed(self.holder, parent_task_id=parent.task_id)


class UpdateTasksBulk(ToolBase):
    def test_it_edits_what_can_access_task_admits(self):
        for label, (user, tasks, admitted) in self.everyone().items():
            with self.subTest(label):
                self.assertRule(user, tasks, admitted)
                for task in tasks:
                    if admitted:
                        self.bulk(user, task)
                    else:
                        with self.assertRaisesMessage(ToolError, f"task {task.task_id} not found."):
                            self.bulk(user, task)
                    task.refresh_from_db()
                    self.assertEqual(task.priority == "Critical", admitted, task.title)

    def test_a_refusal_reads_like_a_missing_task(self):
        user, (task, _) = self.departed()
        missing = TaskMaster.objects.order_by("-task_id").first().task_id + 1000

        def answer(task_id):
            with self.assertRaises(ToolError) as caught:
                UPDATE_TASKS_BULK.run(
                    {"updates": [{"task_id": task_id, "rationale": "why", "priority": "Low"}]},
                    self.ctx_of(user),
                )
            return str(caught.exception).replace(str(task_id), "N")

        self.assertEqual(answer(task.task_id), answer(missing))

    def test_an_assignee_is_a_teammate_or_someone_on_the_project(self):
        user, (_, reported) = self.departed()
        with self.assertRaisesMessage(ToolError, "is not an active member of this team"):
            self.bulk(self.user, reported, assignee_id=str(user.id))
        reported.refresh_from_db()
        self.assertNotEqual(reported.assignee_id, user.id)

    def test_naming_the_current_assignee_again_changes_nothing(self):
        user, (assigned, _) = self.departed()
        out = self.bulk(self.user, assigned, assignee_id=str(user.id), priority="Low")
        self.assertEqual(out["updated"][0]["changed_fields"], ["priority"])


class UpdateTaskDependencies(ToolBase):
    def test_it_links_and_unlinks_what_can_access_task_admits(self):
        for label, (user, (a, b), admitted) in self.everyone().items():
            with self.subTest(label):
                self.assertRule(user, (a, b), admitted)
                edge = TaskDependency.objects.filter(blocker_task=a, blocked_task=b)
                if admitted:
                    self.link(user, a, b)
                    self.assertTrue(edge.exists())
                    self.link(user, a, b, "remove")
                    self.assertFalse(edge.exists())
                    continue
                with self.assertRaisesMessage(ToolError, f"task {a.task_id} not found."):
                    self.link(user, a, b)
                self.assertFalse(edge.exists())
                TaskDependency.objects.create(blocker_task=a, blocked_task=b, team=self.team)
                with self.assertRaisesMessage(ToolError, f"task {a.task_id} not found."):
                    self.link(user, a, b, "remove")
                self.assertTrue(edge.exists())


class DeletedProject(ToolBase):
    """A membership of a soft-deleted project opens none of its tasks, with or without
    `AGENT_PARITY_FOLLOWUPS`."""

    def test_the_three_tools_refuse_a_member_with_the_flag_on_and_off(self):
        member = self.person("member", on_project=True)
        a, b = self.held("a"), self.held("b")
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assertRule(member, (a, b), False)
        for on in (True, False):
            flags = {**settings.SEARCH_ENGINE, "AGENT_PARITY_FOLLOWUPS": on}
            with self.subTest(followups=on), override_settings(SEARCH_ENGINE=flags):
                self.assertEqual(self.listed(member) & {a.task_id, b.task_id}, set())
                with self.assertRaisesMessage(ToolError, f"task {a.task_id} not found."):
                    self.bulk(member, a)
                with self.assertRaisesMessage(ToolError, f"task {a.task_id} not found."):
                    self.link(member, a, b)


class TrackRecord(ToolBase):
    """The track record counts the caller's app changes on tasks the caller can open now."""

    def app_change(self, user, task):
        TaskActivity.objects.create(
            team=self.team,
            project=task.project,
            task=task,
            actor=user,
            action_type=TaskActivityActionType.STATUS,
            field_name="status",
            old_value="Open",
            new_value="WIP",
            metadata={"via": {"kind": "api_key", "key_id": "k1"}},
        )

    def counted(self, user):
        out = GET_MY_AGENT_TRACK_RECORD.run({}, self.ctx_of(user))
        return sum(row["status_changed_back"]["of"] for row in out["agents"])

    def test_a_holders_tasks_are_counted_while_on_the_team(self):
        task = self.held("t", assignee=self.holder)
        self.app_change(self.holder, task)
        self.assertEqual(self.counted(self.holder), 1)
        self.remove(self.holder)
        ProjectMembers.objects.create(team=self.team, project=self.other, attendee=self.holder)
        self.assertEqual(self.counted(self.holder), 0)

    def test_the_teams_owner_is_counted_with_no_member_row(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()
        ProjectMembers.objects.filter(project=self.project, attendee=self.user).delete()
        ProjectMaster.objects.filter(pk=self.project.pk).update(owner=self.user2)
        task = self.held("t", assignee=self.user)
        self.app_change(self.user, task)
        self.assertEqual(self.counted(self.user), 1)


class MilestoneAssignee(ToolBase):
    def setUp(self):
        super().setUp()
        self.milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="Q4 launch", reporter=self.user
        )

    def assign(self, user):
        MilestoneAssignees.objects.create(team=self.team, milestone=self.milestone, user=user)

    def assertReadsMilestone(self, user, expected):
        mine = str(user.id)
        title = LabelAccess(self.ctx_of(user)).milestone_title(self.milestone.milestone_id)
        self.assertEqual(title, "Q4 launch" if expected else None, "LabelAccess")
        fetched = milestone_acl_user_ids(self.project.project_id, self.milestone.milestone_id)
        self.assertEqual(mine in fetched, expected, "milestone_acl_user_ids")
        (entity,) = [
            e
            for e in iter_milestone_chunks()
            if e.entity_id == f"milestone:{self.milestone.milestone_id}"
        ]
        self.assertEqual(mine in entity.chunks[0].acl_user_ids, expected, "milestone_chunker")

    def test_an_assignee_outside_the_project_reads_while_on_the_team(self):
        self.assign(self.holder)
        self.assertReadsMilestone(self.holder, True)
        self.remove_keeping_assignment(self.holder)
        self.assertReadsMilestone(self.holder, False)

    def test_a_guest_assignee_on_the_project_reads(self):
        guest = self.person("guest", on_team=False, on_project=True)
        self.assign(guest)
        self.assertReadsMilestone(guest, True)

    def test_the_teams_owner_reads_as_an_assignee_with_no_row(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()
        ProjectMembers.objects.filter(project=self.project, attendee=self.user).delete()
        ProjectMaster.objects.filter(pk=self.project.pk).update(owner=self.user2)
        self.assign(self.user)
        self.assertReadsMilestone(self.user, True)

    def remove_keeping_assignment(self, user):
        """Off the team with the assignment row kept, as a closed milestone keeps it."""
        TeamMembers.objects.filter(team=self.team, attendee=user).update(is_deleted=True)
        self.assertTrue(
            MilestoneAssignees.objects.filter(milestone=self.milestone, user=user).exists()
        )

    def test_leaving_the_team_marks_the_milestones_project_for_reindexing(self):
        self.assign(self.holder)
        SearchAclDirty.objects.all().delete()
        mark_search_acl_dirty(self.team.team_id, self.holder.id)
        self.assertTrue(
            SearchAclDirty.objects.filter(
                scope_kind=SearchAclDirty.PROJECT, scope_id=str(self.project.project_id)
            ).exists()
        )

    def test_being_unassigned_on_the_way_out_marks_it_too(self):
        self.assign(self.holder)
        self.remove_keeping_assignment(self.holder)
        SearchAclDirty.objects.all().delete()
        clean_up_after_removal(self.team.team_id, self.holder.id, unassign=True)
        self.assertFalse(MilestoneAssignees.objects.filter(user=self.holder).exists())
        self.assertTrue(
            SearchAclDirty.objects.filter(
                scope_kind=SearchAclDirty.PROJECT, scope_id=str(self.project.project_id)
            ).exists()
        )
