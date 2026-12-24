"""MIP-2628: a paused write nobody can decide any more is finished, for retention.

`/decide/` refuses a card older than `APPROVAL_WINDOW` (MIP-2613), so an abandoned run would keep
its question, answer text and proposed arguments for ever. `agent_runs` (180 d) takes it and
`agent_step_results` (30 d) blanks its earlier steps; a card still inside the window is left whole.

MIP-2631: `reap_stale_agent_runs` clears the `resume_context` of an expired card, and only that.
"""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.utils import timezone

from origin.search_engine.models import AgentRun, AgentStep
from origin.services import retention

from .test_agent_history_unanswered import HistoryBase

PERIODS = {
    "RETENTION_AGENT_RUNS_DAYS": "180",
    "RETENTION_AGENT_STEP_RESULTS_DAYS": "30",
}


@mock.patch.dict("os.environ", PERIODS)
class ExpiredPausedRunTests(HistoryBase):
    def paused_for(self, pause_age, run_age=None, session=None):
        """A run paused `pause_age` ago, after one read step of the same age."""
        run, token = self.paused(session or self.session(), final_answer_text="So far")
        AgentStep.objects.create(
            run=run,
            step_index=0,
            tool_name="search",
            summary="2 tasks found",
            result_json={"text": "private words"},
        )
        AgentStep.objects.filter(run=run).update(created_at=timezone.now() - pause_age)
        AgentRun.objects.filter(pk=run.pk).update(
            started_at=timezone.now() - (run_age or pause_age)
        )
        return run, token

    def purge(self, name, **kwargs):
        return retention.run_policy(retention.BY_NAME[name], **kwargs)

    def exists(self, run):
        return AgentRun.objects.filter(pk=run.pk).exists()

    def read_step(self, run):
        return AgentStep.objects.get(run=run, step_index=0)

    def test_an_expired_paused_run_past_the_period_goes_with_its_steps(self):
        run, _ = self.paused_for(timedelta(days=181))
        self.assertEqual(self.purge("agent_runs").changed, 1)
        self.assertFalse(self.exists(run))
        self.assertFalse(AgentStep.objects.filter(run_id=run.pk).exists())

    def test_an_expired_paused_run_inside_the_period_stays(self):
        run, _ = self.paused_for(timedelta(days=90))
        self.assertEqual(self.purge("agent_runs").changed, 0)
        self.assertTrue(self.exists(run))

    def test_an_old_run_with_a_live_card_is_neither_deleted_nor_blanked(self):
        """Asked long ago, paused again six days ago: the person can still approve it."""
        run, _ = self.paused_for(timedelta(days=6, hours=23), run_age=timedelta(days=400))
        AgentStep.objects.filter(run=run, step_index=0).update(
            created_at=timezone.now() - timedelta(days=400)
        )
        self.assertEqual(self.purge("agent_runs").changed, 0)
        self.assertEqual(self.purge("agent_step_results").changed, 0)
        self.assertEqual(self.read_step(run).result_json, {"text": "private words"})

    def test_a_paused_run_with_no_pending_step_stays(self):
        run = self.run_row(self.session(), status="awaiting_approval")
        AgentRun.objects.filter(pk=run.pk).update(started_at=timezone.now() - timedelta(days=400))
        self.assertEqual(self.purge("agent_runs").changed, 0)

    def test_step_output_is_blanked_but_the_pause_marker_stays(self):
        session = self.session()
        run, token = self.paused_for(timedelta(days=31), session=session)

        self.assertEqual(self.purge("agent_step_results").changed, 1)

        read = self.read_step(run)
        self.assertEqual((read.summary, read.result_json), ("", None))
        # The card must still read as expired: History says so, and /decide/ refuses it.
        (turn,) = self.turns(session)
        self.assertIs(turn["approval_expired"], True)
        resp = self.post(run, token)
        self.assertEqual(resp.status_code, 410, resp.content)
        self.assertEqual(self.purge("agent_step_results").changed, 0)

    def test_a_run_whose_steps_were_blanked_is_still_deleted_later(self):
        run, _ = self.paused_for(timedelta(days=181))
        self.purge("agent_step_results")
        self.assertEqual(self.purge("agent_runs").changed, 1)
        self.assertFalse(self.exists(run))

    def test_a_dry_run_counts_and_changes_nothing(self):
        expired, _ = self.paused_for(timedelta(days=181))
        self.paused_for(timedelta(days=1), run_age=timedelta(days=181))
        self.assertEqual(self.purge("agent_runs", dry_run=True).matched, 1)
        self.assertEqual(self.purge("agent_step_results", dry_run=True).matched, 1)
        self.assertTrue(self.exists(expired))
        self.assertIsNotNone(self.read_step(expired).result_json)


