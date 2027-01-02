"""Genos support answers a report (MIP-3629): what goes to it at once, the hand-over of the
`ops_alert_tick` cron, the email, and the list."""

import json
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.common.content_report_models import ContentReport
from origin.models.common.inbox_models import ITEM_TYPE_CONTENT_REPORT, InboxItems
from origin.models.common.ops_models import OpsAlert
from origin.models.common.security_event_models import SecurityEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.services import content_reports, operator_audit, report_handover, unread_badge
from origin.tests.test_report_and_block import REPORTS, Base

TICK = "origin.management.commands.ops_alert_tick"


class SupportBase(Base):
    def age(self, report, **ago):
        ContentReport.objects.filter(pk=report.pk).update(
            created_at=timezone.now() - timedelta(**ago)
        )

    def escalated(self, report):
        report.refresh_from_db()
        return report.escalated_at is not None

    def alerts(self, report):
        return OpsAlert.objects.filter(key=f"report:{report.pk}")

    def asked(self, report):
        return set(
            InboxItems.objects.filter(
                item_type=ITEM_TYPE_CONTENT_REPORT,
                item_optionals__report_id=str(report.pk),
                is_deleted=False,
                request_status="pending",
            ).values_list("receiver__username", flat=True)
        )


class ReasonsTests(SupportBase):
    def test_threats_and_sexual_content_go_to_support_at_once(self):
        for reason, goes_to in (
            ("hate", "support"),
            ("sexual", "support"),
            ("harassment", "team"),
            ("spam", "team"),
            ("private_info", "team"),
            ("other", "team"),
        ):
            report = self.report_message(reason=reason)
            self.assertEqual(report.audience, goes_to, reason)
            self.assertEqual(self.visible_to(self.support, report), goes_to == "support", reason)
            self.assertEqual(self.visible_to(self.owner, report), goes_to == "team", reason)

    @override_settings(REPORT_REASONS_TO_SUPPORT=())
    def test_the_list_is_one_setting(self):
        self.assertEqual(self.report_message(reason="hate").audience, "team")

    def test_the_same_report_with_such_a_reason_leaves_the_team(self):
        message = self.message()
        report = self.report_message(message=message, reason="spam", note="first")
        again = self.send(self.mika, self.item(message), reason="hate", note="second")
        self.assertEqual((again.status_code, again.data["report"]["goesTo"]), (200, "support"))
        report.refresh_from_db()
        self.assertEqual((report.reason, report.audience), ("hate", "support"))
        self.assertEqual(report.text.note, "first\n\nsecond")
        self.assertEqual(self.asked(report), set())
        self.assertFalse(self.visible_to(self.editor, report))
        self.assertTrue(self.visible_to(self.support, report))
        # Not back to a milder one.
        self.send(self.mika, self.item(message), reason="spam", note="third")
        report.refresh_from_db()
        self.assertEqual((report.reason, report.audience), ("hate", "support"))


