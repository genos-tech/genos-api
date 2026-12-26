"""A search over all content finds, of a project another team shared with the searched one, what
that team can open there.

Team B's lists hold the shared project, its tasks (and so their comments) and its milestones, and a
Notes lists hold the project's notes, on a task or on none. The index rows of all of these carry the
host team. A note filed under a third team is in none of those lists.

Team A shares a project with team B; `b_viewer` is admitted and `b_editor` is not. The index is the
stand-in of `test_search_one_chat_mip3747` over the real task, milestone and note chunkers, and a
test that ends an access reuses the index built before, so its rows still name the person.
"""

from unittest import mock

from django.conf import settings
from django.test import override_settings

from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine import search as engine
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.search_kb import _run as search_kb
from origin.search_engine.chunkers.milestone_chunker import iter_milestone_chunks
from origin.search_engine.chunkers.note_chunker import iter_task_note_chunks
from origin.search_engine.chunkers.task_chunker import iter_task_chunks
from origin.services.external_grants import (
    add_external_participants,
    remove_external_participants,
    revoke_grant,
)
from origin.services.team_membership import remove_team_member

from .block_support import said
from .cross_team_fixtures import CrossTeamTestCase
from .test_search_one_chat_mip3747 import URL, Index, _passes

WORD = "turbopump"


class ProjectIndex(Index):
    def __init__(self):
        sources = (iter_task_chunks, iter_milestone_chunks, iter_task_note_chunks)
        self.docs = [c.to_dict() for source in sources for e in source() for c in e.chunks]
        self.bodies = []


