"""Old skill reports (MIP-3663), cleaned by `prune_housekeeping` with the same periods as the other
reports: the reporter's note 90 days after the report was decided, the rest of the report 365 days
after it. A report that waits for a decision stays whole."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.utils import timezone

from origin.models.skills.skill_models import (
    REPORT_DISMISSED,
    REPORT_OPEN,
    REPORT_UPHELD,
    Skill,
    SkillReport,
)
from origin.services import housekeeping_prune as hp
from origin.tests.test_base import BaseAPITestCase

NOTE = "it asks for my password"


class SkillReportCleanUpTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        sleep = mock.patch("origin.services.housekeeping_prune.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.skill = Skill.objects.create(
            team=self.team, owner=self.user, slug="weekly", title="Weekly"
        )

    def report(self, *, decided_days=None, status=REPORT_UPHELD, note=NOTE):
        """A report decided `decided_days` ago, or one still waiting."""
        decided = decided_days is not None
        return SkillReport.objects.create(
            skill=self.skill,
            reporter=self.user2,
            reason="spam",
            text=note,
            status=status if decided else REPORT_OPEN,
            resolved_at=timezone.now() - timedelta(days=decided_days) if decided else None,
        )

    def run_prune(self, *args):
        out = StringIO()
        call_command("prune_housekeeping", *args, stdout=out)
        return out.getvalue()

    def note_of(self, row):
        return SkillReport.objects.get(pk=row.pk).text

    def test_the_note_goes_90_days_after_the_decision_and_the_report_stays(self):
        for status in (REPORT_UPHELD, REPORT_DISMISSED):
            with self.subTest(status=status):
                kept = self.report(decided_days=89, status=status)
                gone = self.report(decided_days=91, status=status)

                self.run_prune("--apply")

                self.assertEqual(self.note_of(kept), NOTE)
                self.assertEqual(self.note_of(gone), "")
                row = SkillReport.objects.get(pk=gone.pk)
                self.assertEqual(
                    (row.reason, row.status, row.reporter_id), ("spam", status, self.user2.pk)
                )

    def test_the_report_goes_one_year_after_the_decision(self):
        kept = self.report(decided_days=364)
        gone = self.report(decided_days=366)

        self.run_prune("--apply")

        self.assertTrue(SkillReport.objects.filter(pk=kept.pk).exists())
        self.assertFalse(SkillReport.objects.filter(pk=gone.pk).exists())
        self.assertTrue(Skill.objects.filter(pk=self.skill.pk).exists())

    def test_a_report_that_waits_for_a_decision_stays_however_old(self):
        row = self.report()
        SkillReport.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(days=2000)
        )

        self.run_prune("--apply")

        self.assertEqual(self.note_of(row), NOTE)

    def test_a_reopened_report_stays_even_with_an_old_decision_time(self):
        row = self.report(decided_days=2000)
        SkillReport.objects.filter(pk=row.pk).update(status=REPORT_OPEN)

        self.run_prune("--apply")

        self.assertEqual(self.note_of(row), NOTE)

    def test_a_dry_run_counts_and_changes_nothing(self):
        row = self.report(decided_days=91)

        text = self.run_prune()

        self.assertIn("[dry-run] skill_report_notes: would clear 1", text)
        self.assertIn("[dry-run] skill_reports: would delete 0", text)
        self.assertEqual(self.note_of(row), NOTE)

    def test_a_second_run_finds_nothing(self):
        self.report(decided_days=91)
        self.report(decided_days=91, note="")

        first = self.run_prune("--only", "skill_report_notes", "--apply")
        second = self.run_prune("--only", "skill_report_notes", "--apply")

        self.assertEqual(first.strip(), "skill_report_notes: cleared 1")
        self.assertEqual(second.strip(), "skill_report_notes: cleared 0")

    def test_more_notes_than_one_batch_are_all_cleared(self):
        for _ in range(5):
            self.report(decided_days=91)

        with mock.patch.object(hp, "BATCH_SIZE", 2):
            text = self.run_prune("--only", "skill_report_notes", "--apply")

        self.assertEqual(text.strip(), "skill_report_notes: cleared 5")
        self.assertFalse(SkillReport.objects.exclude(text="").exists())

    def test_the_periods_are_those_of_the_other_reports(self):
        self.assertEqual((hp.REPORT_TEXT_DAYS, hp.REPORT_DAYS), (90, 365))