class HandOverTests(SupportBase):
    def test_after_24_hours_without_an_answer_and_once(self):
        old, fresh, answered = (self.report_message() for _ in range(3))
        content_reports.answer(self.editor, answered.pk, "kept")
        self.age(old, hours=24, minutes=1)
        self.age(fresh, hours=23, minutes=55)
        self.age(answered, days=3)

        self.assertEqual(report_handover.run(), (1, 1))
        self.assertEqual(report_handover.run(), (0, 0))

        self.assertEqual([self.escalated(r) for r in (old, fresh, answered)], [True, False, False])
        self.assertTrue(self.visible_to(self.support, old))
        self.assertTrue(self.visible_to(self.editor, old))
        self.assertEqual(self.alerts(old).count(), 1)
        self.assertFalse(self.alerts(fresh).exists())
        event = SecurityEvent.objects.get(target_id=str(old.pk), actor_id=None)
        self.assertEqual(event.metadata, {"passed_on": "support", "why": "no_answer"})
        self.assertIsNone(event.team_id)

    def test_after_a_gap_everything_that_is_due(self):
        reports = [self.report_message() for _ in range(3)]
        for report in reports:
            self.age(report, days=9)
        self.assertEqual(report_handover.run(), (3, 3))

    def test_when_the_reported_person_became_an_editor(self):
        report = self.report_message()
        TeamMembers.objects.filter(attendee=self.viktor).update(member_role="editor")
        report_handover.run()
        self.assertTrue(self.escalated(report))
        self.assertNotIn("viktor", self.asked(report))

    def test_when_nobody_in_the_team_can_answer_any_more(self):
        report = self.report_message()
        TeamMaster.objects.filter(pk=self.team.pk).update(is_deleted=True)
        report_handover.run()
        self.assertTrue(self.escalated(report))
        self.assertEqual(self.asked(report), set())

    def test_the_requests_follow_who_may_answer(self):
        report = self.report_message()
        self.assertEqual(self.asked(report), {"testuser", "editor", "editor2"})
        TeamMembers.objects.filter(attendee=self.editor).update(member_role="viewer")
        TeamMembers.objects.filter(attendee=self.user2).delete()
        TeamMembers.objects.create(team=self.team, attendee=self.user2, member_role="editor")
        report_handover.run()
        self.assertEqual(self.asked(report), {"testuser", "editor2", self.user2.username})
        self.assertEqual(report_handover.run(), (0, 0))

    def test_a_request_comes_back_with_the_role_but_not_after_the_person_removed_it(self):
        report = self.report_message()
        editor = TeamMembers.objects.filter(attendee=self.editor)
        for role, asked in (
            ("viewer", False),
            ("editor", True),
            ("viewer", False),
            ("editor", True),
        ):
            editor.update(member_role=role)
            report_handover.run()
            self.assertEqual("editor" in self.asked(report), asked)
        InboxItems.objects.filter(receiver=self.editor).update(is_deleted=True)
        report_handover.run()
        self.assertNotIn("editor", self.asked(report))
        self.assertEqual(InboxItems.objects.filter(receiver=self.editor).count(), 1)

    def test_one_that_fails_does_not_stop_the_others(self):
        broken, due = self.report_message(), self.report_message()
        self.age(broken, days=3)
        self.age(due, days=2)
        real = report_handover.pass_on

        def pass_on(report, **kwargs):
            if report.pk == broken.pk:
                raise RuntimeError("secret")
            real(report, **kwargs)

        with (
            mock.patch("origin.services.report_handover.pass_on", pass_on),
            self.assertLogs("origin.services.report_handover", level="ERROR") as logs,
        ):
            self.assertEqual(report_handover.run(), (1, 1))
        self.assertNotIn("secret", "".join(logs.output))
        self.assertEqual([self.escalated(r) for r in (broken, due)], [False, True])

    def test_an_answer_given_meanwhile_stands(self):
        report = self.report_message()
        self.age(report, days=2)
        managers = content_reports.team_manager_ids(self.team.team_id) | {self.user2.pk}
        content_reports.answer(self.editor, report.pk, "kept")
        self.assertEqual(
            report_handover._look_after(report.pk, managers, timezone.now()), (None, False)
        )
        self.assertFalse(self.escalated(report))
        self.assertEqual(self.asked(report), set())

    def test_without_open_reports_a_run_is_one_query(self):
        content_reports.answer(self.editor, self.report_message().pk, "kept")
        with CaptureQueriesContext(connection) as ctx:
            report_handover.run()
        self.assertEqual(len(ctx.captured_queries), 1)