KEPT = {"scope": None, "scoped": "private summary", "rest": None}


class ExpiredCardContextTests(HistoryBase):
    """MIP-2631: the prompt context kept for a decision goes once nobody can make it."""

    paused_for = ExpiredPausedRunTests.paused_for

    def paused_with_context(self, pause_age, session=None, **kwargs):
        run, token = self.paused_for(pause_age, session=session, **kwargs)
        AgentRun.objects.filter(pk=run.pk).update(resume_context=KEPT)
        return run, token

    def reap(self, *args):
        out = StringIO()
        call_command("reap_stale_agent_runs", *args, stdout=out)
        return out.getvalue()

    def row(self, run):
        return AgentRun.objects.get(pk=run.pk)

    def test_an_expired_card_loses_its_context_and_still_reads_as_expired(self):
        session = self.session()
        run, token = self.paused_with_context(
            timedelta(days=7, hours=1, minutes=1), session=session
        )

        self.assertIn("Cleared the saved context of 1 expired", self.reap())

        row = self.row(run)
        self.assertIsNone(row.resume_context)
        self.assertEqual((row.status, row.final_answer_text), ("awaiting_approval", "So far"))
        self.assertEqual(str(row.pending_approval_token), str(token))
        (turn,) = self.turns(session)
        self.assertIs(turn["approval_expired"], True)
        self.assertEqual(self.post(run, token).status_code, 410)
        self.assertNotIn("Cleared", self.reap())

    def test_a_live_card_keeps_its_context(self):
        run, _ = self.paused_with_context(timedelta(days=6, hours=23))
        self.assertNotIn("Cleared", self.reap())
        self.assertEqual(self.row(run).resume_context, KEPT)

    def test_a_card_that_has_only_just_expired_keeps_its_context(self):
        """A `/decide/` that passed its check a moment ago may still be about to resume it."""
        run, _ = self.paused_with_context(timedelta(days=7, minutes=1))
        self.reap()
        self.assertEqual(self.row(run).resume_context, KEPT)

    def test_it_is_cleared_in_the_same_pass_that_closes_a_stale_run(self):
        expired, _ = self.paused_with_context(timedelta(days=8))
        stuck = self.run_row(self.session(), status="running")
        AgentRun.objects.filter(pk=stuck.pk).update(started_at=timezone.now() - timedelta(days=1))
        self.reap()
        self.assertEqual(self.row(stuck).status, "error")
        self.assertIsNone(self.row(expired).resume_context)

    def test_an_old_run_paused_again_recently_keeps_its_context(self):
        run, _ = self.paused_with_context(timedelta(days=1), run_age=timedelta(days=400))
        AgentStep.objects.filter(run=run, step_index=0).update(
            created_at=timezone.now() - timedelta(days=400)
        )
        self.reap()
        self.assertEqual(self.row(run).resume_context, KEPT)

    def test_a_run_that_is_not_paused_is_left_alone(self):
        """Approved just in time: it is `running` again, with an old step still marked."""
        run, _ = self.paused_with_context(timedelta(days=8))
        AgentRun.objects.filter(pk=run.pk).update(status="running", started_at=timezone.now())
        self.reap()
        self.assertEqual(self.row(run).resume_context, KEPT)

    def test_a_dry_run_counts_and_changes_nothing(self):
        run, _ = self.paused_with_context(timedelta(days=8))
        self.assertIn("Would clear the saved context of 1 expired", self.reap("--dry-run"))
        self.assertEqual(self.row(run).resume_context, KEPT)
