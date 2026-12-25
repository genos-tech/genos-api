"""The read tools answer, in a team a project is shared with, for what each admitted person can
open there of that project; the write tools and the scheduled reports answer for the team's own.

Team A shares a project with team B; `b_viewer` is admitted and `b_editor` is not.
"""

import json
from dataclasses import replace
from datetime import date, timedelta

from django.test import override_settings
from django.utils import timezone

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMembers, ProjectTags
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.sprint_models import Sprint
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskDependency, TaskMaster
from origin.search_engine.agent.tools.base import ToolContext, ToolError, get_mcp_tool
from origin.services.external_grants import remove_external_participants, revoke_grant
from origin.services.team_connection import revoke_connection
from origin.services.team_membership import remove_team_member
from origin.views.public.mcp.resolve import resolve_milestone_ref, resolve_task_ref

from .test_mcp_endpoint import _mcp_enabled_everywhere
from .test_shared_project_notes_list import ConnectedAppTests, _SharedProject

_MARKERS = ("Replace the seal", "Pump overhaul", "Host Project", "Host sprint", "Host goal")


class _SharedWork(_SharedProject):
    def setUp(self):
        super().setUp()
        self.project.code = "HOST"
        self.project.save(update_fields=["code"])
        today = date.today()
        self.sprint = Sprint.objects.create(
            team=self.team_a,
            project=self.project,
            name="Host sprint",
            sequence_number=1,
            start_date=today - timedelta(days=1),
            end_date=today + timedelta(days=13),
            status="active",
        )
        self.goal = self.make_task("Host goal", is_milestone=True)
        self.milestone = MilestoneMaster.objects.create(
            team=self.team_a,
            project=self.project,
            task=self.goal,
            sprint=self.sprint,
            title="Host goal",
            status="Open",
        )
        TaskMaster.objects.filter(task_id__in=[self.task.task_id, self.parent.task_id]).update(
            milestone=self.milestone,
            sprint=self.sprint,
            assignee=self.b_viewer,
            due_date=today + timedelta(days=2),
            ts_updated_at=timezone.now() - timedelta(days=40),
            last_progress_at=None,
        )
        MilestoneAssignees.objects.create(
            team=self.team_a, milestone=self.milestone, user=self.b_viewer
        )
        ProjectTags.objects.create(
            team=self.team_a, project=self.project, tag_id=1, tag_name="pumps"
        )
        TaskDependency.objects.create(
            team=self.team_a, blocker_task=self.parent, blocked_task=self.task
        )
        TaskActivity.objects.create(
            task=self.task,
            team=self.team_a,
            actor=self.a_owner,
            action_type=TaskActivityActionType.STATUS,
            old_value="Open",
            new_value="WIP",
        )
        self.task.refresh_from_db()
        self.parent.refresh_from_db()

    def ctx(self, person, team):
        return ToolContext(team_id=str(team.team_id), user_id=str(person.id))

    def run_tool(self, name, args, person=None, team=None):
        ctx = self.ctx(person or self.b_viewer, team or self.team_b)
        return get_mcp_tool(name).run(args, ctx)

    def named_calls(self):
        """The tools that are asked about one thing of the shared project."""
        task = {"task_id": self.task.task_id}
        project = {"project_id": self.project.project_id}
        milestone = {"milestone_id": self.milestone.milestone_id}
        sprint = {"sprint_id": self.sprint.sprint_id}
        return (
            ("fetch_task", task),
            ("get_task_history", task),
            ("get_task_blockers", task),
            ("get_progress_history", {"task_id": self.goal.task_id}),
            ("list_project_members", project),
            ("list_project_tags", project),
            ("get_project_summary", project),
            ("list_tasks", project),
            ("list_tasks", milestone),
            ("list_tasks", sprint),
            ("list_tasks", {"parent_task_id": self.parent.task_id}),
            ("list_task_dependencies", project),
            ("list_task_dependencies", milestone),
            ("list_milestones", project),
            ("get_milestone_summary", milestone),
            ("list_sprints", project),
            ("get_sprint_summary", sprint),
        )

    def broad_calls(self):
        """The tools that answer for everything the caller has."""
        return (
            ("list_projects", {}),
            ("list_tasks", {}),
            ("list_milestones", {}),
            ("list_sprints", {}),
            ("list_my_milestones", {}),
            ("get_my_focus_tasks", {}),
            ("get_my_schedule", {}),
            ("get_stale_tasks", {"stale_days": 7}),
        )

    def counts(self, person, team):
        """What the counting tools say, one number each."""
        mine = self.run_tool("get_my_task_summary", {}, person, team)
        whole = self.run_tool("get_team_task_summary", {}, person, team)
        load = self.run_tool("get_workload_distribution", {}, person, team)
        goals = self.run_tool("get_milestone_assignee_counts", {}, person, team)
        return (
            mine.get("total", 0),
            whole.get("total_tasks", 0),
            len(load.get("assignees", [])),
            len(goals.get("assignees", [])),
        )


