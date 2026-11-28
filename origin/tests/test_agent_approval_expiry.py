"""MIP-2613: a paused AI write can be approved for 7 days, and only by someone still in the run's team.

* `/decide/` refuses a card older than `APPROVAL_WINDOW` (410, `code: approval_expired`) for approve
  and reject alike, spends nothing and runs nothing;
* the history says the same: no card, and `approval_expired: true` on the turn;
* `/decide/` refuses someone no longer in the run's team (404 "Team not found.", as an ask does).
  A write tool's own permission check does not cover this: `create_todo_item` has none.
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from origin.models.chat.todo_models import ToDoItem
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.search_engine import agent_views
from origin.search_engine.agent import undo
from origin.search_engine.models import AgentRun, AgentStep

from .test_agent_history_unanswered import HistoryBase


class ApprovalWindowTests(HistoryBase):
    def aged(self, run, age):
        AgentStep.objects.filter(run=run).update(created_at=timezone.now() - age)

    def test_the_window_is_undos(self):
        self.assertEqual(agent_views.APPROVAL_WINDOW, undo.UNDO_WINDOW)
        self.assertEqual(agent_views.APPROVAL_WINDOW, timedelta(days=7))

    def test_an_expired_ask_cannot_be_approved_or_rejected(self):
        tool = self.fake("add_comment")["add_comment"]
        for decision in ("approve", "reject"):
            run, token = self.paused(self.session())
            self.aged(run, timedelta(days=7, minutes=1))
            resp = self.post(run, token, decision)
            self.assertEqual(resp.status_code, 410, resp.content)
            self.assertEqual(resp.json()["code"], "approval_expired")
            self.assert_still_awaiting(run, token)
            step = AgentStep.objects.get(run=run)
            self.assertEqual((step.decision, step.decided_at), ("", None))
        self.assertEqual(tool.calls, [])

    def test_an_expired_ask_with_edits_is_refused_as_expired(self):
        tool = self.fake("add_comment")["add_comment"]
        run, token = self.paused(self.session())
        self.aged(run, timedelta(days=8))
        resp = self.post(run, token, edited_args={"body_text": "new words"})
        self.assertEqual(resp.status_code, 410, resp.content)
        self.assertEqual(tool.calls, [])

    def test_a_card_just_inside_the_window_still_runs(self):
        tool = self.fake("add_comment")["add_comment"]
        run, token = self.paused(self.session())
        self.aged(run, timedelta(days=6, hours=23))
        self.events(self.post(run, token))
        self.assertEqual(len(tool.calls), 1)

    def test_the_age_counts_from_the_pause_not_from_the_ask(self):
        """A run asked long ago whose current card is new (it paused again) is still live."""
        tool = self.fake("add_comment")["add_comment"]
        run, token = self.paused(self.session())
        AgentRun.objects.filter(pk=run.pk).update(started_at=timezone.now() - timedelta(days=30))
        self.events(self.post(run, token))
        self.assertEqual(len(tool.calls), 1)

    def test_history_gives_no_card_and_says_expired(self):
        session = self.session()
        run, _ = self.paused(session)
        self.aged(run, timedelta(days=8))
        (turn,) = self.turns(session)
        self.assertEqual(turn["status"], "awaiting_approval")
        self.assertIsNone(turn["pending_approval"])
        self.assertIs(turn["approval_expired"], True)

    def test_history_marks_every_expired_turn_not_only_the_last(self):
        session = self.session()
        old, _ = self.paused(session)
        self.aged(old, timedelta(days=8))
        self.paused(session)
        first, last = self.turns(session)
        self.assertIs(first["approval_expired"], True)
        self.assertNotIn("approval_expired", last)
        self.assertIsNotNone(last["pending_approval"])


class LeftTheTeamTests(HistoryBase):
    def leave(self):
        TeamMembers.objects.filter(team=self.team, attendee=self.user).delete()
        TeamMaster.objects.filter(pk=self.team.pk).update(owner=self.other)

    def test_someone_removed_from_the_team_cannot_run_the_write(self):
        # The real tool: it has no team check of its own, so only `/decide/` can stop this.
        run, token = self.paused(
            self.session(), tool_name="create_todo_item", arguments={"title": "After I left"}
        )
        self.leave()
        resp = self.post(run, token)
        self.assertEqual(resp.status_code, 404, resp.content)
        self.assertEqual(resp.json(), {"error": "Team not found."})
        self.assertFalse(ToDoItem.objects.filter(title="After I left").exists())
        self.assert_still_awaiting(run, token)

    def test_nor_reject_it(self):
        run, token = self.paused(self.session())
        self.leave()
        resp = self.post(run, token, "reject")
        self.assertEqual(resp.status_code, 404, resp.content)
        self.assert_still_awaiting(run, token)

    def test_a_member_runs_the_same_write(self):
        run, token = self.paused(
            self.session(), tool_name="create_todo_item", arguments={"title": "Still here"}
        )
        self.events(self.post(run, token))
        self.assertTrue(ToDoItem.objects.filter(title="Still here").exists())
