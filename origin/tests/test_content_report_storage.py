"""How long reports, blocks and allowed words stay, and what account deletion and the account export
do with them (MIP-3627)."""

import json
import uuid
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from origin.models.common.content_report_models import (
    ContentReport,
    ContentReportText,
    ReportAudience,
    ReportKind,
    ReportReason,
    ReportStatus,
    TeamAllowedWord,
    UserBlock,
)
from origin.models.common.team_models import TeamMaster
from origin.models.common.user_models import CustomUser
from origin.services import housekeeping_prune
from origin.services.account_deletion import _delete_personal_data
from origin.services.account_export import build_export
from origin.services.deleted_account_leftovers import prune
from origin.services.team_purge import survey
from origin.tests.test_base import BaseAPITestCase

NOTE = "zebra-note"
COPY = "quokka-copy"


class StorageBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.user3 = CustomUser.objects.create_user(
            username="third", email="third@example.com", password="thirdpass123"
        )

    def report(self, *, reporter=None, about=None, kind=ReportKind.MESSAGE, answered_days=None):
        answered = answered_days is not None
        row = ContentReport.objects.create(
            team=self.team,
            reporter=reporter or self.user,
            reported_user=about,
            kind=kind,
            item_key=str(uuid.uuid4()),
            reason=ReportReason.SPAM,
            audience=ReportAudience.TEAM,
            status=ReportStatus.ANSWERED if answered else ReportStatus.OPEN,
            answered_at=timezone.now() - timedelta(days=answered_days) if answered else None,
        )
        ContentReportText.objects.create(report=row, note=NOTE, item_copy=COPY)
        return row

    def text(self, row):
        return ContentReportText.objects.get(report=row)


class CleanUpTests(StorageBase):
    def run_prune(self):
        call_command("prune_housekeeping", "--apply", stdout=StringIO())

    def test_the_words_go_90_days_after_the_answer_and_the_report_stays(self):
        kept, gone = self.report(answered_days=89), self.report(answered_days=91)

        self.run_prune()

        self.assertEqual(self.text(kept).note, NOTE)
        self.assertFalse(ContentReportText.objects.filter(report=gone).exists())
        self.assertTrue(ContentReport.objects.filter(pk=gone.pk).exists())

    def test_the_report_goes_one_year_after_the_answer(self):
        kept, gone = self.report(answered_days=364), self.report(answered_days=366)

        self.run_prune()

        self.assertTrue(ContentReport.objects.filter(pk=kept.pk).exists())
        self.assertFalse(ContentReport.objects.filter(pk=gone.pk).exists())

    def test_a_report_nobody_answered_stays_however_old(self):
        row = self.report()
        ContentReport.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(days=2000)
        )

        self.run_prune()

        self.assertEqual(self.text(row).item_copy, COPY)

    def test_the_periods_are_the_decided_ones(self):
        self.assertEqual(housekeeping_prune.REPORT_TEXT_DAYS, 90)
        self.assertEqual(housekeeping_prune.REPORT_DAYS, 365)


