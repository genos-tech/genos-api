"""The in-app assistant acts only in a team that is not deleted (MIP-3681).

The ask, the resume after an approval, Undo and the two summaries take a team from the request or
from the stored run. Each asks `participates_in_live_team`, so a deleted team is answered like a
team the person is not in, also to its owner and to a person who still has a member row.
"""

from __future__ import annotations

import uuid
from unittest import mock

from origin.models.common.team_models import TeamMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine import agent_views
from origin.search_engine.models import AgentRun, AgentSession, AiRequestCost
from origin.tests.ask_ref_fixtures import AskRefWorld
from origin.tests.test_agent_decide_edits import DecideEditBase
from origin.tests.test_agent_undo_endpoint import UndoBase

NOTE_SUMMARY = "/api/v2/agent/note-summary/"
THREAD_SUMMARY = "/api/v2/agent/thread-summary/"


def delete_team(team):
    TeamMaster.objects.filter(pk=team.pk).update(is_deleted=True)


def agent_rows():
    return (AgentSession.objects.count(), AgentRun.objects.count(), AiRequestCost.objects.count())


class AskAndSummariesTests(AskRefWorld):
    """`a_owner` owns team A; `a_editor` is a member of it with a row."""

    def test_an_ask_in_a_deleted_team_is_refused(self):
        delete_team(self.team_a)
        for user in (self.a_owner, self.a_editor):
            with self.subTest(user=user.username):
                self.authenticate(user)
                resp, captured = self.ask()

                self.assertEqual(resp.status_code, 404, resp.content)
                self.assertEqual(resp.json(), {"error": "Team not found."})
                self.assertEqual(captured, {})
        self.assertEqual(agent_rows(), (0, 0, 0))

    def test_an_ask_in_a_live_team_is_answered(self):
        resp, captured = self.ask()

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(captured["ctx"].team_id, str(self.team_a.team_id))

    def test_a_note_of_a_deleted_team_is_not_summarised(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team_a, owner=self.a_owner, title="Plan", body=[]
        )
        delete_team(self.team_a)
        with mock.patch.object(agent_views, "peek_cached_note_summary") as peek:
            resp = self.client.post(
                NOTE_SUMMARY,
                {"team_id": str(self.team_a.team_id), "note_type": 1, "note_id": note.note_id},
                format="json",
            )

        self.assertEqual(resp.status_code, 404, resp.content)
        peek.assert_not_called()

    def test_a_thread_is_not_summarised_in_a_deleted_team(self):
        delete_team(self.team_a)
        with (
            mock.patch.object(agent_views, "peek_cached_summary") as peek,
            mock.patch.object(agent_views, "regenerate_summary") as regenerate,
        ):
            resp = self.client.post(
                THREAD_SUMMARY,
                {
                    "team_id": str(self.team_a.team_id),
                    "chat_type": 2,
                    "chat_id": str(uuid.uuid4()),
                    "thread_id": str(uuid.uuid4()),
                },
                format="json",
            )

        self.assertEqual(resp.status_code, 404, resp.content)
        self.assertEqual(resp.json(), {"error": "Team not found."})
        peek.assert_not_called()
        regenerate.assert_not_called()


class ResumeTests(DecideEditBase):
    def test_an_approval_in_a_deleted_team_runs_nothing(self):
        fakes = self.fake("create_task")
        run, token, _step = self.pause("create_task", {"title": "Ship it", "project_id": 4})
        delete_team(self.team)

        resp = self.post(run, token)

        self.assertEqual(resp.status_code, 404, resp.content)
        self.assertEqual(resp.json(), {"error": "Team not found."})
        self.assertEqual(fakes["create_task"].calls, [])
        self.assert_still_awaiting(run, token)

    def test_a_deleted_team_gets_no_approval_card(self):
        self.fake("create_task")
        session = AgentSession.objects.create(team_id=str(self.team.pk), user_id=str(self.user.id))
        run, _token, _step = self.pause(
            "create_task", {"title": "Ship it", "project_id": 4}, session=session
        )
        self.assertIsNotNone(agent_views._pending_card_of(session, run))
        delete_team(self.team)

        self.assertIsNone(agent_views._pending_card_of(session, run))


class UndoTests(UndoBase):
    def test_a_change_in_a_deleted_team_is_not_undone(self):
        run, step = self.go(
            "create_task", {"title": "Fresh", "project_id": self.project.project_id}
        )
        delete_team(self.team)

        self.refused(run, step, "permission_lost", 403)

        self.assertEqual(TaskMaster.objects.get(title="Fresh").status, "Open")
