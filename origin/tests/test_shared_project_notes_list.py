"""A team a project is shared with sees, of that project, what each admitted person can open there:
its project notes (on a task or on none) in the Notes lists, and its tasks and project notes through
the assistant's and connected apps' fetch tools.

Team A shares a project with team B; `b_viewer` is admitted and `b_editor` is not.
"""

from django.test import override_settings

from origin.models.common.api_key_models import SCOPE_READ, ApiKey, generate_key, hash_key
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskDependency, TaskMaster, TaskNumberAlias
from origin.search_engine import search as engine
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.search_engine.agent.tools.fetch_note import _run as fetch_note
from origin.search_engine.agent.tools.fetch_note_history import _run as fetch_note_history
from origin.search_engine.agent.tools.fetch_task import _run as fetch_task
from origin.search_engine.agent.tools.note_access import load_readable_note
from origin.services.external_grants import (
    add_external_participants,
    remove_external_participants,
    revoke_grant,
)
from origin.services.team_connection import revoke_connection
from origin.services.team_membership import remove_team_member
from origin.views.utils.note_role import ROLE_EDITOR, ROLE_VIEWER

from .block_support import said
from .cross_team_fixtures import CrossTeamTestCase
from .test_mcp_endpoint import MCP, _mcp_enabled_everywhere

LISTS = ("/api/v2/note/task/meta/", "/api/v2/note/task/all/")