class SharedProjectSearchTests(CrossTeamTestCase):
    def setUp(self):
        super().setUp()
        self.grant = self.active_project_grant()
        add_external_participants(self.grant, [self.b_viewer.id], self.b_owner)
        ProjectMembers.objects.get_or_create(
            team=self.team_a, project=self.project, attendee=self.a_owner
        )
        self.task = self.make_task(f"Replace the {WORD}")
        self.commented = self.make_task("Weekly check")
        TaskComments.objects.create(
            task=self.commented,
            sender=self.a_owner,
            comment_id=1,
            comment_body=said(f"the {WORD} is loose"),
        )
        self.milestone = MilestoneMaster.objects.create(
            team=self.team_a, project=self.project, title=f"{WORD} rebuild"
        )
        self.note = TaskNoteMaster.objects.create(
            team=self.team_a,
            project=self.project,
            task=self.task,
            owner=self.a_owner,
            title="Findings",
            body=said(f"the {WORD} drawings"),
        )
        self.loose = TaskNoteMaster.objects.create(
            team=self.team_a,
            project=self.project,
            owner=self.a_owner,
            title="Project plan",
            body=said(f"the {WORD} schedule"),
        )

    def make_task(self, title, project=None):
        return TaskMaster.objects.create(
            team=self.team_a,
            project=project or self.project,
            title=title,
            reporter=self.a_owner,
            status="Open",
        )

    @property
    def shared_work(self):
        return {
            f"note:task:{self.loose.note_id}",
            f"task:{self.task.task_id}",
            f"task:{self.commented.task_id}",
            f"milestone:{self.milestone.milestone_id}",
            f"note:task:{self.note.note_id}",
        }

    def found(self, person, team, index, query=WORD, **options):
        self.authenticate(person)
        body = {
            "query": query,
            "team_id": str(team.team_id),
            "use_vector": False,
            # Every match, however far below the first one it ranks.
            "min_score_ratio": 0,
            "min_score": 0,
            **options,
        }
        with mock.patch.object(engine, "get_client", return_value=index):
            response = self.client.post(URL, body, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        return {row["entity_id"] for row in response.json()["results"]}

    def passes(self, row, person, team, **options):
        clauses = engine._build_filter(
            str(team.team_id), str(person.id), None, None, None, **options
        )
        return all(_passes(row, clause) for clause in clauses)

    def row(self, entity_type="task", readers=None, project=None):
        return {
            "entity_type": entity_type,
            "project_id": str((project or self.project).project_id),
            "team_id": str(self.team_a.team_id),
            "acl_user_ids": [str(p.id) for p in readers or (self.b_viewer,)],
        }

    def note_row(self, entity_type="note", readers=None, project=None):
        return {
            **self.row(entity_type, readers, project),
            "note_type": "task",
            "task_id": str(self.task.task_id),
        }

    def loose_row(self, entity_type="note", readers=None, project=None):
        row = self.note_row(entity_type, readers, project)
        del row["task_id"]
        return row

    def listed_task_ids(self, person, team):
        self.authenticate(person)
        response = self.client.get(
            "/api/v2/task/meta/",
            {"team_id": str(team.team_id), "user_id": str(person.id)},
        )
        self.assertEqual(response.status_code, 200, response.content)
        return {row["taskId"] for row in response.json()}

    def opened_note_ids(self, person, team):
        """The ids of the notes on the task, as the task view in `team` asks for them."""
        self.authenticate(person)
        response = self.client.get(
            "/api/v2/note/task/",
            {
                "team_id": str(team.team_id),
                "project_id": self.project.project_id,
                "task_id": self.task.task_id,
            },
        )
        return [row["noteId"] for row in response.json()] if response.status_code == 200 else []

    # What the lists of team B show, and search beside them.

    def test_the_task_list_of_the_guest_team_shows_the_tasks(self):
        both = {self.task.task_id, self.commented.task_id}
        self.assertTrue(both <= self.listed_task_ids(self.b_viewer, self.team_b))
        self.assertFalse(both & self.listed_task_ids(self.b_editor, self.team_b))

    def test_the_task_view_of_the_guest_team_shows_the_note(self):
        self.assertEqual(self.opened_note_ids(self.b_viewer, self.team_b), [self.note.note_id])
        self.assertEqual(self.opened_note_ids(self.b_editor, self.team_b), [])

    def test_the_guest_team_finds_the_tasks_comments_milestones_and_notes(self):
        found = self.found(self.b_viewer, self.team_b, ProjectIndex())
        self.assertEqual(found, self.shared_work)

    def test_the_host_team_finds_them_as_before(self):
        self.assertEqual(self.found(self.a_owner, self.team_a, ProjectIndex()), self.shared_work)

    def test_the_summary_of_a_note_on_a_task_is_found(self):
        self.assertTrue(self.passes(self.note_row("note_summary"), self.b_viewer, self.team_b))

    def test_the_summary_of_a_note_on_no_task_is_found(self):
        self.assertTrue(self.passes(self.loose_row("note_summary"), self.b_viewer, self.team_b))

    def test_a_note_filed_under_a_third_team_is_not_found(self):
        TaskNoteMaster.objects.all().update(team=self.team_c)
        found = self.found(self.b_viewer, self.team_b, ProjectIndex())
        self.assertNotIn(f"note:task:{self.note.note_id}", found)
        self.assertNotIn(f"note:task:{self.loose.note_id}", found)

    def test_other_kinds_of_note_row_are_not_found(self):
        for kind in ("personal", "chat"):
            row = {**self.note_row(), "note_type": kind}
            self.assertFalse(self.passes(row, self.b_viewer, self.team_b))

    def test_a_project_filter_and_a_task_number_find_them(self):
        index = ProjectIndex()
        found = self.found(self.b_viewer, self.team_b, index, project_ids=[self.project.project_id])
        self.assertEqual(found, self.shared_work)
        row = self.row()
        self.assertFalse(self.passes(row, self.b_viewer, self.team_b, project_ids=["0"]))

    def test_another_project_of_the_host_team_is_not_found(self):
        other = ProjectMaster.objects.create(
            team=self.team_a,
            project_name="Unshared Project",
            owner=self.a_owner,
            project_system_user=self.a_owner,
        )
        self.make_task(f"Order a {WORD}", project=other)
        self.assertEqual(self.found(self.b_viewer, self.team_b, ProjectIndex()), self.shared_work)
        for row in (self.row(project=other), self.loose_row(project=other)):
            self.assertFalse(self.passes(row, self.b_viewer, self.team_b))

    def test_the_access_list_is_still_asked(self):
        row = self.row(readers=[self.a_owner])
        self.assertFalse(self.passes(row, self.b_viewer, self.team_b))

    # Every way of not having access.

    def assert_finds_nothing(self, person, team, index):
        self.assertEqual(self.found(person, team, index), set())
        rows = [self.row(kind, readers=[person]) for kind in ("task", "milestone")]
        rows += [self.note_row(kind, readers=[person]) for kind in ("note", "note_summary")]
        rows += [self.loose_row(kind, readers=[person]) for kind in ("note", "note_summary")]
        for row in rows:
            self.assertFalse(self.passes(row, person, team), row["entity_type"])

    def test_a_guest_who_was_not_admitted_finds_nothing(self):
        self.assert_finds_nothing(self.b_editor, self.team_b, ProjectIndex())

    def test_a_team_it_is_not_shared_with_finds_nothing(self):
        TeamMembers.objects.create(team=self.team_c, attendee=self.b_viewer)
        self.assert_finds_nothing(self.b_viewer, self.team_c, ProjectIndex())

    def test_ending_the_share_removes_the_results(self):
        index = ProjectIndex()
        self.assertEqual(self.found(self.b_viewer, self.team_b, index), self.shared_work)
        revoke_grant(self.grant, self.a_owner)
        self.assert_finds_nothing(self.b_viewer, self.team_b, index)

    def test_an_ended_share_counts_even_with_a_seat_left_on_the_project(self):
        index = ProjectIndex()
        revoke_grant(self.grant, self.a_owner)
        ProjectMembers.objects.create(
            team=self.team_a, project=self.project, attendee=self.b_viewer
        )
        self.assertFalse(self.passes(self.row(), self.b_viewer, self.team_b))
        self.assertEqual(self.found(self.b_viewer, self.team_b, index), set())

    def test_removing_the_person_from_the_share_removes_the_results(self):
        index = ProjectIndex()
        remove_external_participants(self.grant, [self.b_viewer.id], self.a_owner)
        self.assert_finds_nothing(self.b_viewer, self.team_b, index)

    def test_removing_the_person_from_the_guest_team_removes_the_results(self):
        index = ProjectIndex()
        remove_team_member(self.team_b.team_id, self.b_viewer.id)
        self.authenticate(self.b_viewer)
        body = {"query": WORD, "team_id": str(self.team_b.team_id), "use_vector": False}
        with mock.patch.object(engine, "get_client", return_value=index):
            response = self.client.post(URL, body, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.passes(self.row(), self.b_viewer, self.team_b))

    def test_a_deleted_project_is_not_found(self):
        index = ProjectIndex()
        ProjectMaster.objects.filter(pk=self.project.pk).update(is_deleted=True)
        self.assert_finds_nothing(self.b_viewer, self.team_b, index)

    def test_a_deleted_host_team_is_not_found(self):
        index = ProjectIndex()
        TeamMaster.objects.filter(pk=self.team_a.pk).update(is_deleted=True)
        self.assert_finds_nothing(self.b_viewer, self.team_b, index)

    def test_a_failed_lookup_leaves_the_team_alone(self):
        lookup = "origin.views.utils.scope_guards.shared_projects_by_team"
        with mock.patch(lookup, side_effect=RuntimeError):
            self.assertFalse(self.passes(self.row(), self.b_viewer, self.team_b))

    def test_a_search_of_chats_only_does_not_look_the_projects_up(self):
        with mock.patch("origin.views.utils.scope_guards.shared_projects_by_team") as lookup:
            engine._team_clause(str(self.team_b.team_id), str(self.b_viewer.id), ["chat"])
        lookup.assert_not_called()

    # Genos's own assistant asks the same engine.

    @override_settings(
        SEARCH_ENGINE={
            **settings.SEARCH_ENGINE,
            "RAG_USE_QUERY_REWRITE": False,
            "RAG_USE_RERANKER": False,
            "RAG_GRAPH_EXPANSION": False,
        }
    )
    def test_ask_finds_them_and_stops_when_the_share_ends(self):
        index = ProjectIndex()
        ctx = ToolContext(team_id=str(self.team_b.team_id), user_id=str(self.b_viewer.id))
        arguments = {"query": WORD, "entity_types": ["task"]}
        with (
            mock.patch.object(engine, "get_client", return_value=index),
            mock.patch.object(engine, "embed_one", return_value=[0.0]),
            mock.patch.object(engine, "_run_vector", return_value=[]),
        ):
            found = search_kb(arguments, ctx)["matches"]
            self.assertEqual(len(found), 2, found)
            revoke_grant(self.grant, self.a_owner)
            self.assertEqual(search_kb(arguments, ctx)["matches"], [])