class StoredFormTests(StorageBase):
    def test_the_words_are_encrypted_in_the_database(self):
        row = self.report()
        with connection.cursor() as cur:
            cur.execute(
                "SELECT note, item_copy FROM content_report_text WHERE report_id = %s", [row.pk]
            )
            stored = " ".join(cur.fetchone())

        self.assertNotIn(NOTE, stored)
        self.assertNotIn(COPY, stored)
        self.assertEqual((self.text(row).note, self.text(row).item_copy), (NOTE, COPY))

    def test_one_open_report_per_person_and_item(self):
        row = self.report()
        same = {
            "reporter": self.user,
            "kind": row.kind,
            "item_key": row.item_key,
            "reason": ReportReason.OTHER,
            "audience": ReportAudience.TEAM,
        }
        with self.assertRaises(IntegrityError), transaction.atomic():
            ContentReport.objects.create(**same)

        ContentReport.objects.filter(pk=row.pk).update(
            status=ReportStatus.ANSWERED, answered_at=timezone.now()
        )
        ContentReport.objects.create(**same)

    def test_nobody_blocks_themselves_and_a_pair_is_stored_once(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            UserBlock.objects.create(blocker=self.user, blocked=self.user)
        UserBlock.objects.create(blocker=self.user, blocked=self.user2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            UserBlock.objects.create(blocker=self.user, blocked=self.user2)


class AccountDeletionTests(StorageBase):
    def test_the_reporter_leaves(self):
        row = self.report(reporter=self.user2, about=self.user3)

        _delete_personal_data(self.user2)

        row.refresh_from_db()
        self.assertIsNone(row.reporter_id)
        self.assertEqual(row.reported_user_id, self.user3.pk)
        self.assertEqual((self.text(row).note, self.text(row).item_copy), ("", COPY))

    def test_the_reporters_own_conversation_goes_with_them(self):
        row = self.report(reporter=self.user2, kind=ReportKind.ASSISTANT_ANSWER)

        _delete_personal_data(self.user2)

        self.assertEqual((self.text(row).note, self.text(row).item_copy), ("", ""))

    def test_the_reported_person_leaves(self):
        message = self.report(about=self.user2)
        person = self.report(about=self.user2, kind=ReportKind.PERSON)

        _delete_personal_data(self.user2)

        for row in (message, person):
            row.refresh_from_db()
            self.assertEqual(row.reported_user_id, self.user2.pk)
            self.assertEqual(row.reporter_id, self.user.pk)
            self.assertEqual(self.text(row).note, NOTE)
        self.assertEqual(self.text(message).item_copy, COPY)
        self.assertEqual(self.text(person).item_copy, "")

    def test_reports_of_other_people_are_untouched(self):
        row = self.report(about=self.user3)

        _delete_personal_data(self.user2)

        row.refresh_from_db()
        self.assertEqual(row.reporter_id, self.user.pk)
        self.assertEqual((self.text(row).note, self.text(row).item_copy), (NOTE, COPY))

    def test_blocks_go_in_both_directions(self):
        UserBlock.objects.create(blocker=self.user, blocked=self.user2)
        UserBlock.objects.create(blocker=self.user2, blocked=self.user)
        other = UserBlock.objects.create(blocker=self.user, blocked=self.user3)

        _delete_personal_data(self.user2)

        self.assertEqual(list(UserBlock.objects.all()), [other])

    def test_blocks_of_an_account_deleted_earlier_are_removed_by_the_prune(self):
        UserBlock.objects.create(blocker=self.user, blocked=self.user2)
        CustomUser.objects.filter(pk=self.user2.pk).update(is_deleted=True)

        # The search index is not part of this test.
        with mock.patch("origin.search_engine.opensearch_client.get_client"):
            prune(apply=True)

        self.assertFalse(UserBlock.objects.exists())

    def test_a_report_left_by_an_account_deleted_earlier_is_anonymised_by_the_prune(self):
        row = self.report(reporter=self.user2)
        CustomUser.objects.filter(pk=self.user2.pk).update(is_deleted=True)

        with mock.patch("origin.search_engine.opensearch_client.get_client"):
            counted = prune()
            row.refresh_from_db()
            self.assertEqual(row.reporter, self.user2)
            prune(apply=True)

        self.assertEqual(counted.by_table["anonymised_reports"], 1)
        row.refresh_from_db()
        self.assertIsNone(row.reporter)
        text = ContentReportText.objects.get(report=row)
        self.assertEqual((text.note, text.item_copy), ("", COPY))

    def test_an_allowed_word_stays_with_the_team(self):
        TeamAllowedWord.objects.create(team=self.team, word="heron", added_by=self.user2)

        _delete_personal_data(self.user2)

        self.assertTrue(TeamAllowedWord.objects.filter(word="heron").exists())


class TeamRemovalTests(StorageBase):
    def test_the_rows_go_with_a_team_removed_for_good(self):
        team = TeamMaster.objects.create(team_name="Other", team_email="o@example.com")
        before = survey(team.team_id)["rows pointing at the team (all tables)"]
        row = self.report()
        ContentReport.objects.filter(pk=row.pk).update(team=team)
        TeamAllowedWord.objects.create(team=team, word="heron")
        self.assertEqual(survey(team.team_id)["rows pointing at the team (all tables)"], before + 2)

        team.delete()

        self.assertFalse(ContentReport.objects.exists())
        self.assertFalse(ContentReportText.objects.exists())
        self.assertFalse(TeamAllowedWord.objects.exists())


class ExportTests(StorageBase):
    def test_a_person_gets_their_own_reports_blocks_and_words(self):
        row = self.report(about=self.user2)
        UserBlock.objects.create(blocker=self.user, blocked=self.user2)
        TeamAllowedWord.objects.create(team=self.team, word="heron", added_by=self.user)

        data = build_export(self.user)

        self.assertEqual(data["content_reports"][0]["report_id"], str(row.pk))
        self.assertEqual(data["content_reports"][0]["note"], NOTE)
        self.assertEqual(data["blocked_people"][0]["user_id"], str(self.user2.pk))
        self.assertEqual(data["allowed_words"][0]["word"], "heron")
        self.assertNotIn(COPY, json.dumps(data, default=str))

    def test_a_report_whose_words_are_gone_is_still_exported(self):
        ContentReportText.objects.filter(report=self.report()).delete()

        self.assertIsNone(build_export(self.user)["content_reports"][0]["note"])

    def test_the_export_is_the_same_for_somebody_who_was_reported_and_blocked(self):
        def export():
            data = build_export(self.user2)
            data.pop("generated_at")
            return json.dumps(data, default=str, sort_keys=True)

        before = export()
        self.report(about=self.user2)
        self.report(about=self.user2, kind=ReportKind.PERSON, answered_days=1)
        UserBlock.objects.create(blocker=self.user, blocked=self.user2)

        self.assertEqual(export(), before)