class _SharedProject(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.grant = self.active_project_grant()
        add_external_participants(self.grant, [self.b_viewer.id], self.b_owner)
        ProjectMembers.objects.get_or_create(
            team=self.team_a, project=self.project, attendee=self.a_owner
        )
        self.parent = self.make_task("Pump overhaul")
        self.task = self.make_task("Replace the seal", parent_task_id=self.parent.task_id)
        self.note = self.make_note("Findings", self.task)
        self.sub_note = self.make_note("Drawings", self.task, parent_note_id=self.note.note_id)
        self.loose = self.make_note("Project plan", None)
        self.loose_sub = self.make_note("Budget", None, parent_note_id=self.loose.note_id)

    def make_task(self, title, project=None, **extra):
        project = project or self.project
        return TaskMaster.objects.create(
            team=project.team,
            project=project,
            title=title,
            reporter=self.a_owner,
            status="Open",
            **extra,
        )

    def make_note(self, title, task, **extra):
        fields = {"team": self.team_a, "project": self.project, **extra}
        return TaskNoteMaster.objects.create(
            task=task, owner=self.a_owner, title=title, body=said(title), **fields
        )

    def other_project(self, name="Unshared Project"):
        project = ProjectMaster.objects.create(
            team=self.team_a,
            project_name=name,
            owner=self.a_owner,
            project_system_user=self.a_owner,
        )
        ProjectMembers.objects.create(team=self.team_a, project=project, attendee=self.a_owner)
        return project

    def rows(self, url, person, team):
        self.authenticate(person)
        response = self.client.get(url, {"team_id": str(team.team_id), "user_id": str(person.id)})
        self.assertEqual(response.status_code, 200, response.content)
        return {row["noteId"]: row for row in response.json()}

    def assert_listed(self, person, team, expected):
        for url in LISTS:
            with self.subTest(url=url):
                self.assertEqual(set(self.rows(url, person, team)), set(expected))

    @property
    def on_task(self):
        return {self.note.note_id, self.sub_note.note_id}

    @property
    def on_no_task(self):
        return {self.loose.note_id, self.loose_sub.note_id}

    @property
    def all_notes(self):
        return self.on_task | self.on_no_task


class GuestTeamNotesListTests(_SharedProject):
    def test_the_guest_team_lists_the_notes_of_the_shared_project(self):
        self.assert_listed(self.b_viewer, self.team_b, self.all_notes)

    def test_each_listed_note_opens_from_the_guest_team(self):
        for note_id in self.rows(LISTS[0], self.b_viewer, self.team_b):
            response = self.client.get(
                "/api/v2/note/task/single/",
                {"team_id": str(self.team_b.team_id), "note_id": note_id},
            )
            self.assertEqual(response.status_code, 200, response.content)

    def test_a_note_on_no_task_is_listed_under_its_project(self):
        row = self.rows(LISTS[0], self.b_viewer, self.team_b)[self.loose_sub.note_id]
        self.assertEqual(row["projectName"], "Host Project")
        self.assertEqual(row["parentNoteId"], self.loose.note_id)
        self.assertIsNone(row["taskId"])
        self.assertEqual(row["ancestors"], [])

    def test_the_rows_name_the_project_and_the_task_tree(self):
        row = self.rows(LISTS[0], self.b_viewer, self.team_b)[self.note.note_id]
        self.assertEqual(row["projectName"], "Host Project")
        self.assertEqual(row["taskTitle"], "Replace the seal")
        self.assertEqual(row["parentTaskTitle"], "Pump overhaul")
        self.assertEqual([a["taskId"] for a in row["ancestors"]], [self.parent.task_id])

    def test_a_parent_in_an_unshared_project_is_not_named(self):
        TaskMaster.objects.filter(task_id=self.parent.task_id).update(project=self.other_project())
        row = self.rows(LISTS[0], self.b_viewer, self.team_b)[self.note.note_id]
        self.assertIsNone(row["parentTaskTitle"])
        self.assertEqual(row["ancestors"], [])

    def test_a_deleted_parent_is_not_named(self):
        TaskMaster.objects.filter(task_id=self.parent.task_id).update(is_deleted=True)
        row = self.rows(LISTS[0], self.b_viewer, self.team_b)[self.note.note_id]
        self.assertIsNone(row["parentTaskTitle"])
        self.assertEqual(row["ancestors"], [])

    def test_the_host_team_lists_them_as_before(self):
        self.assert_listed(self.a_owner, self.team_a, self.all_notes)
        row = self.rows(LISTS[0], self.a_owner, self.team_a)[self.note.note_id]
        self.assertEqual(row["parentTaskTitle"], "Pump overhaul")

    def test_a_viewer_grant_on_a_note_is_reported(self):
        NotePermissionMaster.objects.create(
            team=self.team_a,
            user=self.b_viewer,
            note_type=2,
            note_id=self.note.note_id,
            role_id=ROLE_VIEWER,
        )
        rows = self.rows(LISTS[1], self.b_viewer, self.team_b)
        self.assertEqual(rows[self.note.note_id]["roleId"], ROLE_VIEWER)
        self.assertEqual(rows[self.sub_note.note_id]["roleId"], ROLE_EDITOR)

    def test_the_guest_teams_own_notes_stay_listed(self):
        own = ProjectMaster.objects.create(
            team=self.team_b,
            project_name="Guest Project",
            owner=self.b_owner,
            project_system_user=self.b_owner,
        )
        ProjectMembers.objects.create(team=self.team_b, project=own, attendee=self.b_viewer)
        note = self.make_note(
            "Ours", self.make_task("Ours", project=own), team=self.team_b, project=own
        )
        self.assert_listed(self.b_viewer, self.team_b, self.all_notes | {note.note_id})

    def test_notes_outside_the_shared_projects_are_not_listed(self):
        other = self.other_project()
        ProjectMembers.objects.create(team=self.team_a, project=other, attendee=self.b_viewer)
        self.make_note("Elsewhere", self.make_task("x", project=other), project=other)
        self.make_note("Elsewhere, on no task", None, project=other)
        self.make_note("Third team", self.task, team=self.team_c)
        self.make_note("Third team, on no task", None, team=self.team_c)
        self.assert_listed(self.b_viewer, self.team_b, self.all_notes)


class GuestTeamFavoriteAndRecentTests(_SharedProject):
    """A star or an open made from the guest team shows in that team's sidebar."""

    def post(self, url, note):
        self.authenticate(self.b_viewer)
        body = {
            "team_id": str(self.team_b.team_id),
            "user_id": str(self.b_viewer.id),
            "note_id": note.note_id,
            "note_type": 2,
        }
        response = self.client.post(url, body, format="json")
        self.assertIn(response.status_code, (200, 201), response.content)

    def shown(self, url, team):
        self.authenticate(self.b_viewer)
        response = self.client.get(
            url, {"team_id": str(team.team_id), "user_id": str(self.b_viewer.id)}
        )
        self.assertEqual(response.status_code, 200, response.content)
        return [row["noteId"] for row in response.json()["taskNotes"]]

    def check(self, write, read):
        self.post(write, self.note)
        self.post(write, self.loose)
        self.assertCountEqual(
            self.shown(read, self.team_b), [self.note.note_id, self.loose.note_id]
        )
        revoke_grant(self.grant, self.a_owner)
        ProjectMembers.objects.create(
            team=self.team_a, project=self.project, attendee=self.b_viewer
        )
        self.assertEqual(self.shown(read, self.team_b), [])

    def test_a_favorite(self):
        self.check("/api/v2/note/favorite/", "/api/v2/note/favorite/meta/")

    def test_a_recent_note(self):
        self.check("/api/v2/note/recent/", "/api/v2/note/recent/meta/")


class GuestTeamNotesLostAccessTests(_SharedProject):
    """Every way of not having access. Each starts from a list that shows the notes."""

    def setUp(self):
        super().setUp()
        self.assert_listed(self.b_viewer, self.team_b, self.all_notes)

    def test_a_person_who_was_not_admitted(self):
        self.assert_listed(self.b_editor, self.team_b, [])

    def test_a_team_the_project_is_not_shared_with(self):
        TeamMembers.objects.create(team=self.team_c, attendee=self.b_viewer)
        self.assert_listed(self.b_viewer, self.team_c, [])

    def test_the_share_ended(self):
        revoke_grant(self.grant, self.a_owner)
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_share_ended_with_a_seat_left_on_the_project(self):
        revoke_grant(self.grant, self.a_owner)
        ProjectMembers.objects.create(
            team=self.team_a, project=self.project, attendee=self.b_viewer
        )
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_person_was_removed_from_the_share(self):
        remove_external_participants(self.grant, [self.b_viewer.id], self.a_owner)
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_seat_on_the_project_is_gone(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.b_viewer).delete()
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_person_was_removed_from_the_guest_team(self):
        remove_team_member(self.team_b.team_id, self.b_viewer.id)
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_guest_team_membership_ended_with_a_seat_left_on_the_project(self):
        TeamMembers.objects.filter(team=self.team_b, attendee=self.b_viewer).update(is_deleted=True)
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_guest_team_was_deleted(self):
        TeamMaster.objects.filter(pk=self.team_b.pk).update(is_deleted=True)
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_two_teams_were_disconnected(self):
        revoke_connection(self.connect_a_and_b(), self.a_owner)
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_host_team_was_deleted(self):
        TeamMaster.objects.filter(pk=self.team_a.pk).update(is_deleted=True)
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_project_was_deleted(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assert_listed(self.b_viewer, self.team_b, [])

    def test_the_task_was_deleted(self):
        TaskMaster.objects.filter(task_id=self.task.task_id).update(is_deleted=True)
        self.assert_listed(self.b_viewer, self.team_b, self.on_no_task)

    def test_the_task_moved_to_an_unshared_project(self):
        TaskMaster.objects.filter(task_id=self.task.task_id).update(project=self.other_project())
        self.assert_listed(self.b_viewer, self.team_b, self.on_no_task)


class FetchToolTests(_SharedProject):
    def ctx(self, person, team):
        return ToolContext(team_id=str(team.team_id), user_id=str(person.id))

    def fetch(self, person, team):
        ctx = self.ctx(person, team)
        note_args = {"note_type": "task", "note_id": self.note.note_id}
        loose_args = {"note_type": "task", "note_id": self.loose.note_id}
        return (
            (fetch_task, {"task_id": self.task.task_id}, ctx),
            (fetch_note, note_args, ctx),
            (fetch_note, loose_args, ctx),
            (fetch_note_history, loose_args, ctx),
        )

    def assert_refused(self, person, team):
        for run, args, ctx in self.fetch(person, team):
            with self.subTest(tool=run.__module__), self.assertRaises(ToolError):
                run(args, ctx)

    def assert_opens(self, person, team):
        task, note, loose, _ = (run(args, ctx) for run, args, ctx in self.fetch(person, team))
        self.assertEqual(task["task_id"], self.task.task_id)
        self.assertEqual(note["note_id"], self.note.note_id)
        self.assertEqual(loose["note_id"], self.loose.note_id)

    def test_an_admitted_guest_opens_the_task_and_its_note(self):
        self.assert_opens(self.b_viewer, self.team_b)

    def test_the_host_opens_them_as_before(self):
        self.assert_opens(self.a_owner, self.team_a)

    def test_a_person_who_was_not_admitted_is_refused(self):
        self.assert_refused(self.b_editor, self.team_b)

    def test_a_team_the_project_is_not_shared_with_is_refused(self):
        TeamMembers.objects.create(team=self.team_c, attendee=self.b_viewer)
        self.assert_refused(self.b_viewer, self.team_c)

    def test_refused_after_the_share_ends(self):
        self.assert_opens(self.b_viewer, self.team_b)
        revoke_grant(self.grant, self.a_owner)
        ProjectMembers.objects.create(
            team=self.team_a, project=self.project, attendee=self.b_viewer
        )
        self.assert_refused(self.b_viewer, self.team_b)

    def test_refused_after_the_person_is_removed_from_the_share(self):
        remove_external_participants(self.grant, [self.b_viewer.id], self.a_owner)
        self.assert_refused(self.b_viewer, self.team_b)

    def test_refused_after_the_person_leaves_the_guest_team(self):
        TeamMembers.objects.filter(team=self.team_b, attendee=self.b_viewer).update(is_deleted=True)
        self.assert_refused(self.b_viewer, self.team_b)

    def test_refused_for_a_deleted_project(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assert_refused(self.b_viewer, self.team_b)

    def test_refused_for_a_deleted_task(self):
        TaskMaster.objects.filter(task_id=self.task.task_id).update(is_deleted=True)
        with self.assertRaises(ToolError):
            fetch_task({"task_id": self.task.task_id}, self.ctx(self.b_viewer, self.team_b))

    def test_a_third_teams_note_and_an_unshared_projects_note_are_refused(self):
        ctx = self.ctx(self.b_viewer, self.team_b)
        other = self.other_project()
        ProjectMembers.objects.create(team=self.team_a, project=other, attendee=self.b_viewer)
        for note in (
            self.make_note("x", self.task, team=self.team_c),
            self.make_note("y", None, team=self.team_c),
            self.make_note("z", None, project=other),
        ):
            with self.assertRaises(ToolError):
                fetch_note({"note_type": "task", "note_id": note.note_id}, ctx)

    def test_a_tool_that_changes_a_note_does_not_open_it_from_the_guest_team(self):
        args = {"note_type": "task", "note_id": self.loose.note_id}
        with self.assertRaises(ToolError):
            load_readable_note(args, self.ctx(self.b_viewer, self.team_b))


@override_settings(SEARCH_ENGINE=_mcp_enabled_everywhere())
class ConnectedAppTests(_SharedProject):
    """A connected app's key for the guest team."""

    def call(self, person, name, arguments):
        raw = generate_key()
        ApiKey.objects.create(
            user=person,
            team=self.team_b,
            name="bot",
            prefix=raw[:12],
            key_hash=hash_key(raw),
            scope=SCOPE_READ,
        )
        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {raw}")
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        response = self.client.post(f"{MCP}?team_id={self.team_b.team_id}", body, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["result"]

    def calls(self):
        return (
            ("get_task", {"task_id": str(self.task.task_id)}),
            ("get_note", {"note_type": "task", "note_id": str(self.note.note_id)}),
            ("get_note", {"note_type": "task", "note_id": str(self.loose.note_id)}),
        )

    def test_an_admitted_guest_reads_the_task_and_its_note(self):
        for name, arguments in self.calls():
            with self.subTest(tool=name):
                result = self.call(self.b_viewer, name, arguments)
                self.assertFalse(result.get("isError"), result)

    def test_a_person_who_was_not_admitted_is_refused(self):
        for name, arguments in self.calls():
            with self.subTest(tool=name):
                self.assertTrue(self.call(self.b_editor, name, arguments).get("isError"))


class SearchNeighbourTests(_SharedProject):
    """What a search of the guest team asks about the shared project besides the index."""

    def neighbours_asked_for(self, person, source):
        asked = []

        class Client:
            def search(self, index, body, **_):
                for clause in body["query"]["bool"]["filter"]:
                    asked.extend(clause.get("terms", {}).get("entity_id", []))
                return {"hits": {"hits": []}}

        hit = {
            "entity_type": "task",
            "entity_id": f"task:{source.task_id}",
            "task_id": source.task_id,
            "keyword_rank": 1,
            "score": 1.0,
        }
        engine._graph_expand(
            [hit],
            team_id=str(self.team_b.team_id),
            user_id=str(person.id),
            for_agent=True,
            client=Client(),
            index="tasks",
        )
        return asked

    def blocks(self, blocker, blocked):
        TaskDependency.objects.create(team=self.team_a, blocker_task=blocker, blocked_task=blocked)

    def test_the_shared_projects_dependencies_are_followed(self):
        self.blocks(self.task, self.parent)
        self.assertEqual(
            self.neighbours_asked_for(self.b_viewer, self.task), [f"task:{self.parent.task_id}"]
        )

    def test_a_dependency_reaching_an_unshared_project_is_not_followed(self):
        self.blocks(self.task, self.make_task("Elsewhere", project=self.other_project()))
        self.assertEqual(self.neighbours_asked_for(self.b_viewer, self.task), [])

    def test_no_dependency_is_followed_without_access(self):
        self.blocks(self.task, self.parent)
        self.assertEqual(self.neighbours_asked_for(self.b_editor, self.task), [])
        revoke_grant(self.grant, self.a_owner)
        self.assertEqual(self.neighbours_asked_for(self.b_viewer, self.task), [])

    def former(self, person):
        return engine._former_task_ids("OLD-7", str(self.team_b.team_id), str(person.id))

    def moved_task(self):
        old = self.other_project("Old Home")
        ProjectMaster.objects.filter(pk=old.pk).update(code="OLD")
        TaskNumberAlias.objects.create(project=old, number=7, task=self.task)

    def test_an_old_task_number_is_known(self):
        self.moved_task()
        self.assertEqual(self.former(self.b_viewer), {str(self.task.task_id)})

    def test_an_old_task_number_is_not_looked_up_without_access(self):
        self.moved_task()
        self.assertEqual(self.former(self.b_editor), set())