class MailTests(SupportBase):
    def tick(self, *args):
        with (
            mock.patch(f"{TICK}.ops_alerts.check_crons", return_value=[]),
            mock.patch(f"{TICK}.ops_alerts.check_opensearch_certs", return_value=[]),
            mock.patch(f"{TICK}.ops_alerts.check_opensearch_capacity", return_value=[]),
            mock.patch("origin.services.email.send_templated_email") as send,
            override_settings(OPS_ALERT_EMAIL="ops@example.com"),
        ):
            call_command("ops_alert_tick", *args, stdout=StringIO())
        return send

    def test_the_mail_has_no_name_and_no_word_of_the_item(self):
        report = self.report_message(
            message=self.message(text="secret-text"), note="secret-note", reason="sexual"
        )
        send = self.tick()
        send.assert_called_once()
        sent = json.dumps(send.call_args.kwargs, default=str)
        self.assertIn(str(report.pk), sent)
        self.assertIn("Report reason", sent)
        words = ("secret", "mika", "viktor", self.team.team_name, str(self.mika.pk))
        for word in (*words, str(self.viktor.pk), str(self.team.team_id), report.item_key):
            self.assertNotIn(word, sent)
        self.tick().assert_not_called()

    def test_a_dry_run_hands_nothing_over(self):
        report = self.report_message()
        self.age(report, days=2)
        self.tick("--dry-run")
        self.assertFalse(self.escalated(report))
        self.assertFalse(self.alerts(report).exists())

    def test_it_is_mailed_again_a_day_later_while_open(self):
        self.support.refresh_from_db()
        report = self.report_message(toSupport=True)
        self.assertEqual(self.tick().call_count, 1)
        OpsAlert.objects.update(
            opened_at=timezone.now() - timedelta(hours=25),
            last_seen_at=timezone.now() - timedelta(hours=25),
        )
        self.assertEqual(self.tick().call_count, 1)
        self.assertEqual(self.alerts(report).count(), 2)
        with self.captureOnCommitCallbacks(execute=True):
            content_reports.answer(self.support, report.pk, "handled")
        self.assertFalse(self.alerts(report).filter(resolved_at__isnull=True).exists())
        self.tick().assert_not_called()

    def test_a_failed_hand_over_does_not_stop_the_other_alerts(self):
        OpsAlert.objects.create(key="cron:x", kind="cron_failed", summary="Cron x failed")
        with (
            mock.patch(f"{TICK}.report_handover.run", side_effect=RuntimeError("secret")),
            self.assertRaises(CommandError) as failed,
        ):
            self.tick()
        self.assertIn("report hand-over failed", str(failed.exception))
        self.assertNotIn("secret", str(failed.exception))
        self.assertIsNotNone(OpsAlert.objects.get(key="cron:x").notified_at)


class QueueTests(SupportBase):
    def ids(self, user, queue):
        res = self.call(user, "get", f"{REPORTS}?queue={queue}")
        self.assertEqual(res.status_code, 200, res.data)
        return {r["id"] for r in res.data["reports"]}

    def test_the_two_lists(self):
        TeamMembers.objects.create(team=self.team, attendee=self.support, member_role="editor")
        team, support, both = (
            self.report_message(),
            self.report_message(toSupport=True),
            self.report_message(),
        )
        ContentReport.objects.filter(pk=both.pk).update(escalated_at=timezone.now())
        self.assertEqual(self.ids(self.support, "team"), {str(team.pk), str(both.pk)})
        self.assertEqual(self.ids(self.support, "support"), {str(support.pk), str(both.pk)})
        self.assertEqual(self.ids(self.editor, "team"), {str(team.pk), str(both.pk)})
        self.assertEqual(self.ids(self.editor, "support"), set())
        self.assertEqual(self.ids(self.viktor, "support"), set())
        self.assertEqual(self.call(self.support, "get", f"{REPORTS}?queue=x").status_code, 400)


