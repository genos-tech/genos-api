"""A person's skill reports at account deletion and in their data export (MIP-3733)."""

import json
from unittest import mock

from origin.models.common.user_models import CustomUser
from origin.models.skills.skill_models import REPORT_UPHELD, Skill, SkillReport
from origin.services.account_deletion import _delete_personal_data
from origin.services.account_export import build_export
from origin.services.deleted_account_leftovers import prune
from origin.services.skills import moderation
from origin.services.skills import service as skill_service

from .test_base import BaseAPITestCase

NOTE = "PRIVATE-REPORT-NOTE"


class _Base(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.skill = Skill.objects.create(
            team=self.team, owner=self.user, slug="s", title="SOMEBODY-ELSES-TITLE"
        )

    def report(self, reporter, **fields):
        return SkillReport.objects.create(
            skill=self.skill, reporter=reporter, reason="spam", text=NOTE, **fields
        )


class DeletionTests(_Base):
    def test_the_link_and_the_note_go_and_the_report_stays(self):
        mine = [self.report(self.user2), self.report(self.user2, status=REPORT_UPHELD)]
        other = self.report(self.user)

        _delete_personal_data(self.user2)

        for row in mine:
            row.refresh_from_db()
            self.assertEqual((row.reporter_id, row.text, row.reason), (None, "", "spam"))
        other.refresh_from_db()
        self.assertEqual((other.reporter, other.text), (self.user, NOTE))

    def test_the_prune_does_the_same_for_an_account_deleted_earlier(self):
        row = self.report(self.user2)
        CustomUser.objects.filter(pk=self.user2.pk).update(is_deleted=True)

        with mock.patch("origin.search_engine.opensearch_client.get_client"):
            counted = prune()
            row.refresh_from_db()
            self.assertEqual(row.reporter, self.user2)
            prune(apply=True)

        self.assertEqual(counted.by_table["anonymised_reports"], 1)
        row.refresh_from_db()
        self.assertEqual((row.reporter_id, row.text), (None, ""))

    def test_an_account_deleted_meanwhile_files_nothing(self):
        CustomUser.objects.filter(pk=self.user2.pk).update(is_deleted=True)

        with (
            mock.patch.object(skill_service, "require_enabled"),
            mock.patch.object(skill_service, "get_readable", return_value=self.skill),
            self.assertRaises(skill_service.SkillNotFound),
        ):
            moderation.report(self.user2, self.skill.pk, "spam", NOTE)

        self.assertFalse(SkillReport.objects.exists())


class ExportTests(_Base):
    def test_a_person_gets_their_own_skill_reports(self):
        row = self.report(self.user2)
        self.report(self.user)

        data = build_export(self.user2)

        (exported,) = data["skill_reports"]
        self.assertEqual(
            (exported["report_id"], exported["skill_id"], exported["reason"], exported["note"]),
            (str(row.pk), str(self.skill.pk), "spam", NOTE),
        )
        self.assertEqual(data["more_counts"]["skill_reports"], 1)
        self.assertNotIn("SOMEBODY-ELSES-TITLE", json.dumps(data, default=str))