class AdmittedGuestReadTests(_SharedWork):
    def test_each_named_read_answers(self):
        for name, args in self.named_calls():
            with self.subTest(tool=name, args=args):
                answer = json.dumps(self.run_tool(name, args), default=str)
                self.assertNotIn('"history": []', answer)

    def test_each_broad_read_includes_the_shared_project(self):
        for name, args in self.broad_calls():
            with self.subTest(tool=name):
                answer = json.dumps(self.run_tool(name, args), default=str)
                self.assertTrue(any(marker in answer for marker in _MARKERS), answer)

    def test_the_counts_include_the_shared_project(self):
        self.assertEqual(self.counts(self.b_viewer, self.team_b), (2, 3, 1, 1))

    def test_the_task_names_its_sprint_parent_and_people(self):
        TaskMaster.objects.filter(task_id=self.task.task_id).update(assignee=self.a_owner)
        self.task.collaborators.add(self.a_owner)
        sub = self.run_tool("fetch_task", {"task_id": self.task.task_id})
        self.assertIn("Host sprint", sub["sprint"]["name"])
        self.assertEqual(sub["parent_display_id"], self.parent.display_id)
        self.assertIn(self.a_owner.username, sub["collaborators"][0]["username"])

    def test_the_blockers_and_dependencies_name_the_shared_tasks(self):
        blockers = self.run_tool("get_task_blockers", {"task_id": self.task.task_id})
        self.assertEqual([r["task_id"] for r in blockers["blocked_by"]], [self.parent.task_id])
        edges = self.run_tool("list_task_dependencies", {"project_id": self.project.project_id})
        self.assertEqual(len(edges["dependencies"]), 1)

    def test_a_dependency_reaching_an_unshared_project_is_not_named(self):
        other = self.make_task("Elsewhere", project=self.other_project())
        TaskDependency.objects.create(team=self.team_a, blocker_task=other, blocked_task=self.task)
        blockers = self.run_tool("get_task_blockers", {"task_id": self.task.task_id})
        self.assertEqual(blockers["redacted_count"], 1)
        self.assertNotIn("Elsewhere", json.dumps(blockers))
        edges = self.run_tool("list_task_dependencies", {"project_id": self.project.project_id})
        self.assertNotIn("Elsewhere", json.dumps(edges))

    def test_a_closed_parent_closes_the_shared_task(self):
        TaskMaster.objects.filter(task_id=self.parent.task_id).update(status="Closed")
        TaskMaster.objects.filter(task_id=self.task.task_id).update(parent_task_id=self.parent.pk)
        from origin.services.task_ancestry import effective_fields

        found = effective_fields([self.task.task_id], self.ctx(self.b_viewer, self.team_b))
        self.assertEqual(found[self.task.task_id]["effective_status"], "Closed")
        self.assertEqual(
            found[self.task.task_id]["closed_by_ancestor"]["display_id"], self.parent.display_id
        )

    def test_the_member_list_shows_no_address(self):
        answer = self.run_tool(
            "list_project_members",
            {"project_id": self.project.project_id, "include_email": True},
        )
        self.assertNotIn("@example.com", json.dumps(answer))

    def test_the_project_row_says_it_is_shared(self):
        (row,) = self.run_tool("list_projects", {})["projects"]
        self.assertTrue(row["shared_from_another_team"])
        host = self.run_tool("list_projects", {}, self.a_owner, self.team_a)["projects"]
        self.assertNotIn("shared_from_another_team", host[0])

    def test_the_note_history_opens(self):
        self.run_tool("fetch_note_history", {"note_type": "task", "note_id": self.note.note_id})

    def test_a_reading_reference_names_shared_work(self):
        team_b, me = str(self.team_b.team_id), str(self.b_viewer.id)
        ref = self.task.display_id
        self.assertEqual(resolve_task_ref(ref, team_b, me, shared=True), self.task.task_id)
        self.assertEqual(
            resolve_milestone_ref(self.goal.display_id, team_b, reader_id=me),
            self.milestone.milestone_id,
        )

    def test_the_teams_own_task_wins_a_shared_display_id(self):
        own = self.other_project("Guest Project")
        own.team = self.team_b
        own.code = "HOST"
        own.save(update_fields=["team", "code"])
        ProjectMembers.objects.create(team=self.team_b, project=own, attendee=self.b_viewer)
        ours = self.make_task("Ours", project=own)
        TaskMaster.objects.filter(pk=ours.pk).update(
            project_task_number=self.task.project_task_number
        )
        found = resolve_task_ref(
            self.task.display_id, str(self.team_b.team_id), str(self.b_viewer.id), shared=True
        )
        self.assertEqual(found, ours.task_id)

    def test_a_scheduled_report_reads_the_teams_own_projects_only(self):
        ctx = replace(self.ctx(self.b_viewer, self.team_b), own_team_only=True)
        for name, args in (
            ("get_project_summary", {"project_id": self.project.project_id}),
            ("get_milestone_summary", {"milestone_id": self.milestone.milestone_id}),
        ):
            with self.subTest(tool=name), self.assertRaises(ToolError):
                get_mcp_tool(name).run(args, ctx)

    def test_the_write_tools_still_refuse_the_shared_work(self):
        for name, args in (
            ("update_task", {"task_id": self.task.task_id, "title": "Renamed"}),
            ("add_comment", {"task_id": self.task.task_id, "body_text": "Hello"}),
            (
                "update_note",
                {"note_type": "task", "note_id": self.note.note_id, "title": "Renamed"},
            ),
        ):
            with self.subTest(tool=name), self.assertRaises(ToolError):
                self.run_tool(name, args)
        with self.assertRaises(ToolError):
            resolve_task_ref(self.task.display_id, str(self.team_b.team_id), str(self.b_viewer.id))


