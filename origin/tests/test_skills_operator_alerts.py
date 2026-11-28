"""The operator is told about a held, reported or hidden skill (MIP-2643): one `OpsAlert` per
skill, the queue lists every skill with an open report, and the decision closes the incident."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.utils import timezone

from origin.management.commands.ops_alert_tick import _context
from origin.models.common.ops_models import OpsAlert, OpsAlertKind
from origin.services import operator_audit, ops_alerts
from origin.services.skills import moderation, service
from origin.tests.test_skills_run import User
from origin.tests.test_skills_safety import HOSTILE, SafetyBase


class OperatorAlertBase(SafetyBase):
    def alerts(self, skill, **filters):
        return list(OpsAlert.objects.filter(key=f"skill:{skill.pk}", **filters))

    def queue(self):
        out = StringIO()
        call_command("skills_moderate", stdout=out)
        return out.getvalue()

    def reporters(self, n):
        return [
            User.objects.create_user(
                username=f"reporter{i}", email=f"reporter{i}@example.com", password="x-pass-123"
            )
            for i in range(n)
        ]


class AlertTests(OperatorAlertBase):
    def test_a_held_publish_opens_one_alert(self):
        skill = self.skill(self.outsider, "public", body_markdown=HOSTILE)
        (alert,) = self.alerts(skill)
        self.assertEqual(alert.kind, OpsAlertKind.SECURITY)
        self.assertIsNone(alert.resolved_at)
        self.assertEqual(alert.summary, f"Skill held for review: /{skill.slug} ({skill.pk})")
        self.assertEqual(alert.detail["skill_event"], "held")
        facts = dict(_context(alert)["facts"])
        self.assertEqual(facts["Skill id"], str(skill.pk))
        # Nothing of the text or of the author travels.
        self.assertNotIn("evil.example", str(alert.detail) + alert.summary)
        self.assertNotIn(self.outsider.email, str(alert.detail) + alert.summary)

    def test_a_clean_publish_opens_none(self):
        skill = self.public_skill(body_markdown="STEP: fine")
        self.assertEqual(self.alerts(skill), [])

    def test_one_report_opens_one_alert_and_lists_the_skill_in_the_queue(self):
        skill = self.public_skill(body_markdown="STEP: fine")
        self.assertNotIn(str(skill.pk), self.queue())
        moderation.report(self.user, skill.id, "spam", "do not mail this note")
        (alert,) = self.alerts(skill)
        self.assertEqual(alert.summary, f"Skill reported: /{skill.slug} ({skill.pk})")
        self.assertEqual(alert.detail["report_reason"], "spam")
        self.assertNotIn("do not mail", str(alert.detail) + alert.summary)
        self.assertNotIn(self.user.username, str(alert.detail) + alert.summary)
        line = [row for row in self.queue().splitlines() if str(skill.pk) in row]
        self.assertEqual(len(line), 1)
        self.assertIn("active", line[0])
        self.assertIn("open reports: 1 (spam)", line[0])

    def test_a_second_click_adds_nothing_and_later_reports_share_the_incident(self):
        skill = self.public_skill(body_markdown="STEP: fine")
        a, b = self.reporters(2)
        moderation.report(a, skill.id, "spam")
        moderation.report(a, skill.id, "spam")
        self.assertEqual(self.alerts(skill)[0].occurrences, 1)
        moderation.report(b, skill.id, "spam")
        (alert,) = self.alerts(skill)
        self.assertEqual(alert.occurrences, 2)
        self.assertEqual(self.queue().count(str(skill.pk)), 1)

    def test_the_auto_hide_is_one_more_occurrence_and_says_hidden(self):
        skill = self.public_skill(body_markdown="STEP: fine")
        for reporter in self.reporters(3):
            moderation.report(reporter, skill.id, "spam")
        (alert,) = self.alerts(skill)
        self.assertEqual(alert.occurrences, 3)
        self.assertEqual(alert.summary, f"Skill hidden after reports: /{skill.slug} ({skill.pk})")

    def test_a_decision_closes_the_incident_so_the_next_report_mails_again(self):
        skill = self.public_skill(body_markdown="STEP: fine")
        a, b = self.reporters(2)
        moderation.report(a, skill.id, "spam")
        moderation.take_down(self.staff, skill.id, "No.")
        self.assertEqual(self.alerts(skill, resolved_at__isnull=True), [])
        moderation.restore(self.staff, skill.id)
        moderation.report(b, skill.id, "spam")
        self.assertEqual(len(self.alerts(skill)), 2)
        self.assertEqual(len(self.alerts(skill, notified_at__isnull=True)), 2)

    def test_a_quiet_sent_incident_resolves_and_the_next_one_mails(self):
        skill = self.public_skill(body_markdown="STEP: fine")
        a, b = self.reporters(2)
        moderation.report(a, skill.id, "spam")
        past = timezone.now() - timedelta(hours=2)
        OpsAlert.objects.update(notified_at=past, last_seen_at=past)
        ops_alerts.resolve_quiet()
        moderation.report(b, skill.id, "spam")
        self.assertEqual(len(self.alerts(skill, notified_at__isnull=True)), 1)

    def test_a_report_still_works_when_the_alert_cannot_be_written(self):
        skill = self.public_skill(body_markdown="STEP: fine")
        with self.assertLogs("origin.services.ops_alerts", "WARNING"):
            with mock.patch.object(ops_alerts, "_upsert", side_effect=RuntimeError("db")):
                _, created = moderation.report(self.user, skill.id, "spam")
        self.assertTrue(created)


class QueueTests(OperatorAlertBase):
    def test_the_queue_counts_the_staff_accounts(self):
        self.assertIn("Staff accounts that can decide: 1", self.queue())
        self.staff.is_staff = False
        self.staff.save(update_fields=["is_staff"])
        self.assertIn("Staff accounts that can decide: 0", self.queue())

    def test_the_bare_queue_is_not_an_unlisted_command(self):
        self.assertTrue(operator_audit._is_allowed("skills_moderate", []))
        self.assertFalse(operator_audit._is_allowed("skills_moderate", ["--show", "x"]))
        self.assertFalse(operator_audit._is_allowed("skills_moderate", ["--takedown", "x"]))

    def test_a_dismissed_report_leaves_the_queue(self):
        skill = self.public_skill(body_markdown="STEP: fine")
        moderation.report(self.user, skill.id, "spam")
        moderation.take_down(self.staff, skill.id, "No.")
        moderation.restore(self.staff, skill.id)
        self.assertNotIn(str(skill.pk), self.queue())
        self.assertIn("Nothing waits for an operator.", self.queue())
        self.assertEqual(service.get_readable(self.user.pk, skill.id).pk, skill.pk)