class CommandTests(SupportBase):
    def run_command(self, *args):
        out = StringIO()
        call_command("reports_moderate", *args, stdout=out)
        return out.getvalue()

    def test_the_list_has_what_waits_and_nothing_private(self):
        waiting = self.report_message(toSupport=True, note="secret-note")
        for_team = self.report_message()
        out = self.run_command()
        self.assertIn(str(waiting.pk), out)
        self.assertNotIn(str(for_team.pk), out)
        for word in ("secret", "useless", "mika", "viktor"):
            self.assertNotIn(word, out)
        self.assertIn("reports_moderate", operator_audit.ALLOWED_WITHOUT_ARGS)

    def test_to_show_or_answer_takes_a_staff_account(self):
        report = str(self.report_message(toSupport=True, note="secret-note").pk)
        for args in (("--show", report), ("--answer", report, "--outcome", "kept", "--apply")):
            for operator in ((), ("--operator", "mika"), ("--operator", "nobody")):
                with self.assertRaises(CommandError):
                    self.run_command(*args, *operator)
        shown = self.run_command("--show", report, "--operator", "support")
        self.assertIn("secret-note", shown)
        self.assertIn("useless", shown)

    def test_an_answer_is_written_only_with_apply(self):
        message = self.message()
        report = self.report_message(message=message, toSupport=True)
        args = ("--delete-item", str(report.pk), "--operator", "support")
        self.run_command(*args)
        report.refresh_from_db()
        self.assertEqual(report.status, "open")
        self.run_command(*args, "--apply")
        report.refresh_from_db()
        message.refresh_from_db()
        self.assertEqual((report.outcome, report.answered_by), ("item_deleted", self.support))
        self.assertIsNotNone(message.deleted_at)
        with self.assertRaisesMessage(CommandError, "already answered"):
            self.run_command(*args, "--apply")

    def test_a_report_for_the_team_is_not_for_support(self):
        report = self.report_message()
        with self.assertRaisesMessage(CommandError, "Not found"):
            self.run_command("--show", str(report.pk), "--operator", "support")


class SupportAppTests(SupportBase):
    """MIP-4301: the app of somebody in support hears of a new report, and the icon number of the
    closed app counts what waits for them."""

    def signalled(self, act):
        with mock.patch.object(content_reports, "push_inbox_changed") as push:
            act()
        return [call.args[0] for call in push.call_args_list]

    def icon(self, user):
        return unread_badge.unread_badge_total(user.pk, self.team.team_id)

    def test_support_hears_of_a_report_that_goes_to_them(self):
        message = self.message()
        team_report = lambda: self.report_message(message=message, reason="spam")  # noqa: E731
        self.assertEqual(self.signalled(team_report), [])
        stronger = lambda: self.send(self.mika, self.item(message), reason="hate")  # noqa: E731
        self.assertEqual(self.signalled(stronger), [self.support.pk])
        at_once = lambda: self.report_message(reason="sexual")  # noqa: E731
        self.assertEqual(self.signalled(at_once), [self.support.pk])

    def test_support_hears_of_a_report_handed_over_later(self):
        self.age(self.report_message(reason="spam"), hours=25)
        self.assertEqual(self.signalled(report_handover.run), [self.support.pk])

    def test_the_icon_counts_what_waits_for_support(self):
        before = self.icon(self.support)
        report = self.report_message(reason="hate")
        self.report_message(reason="spam")  # for the team: not theirs
        self.assertEqual(self.icon(self.support), before + 1)
        self.call(self.support, "post", f"{REPORTS}{report.pk}/answer/", {"outcome": "kept"})
        self.assertEqual(self.icon(self.support), before)

    def test_a_report_that_is_also_a_request_of_theirs_counts_once(self):
        CustomUser.objects.filter(pk=self.editor.pk).update(is_staff=True)
        before = self.icon(self.editor)
        self.age(self.report_message(reason="spam"), hours=25)
        report_handover.run()
        self.assertEqual(self.icon(self.editor), before + 1)

    def test_nobody_else_pays_a_query_for_it(self):
        self.report_message(reason="hate")
        with CaptureQueriesContext(connection) as captured:
            self.icon(self.mika)
        self.assertFalse(
            [q for q in captured.captured_queries if "content_report" in q["sql"].lower()]
        )

    def test_only_the_support_list_says_who_is_support(self):
        queue = f"{REPORTS}?queue=support"
        self.assertTrue(self.call(self.support, "get", queue).data["isSupport"])
        self.assertFalse(self.call(self.mika, "get", queue).data["isSupport"])
        self.assertNotIn("isSupport", self.call(self.support, "get", REPORTS).data)