class LostAccessReadTests(_SharedWork):
    """Every way of not having access, asked of every read above."""

    def assert_nothing(self, person=None, team=None):
        person, team = person or self.b_viewer, team or self.team_b
        note = ("fetch_note_history", {"note_type": "task", "note_id": self.note.note_id})
        for name, args in (*self.named_calls(), *self.broad_calls(), note):
            with self.subTest(tool=name, args=args):
                try:
                    answer = json.dumps(self.run_tool(name, args, person, team), default=str)
                except ToolError:
                    continue
                for marker in (*_MARKERS, "pumps"):
                    self.assertNotIn(marker, answer)
        self.assertEqual(self.counts(person, team), (0, 0, 0, 0))
        with self.assertRaises(ToolError):
            resolve_task_ref(self.task.display_id, str(team.team_id), str(person.id), shared=True)

    def test_a_person_who_was_not_admitted(self):
        self.assert_nothing(person=self.b_editor)

    def test_a_team_the_project_is_not_shared_with(self):
        TeamMembers.objects.create(team=self.team_c, attendee=self.b_viewer)
        self.assert_nothing(team=self.team_c)

    def test_the_share_ended(self):
        revoke_grant(self.grant, self.a_owner)
        self.assert_nothing()

    def test_the_share_ended_with_a_seat_left_on_the_project(self):
        revoke_grant(self.grant, self.a_owner)
        ProjectMembers.objects.create(
            team=self.team_a, project=self.project, attendee=self.b_viewer
        )
        self.assert_nothing()

    def test_the_person_was_removed_from_the_share(self):
        remove_external_participants(self.grant, [self.b_viewer.id], self.a_owner)
        self.assert_nothing()

    def test_the_seat_on_the_project_is_gone(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.b_viewer).delete()
        self.assert_nothing()

    def test_the_person_was_removed_from_the_guest_team(self):
        remove_team_member(self.team_b.team_id, self.b_viewer.id)
        self.assert_nothing()

    def test_the_guest_team_membership_ended_with_a_seat_left_on_the_project(self):
        TeamMembers.objects.filter(team=self.team_b, attendee=self.b_viewer).update(is_deleted=True)
        self.assert_nothing()

    def test_the_guest_team_was_deleted(self):
        TeamMaster.objects.filter(pk=self.team_b.pk).update(is_deleted=True)
        self.assert_nothing()

    def test_the_two_teams_were_disconnected(self):
        revoke_connection(self.connect_a_and_b(), self.a_owner)
        self.assert_nothing()

    def test_the_host_team_was_deleted(self):
        TeamMaster.objects.filter(pk=self.team_a.pk).update(is_deleted=True)
        self.assert_nothing()

    def test_the_project_was_deleted(self):
        type(self.project).objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assert_nothing()


