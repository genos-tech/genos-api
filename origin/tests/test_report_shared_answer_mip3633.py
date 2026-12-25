"""Reporting a teammate's collected answer (MIP-3633): whoever search shows it to may report it,
by the same rule (`shared_answers.readable_hits`), and nobody else.

No LLM and no OpenSearch: the harness of `test_shared_answers_access`.
"""

import json

from django.test import override_settings

from origin.models.common.content_report_models import (
    ContentReport,
    ContentReportText,
    ReportAudience,
)
from origin.models.common.user_models import CustomUser
from origin.search_engine.models import AgentRun
from origin.services import content_reports
from origin.services.deleted_account_leftovers import _anonymise_reports

from .test_shared_answers_access import AnswerAccessTestCase

REPORTS = "/api/v3/reports/"


@override_settings(REPORT_AND_BLOCK_ENABLED=True)
class ReportASharedAnswerTests(AnswerAccessTestCase):
    def report(self, run, client=None, **item):
        return (client or self.client2).post(
            REPORTS,
            {
                "item": {"kind": "assistant_answer", "runId": str(run.run_id), **item},
                "reason": "other",
            },
            format="json",
        )

    def copy(self, res):
        words = ContentReportText.objects.get(report=res.data["report"]["id"])
        return json.loads(words.item_copy)

    def test_a_teammate_who_is_shown_the_answer_can_report_it_to_support(self):
        run = self.collect_task_answer()
        self.assertTrue(self.found(client=self.client2), "the answer is shown to them")

        res = self.report(run)

        self.assertEqual(res.status_code, 201, res.data)
        report = ContentReport.objects.get()
        self.assertEqual(report.audience, ReportAudience.SUPPORT)
        self.assertEqual(report.reported_user_id, self.user.pk)
        self.assertEqual(self.copy(res)["text"], run.final_answer_text)
        self.assertNotIn("question", self.copy(res))

    def test_the_question_goes_with_it_only_when_allowed(self):
        run = self.collect_task_answer()

        res = self.report(run, includeQuestion=True)

        self.assertEqual(self.copy(res)["question"], run.query)

    def test_an_answer_that_is_not_shown_cannot_be_reported(self):
        run = self.collect_task_answer()

        CustomUser.objects.filter(pk=self.user.pk).update(share_answers_with_team=False)
        self.assertEqual(self.report(run).status_code, 404)

        CustomUser.objects.filter(pk=self.user.pk).update(share_answers_with_team=True)
        AgentRun.objects.filter(pk=run.pk).update(withheld_from_team_answers=True)
        self.assertEqual(self.report(run).status_code, 404)
        self.assertFalse(ContentReport.objects.exists())

    def test_somebody_outside_the_team_cannot_report_it(self):
        run = self.collect_task_answer()
        outsider = CustomUser.objects.create_user(
            username="outsider-3633", email="outsider-3633@test.com", password="testpass123"
        )
        self.client2.force_authenticate(user=outsider)

        self.assertEqual(self.report(run).status_code, 404)

    def test_the_asker_never_reads_a_report_of_their_answer_also_as_support(self):
        self.assertEqual(self.report(self.collect_task_answer()).status_code, 201)
        CustomUser.objects.filter(pk=self.user.pk).update(is_staff=True)
        self.user.refresh_from_db()

        self.assertFalse(content_reports.readable_reports(self.user).exists())

    def test_the_copy_goes_with_the_askers_account_and_not_with_the_reporters(self):
        res = self.report(self.collect_task_answer())

        _anonymise_reports([str(self.user2.pk)])
        self.assertIn("text", self.copy(res))

        _anonymise_reports([str(self.user.pk)])
        words = ContentReportText.objects.get(report=res.data["report"]["id"])
        self.assertEqual(words.item_copy, "")

    def test_the_question_can_be_added_by_reporting_again(self):
        run = self.collect_task_answer()
        first = self.report(run)

        again = self.report(run, includeQuestion=True)

        self.assertEqual(again.data["report"]["id"], first.data["report"]["id"])
        self.assertEqual(self.copy(again)["question"], run.query)