class ListDependenciesOpenEndsTests(_SharedWork):
    """In the project's own team, an edge is listed when the caller can open both of its tasks."""

    def test_an_edge_to_a_project_the_caller_is_not_in_is_not_listed(self):
        closed = self.other_project("Closed Project")
        ProjectMembers.objects.filter(project=closed).delete()
        closed.owner = self.a_owner
        closed.is_private = True
        closed.save(update_fields=["owner", "is_private"])
        member = self.a_editor
        ProjectMembers.objects.create(team=self.team_a, project=self.project, attendee=member)
        hidden = self.make_task("Sealed title", project=closed)
        TaskMaster.objects.filter(pk=hidden.pk).update(reporter=self.a_owner)
        TaskDependency.objects.create(team=self.team_a, blocker_task=hidden, blocked_task=self.task)
        edges = self.run_tool(
            "list_task_dependencies",
            {"project_id": self.project.project_id},
            member,
            self.team_a,
        )
        self.assertNotIn("Sealed title", json.dumps(edges))
        self.assertEqual(len(edges["dependencies"]), 1)


@override_settings(SEARCH_ENGINE=_mcp_enabled_everywhere())
class ConnectedAppReadTests(_SharedWork):
    """A connected app's key for the guest team, naming work by display id."""

    call = ConnectedAppTests.call

    def calls(self):
        ref = self.task.display_id
        return (
            ("get_task", {"task_id": ref}),
            ("get_task_history", {"task_id": ref}),
            ("get_task_blockers", {"task_id": ref}),
            ("get_milestone_summary", {"milestone_id": self.goal.display_id}),
        )

    def test_an_admitted_guest_reads_by_display_id(self):
        for name, arguments in self.calls():
            with self.subTest(tool=name):
                result = self.call(self.b_viewer, name, arguments)
                self.assertFalse(result.get("isError"), result)

    def test_a_person_who_was_not_admitted_is_refused(self):
        for name, arguments in self.calls():
            with self.subTest(tool=name):
                self.assertTrue(self.call(self.b_editor, name, arguments).get("isError"))
