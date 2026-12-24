"""The Inbox rows of a report (MIP-3629): the managers are asked, the reporter is told the result,
and the reported person learns nothing."""

import json
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import ChannelMember
from origin.models.common.content_report_models import UserBlock
from origin.models.common.inbox_models import ITEM_TYPE_CONTENT_REPORT, InboxItems
from origin.models.common.notification_models import EmailNotificationEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMembers
from origin.services import content_reports, report_notices
from origin.services.unread_badge import unread_badge_total
from origin.tests.test_report_and_block import REPORTS, Base

INBOX = "/api/v2/inbox/"


class NoticeBase(Base):
    def rows(self, user, item_type):
        return list(InboxItems.objects.filter(receiver=user, item_type=item_type))

    def requests(self, report=None):
        rows = InboxItems.objects.filter(item_type=ITEM_TYPE_CONTENT_REPORT)
        if report is not None:
            rows = rows.filter(item_optionals__report_id=str(report.pk))
        return {row.receiver.username: row for row in rows.select_related("receiver")}

    def words(self, row):
        return " ".join(b["content"][0]["text"] for b in row.item_body)


class ManagersAreAskedTests(NoticeBase):
    def test_each_owner_and_editor_gets_one_request(self):
        report = self.report_message(note="secret-note")
        asked = self.requests()
        self.assertEqual(set(asked), {"testuser", "editor", "editor2"})
        for row in asked.values():
            self.assertEqual((row.request_status, row.is_read), ("pending", False))
            self.assertEqual(
                row.item_optionals, {"kind": "content_report", "report_id": str(report.pk)}
            )
            self.assertEqual((row.team_id, row.sender), (self.team.team_id, None))
            stored = json.dumps([row.item_body, row.item_optionals])
            for word in ("secret", "useless", "mika", "viktor", str(self.mika.pk)):
                self.assertNotIn(word, stored)
        # The same report again asks nobody again.
        self.send(self.mika, {"kind": "message", "messageId": report.item_key})
        self.assertEqual(InboxItems.objects.count(), 3)

    def test_push_and_email_name_nobody(self):
        CustomUser.objects.filter(pk=self.editor.pk).update(language="ja")
        with (
            override_settings(EMAIL_NOTIFICATIONS_ENABLED=True),
            mock.patch("origin.services.webpush_dispatch.dispatch_push_for_inbox_item") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.report_message(note="secret-note")
        titles = {
            str(call.args[0].receiver_id): call.kwargs["title"] for call in push.call_args_list
        }
        self.assertEqual(
            titles,
            {
                str(self.owner.pk): "Somebody reported a message",
                str(self.editor.pk): "メッセージが報告されました",
                str(self.editor2.pk): "Somebody reported a message",
            },
        )
        self.assertEqual(EmailNotificationEvent.objects.count(), 3)
        for event in EmailNotificationEvent.objects.all():
            self.assertIn(event.title, titles.values())
            self.assertEqual((event.body, event.actor_name), ("", ""))

    def test_nobody_in_the_team_is_asked_about_a_report_for_support(self):
        self.report_message(toSupport=True)
        chat = self.chat(self.mika, self.editor)
        self.report_message(message=self.message(self.editor, channel=chat))
        self.assertEqual(self.requests(), {})

    def test_the_manager_who_reported_is_not_asked(self):
        chat = self.chat(self.editor, self.viktor)
        self.report_message(self.editor, self.message(channel=chat))
        self.assertEqual(set(self.requests()), {"testuser", "editor2"})

    def test_asking_again_asks_only_who_is_new_and_never_the_two(self):
        report = self.report_message()
        everybody = [
            self.owner.pk,
            self.editor.pk,
            self.user2.pk,
            self.mika.pk,
            self.viktor.pk,
        ]
        self.assertEqual(report_notices.ask_managers(report, everybody), 1)
        self.assertEqual(report_notices.ask_managers(report, everybody), 0)
        self.assertEqual(
            set(self.requests()), {"testuser", "editor", "editor2", self.user2.username}
        )

    def test_a_request_counts_until_somebody_answered(self):
        report, other = self.report_message(), self.report_message()
        self.assertEqual(unread_badge_total(self.editor2.pk, self.team.team_id), 2)
        content_reports.answer(self.editor, report.pk, "kept")
        for row in self.requests(report).values():
            self.assertEqual((row.request_status, row.is_read), ("approved", True))
        for row in self.requests(other).values():
            self.assertEqual((row.request_status, row.is_read), ("pending", False))
        self.assertEqual(unread_badge_total(self.editor2.pk, self.team.team_id), 1)

    def test_the_inbox_cannot_answer_it(self):
        self.report_message()
        row = self.requests()["editor"]
        for answer in ("approved", "rejected"):
            res = self.call(
                self.editor, "put", INBOX, {"item_id": row.item_id, "request_status": answer}
            )
            self.assertEqual(res.status_code, 400, res.data)
        row.refresh_from_db()
        self.assertEqual(row.request_status, "pending")


class ReporterIsToldTests(NoticeBase):
    def results(self, user):
        return [
            r
            for r in self.rows(user, 0)
            if (r.item_optionals or {}).get("kind") == "content_report_result"
        ]

    def test_each_result_in_words(self):
        for outcome, words in (
            ("kept", "nothing had to change"),
            ("handled", "something was done"),
            ("item_deleted", "was deleted"),
        ):
            InboxItems.objects.all().delete()
            report = self.report_message(note="secret-note")
            if outcome == "item_deleted":
                content_reports.delete_item(self.editor, report.pk)
            else:
                content_reports.answer(self.editor, report.pk, outcome)
            (row,) = self.results(self.mika)
            self.assertIn(words, self.words(row))
            self.assertEqual(
                row.item_optionals,
                {
                    "kind": "content_report_result",
                    "report_id": str(report.pk),
                    "outcome": outcome,
                },
            )
            self.assertEqual((row.sender, row.team_id), (None, self.team.team_id))
            stored = json.dumps([row.item_body, row.item_optionals])
            for word in ("secret", "useless", "viktor", "editor", str(self.editor.pk)):
                self.assertNotIn(word, stored)

    def test_in_japanese(self):
        CustomUser.objects.filter(pk=self.mika.pk).update(language="ja")
        content_reports.answer(self.editor, self.report_message().pk, "kept")
        self.assertIn("メッセージの報告", self.words(self.results(self.mika)[0]))

    def test_the_reported_person_gets_and_sees_nothing(self):
        for step in ("sent", "answered", "deleted"):
            report = self.report_message()
            if step == "answered":
                content_reports.answer(self.editor, report.pk, "handled")
            if step == "deleted":
                content_reports.delete_item(self.editor, report.pk)
        # Only that it was deleted (`test_report_tell_author`).
        (row,) = InboxItems.objects.filter(receiver=self.viktor)
        self.assertEqual(row.item_optionals["kind"], "content_deleted")
        self.assertEqual(unread_badge_total(self.viktor.pk, self.team.team_id), 1)

    def test_everybody_who_reported_the_deleted_item_is_told(self):
        ben = self.person("ben")
        ChannelMember.objects.create(channel=self.channel, user=ben)
        message = self.message()
        report = self.report_message(message=message)
        self.report_message(ben, message)
        content_reports.delete_item(self.editor, report.pk)
        self.assertEqual((len(self.results(self.mika)), len(self.results(ben))), (1, 1))

    def test_a_reporter_who_left_reads_it_in_a_team_they_are_in(self):
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.mika
        )
        report = self.report_message()
        TeamMembers.objects.filter(attendee=self.mika, team=self.team).update(is_deleted=True)
        ProjectMembers.objects.filter(attendee=self.mika).delete()
        content_reports.answer(self.editor, report.pk, "kept")
        self.assertEqual([r.team_id for r in self.results(self.mika)], [other.team_id])

    def test_a_guest_reads_it_in_the_team_of_the_report(self):
        report = self.report_message()
        TeamMembers.objects.filter(attendee=self.mika, team=self.team).delete()
        content_reports.answer(self.editor, report.pk, "kept")
        self.assertEqual([r.team_id for r in self.results(self.mika)], [self.team.team_id])

    def test_not_in_the_inbox_of_a_closed_team(self):
        report = self.report_message()
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.mika
        )
        TeamMaster.objects.filter(pk=self.team.pk).update(is_deleted=True)
        self.support.refresh_from_db()
        content_reports.answer(self.support, report.pk, "kept")
        self.assertEqual([r.team_id for r in self.results(self.mika)], [other.team_id])

    def test_nobody_is_told_when_the_account_or_every_team_is_gone(self):
        first, second = self.report_message(), self.report_message()
        TeamMembers.objects.filter(attendee=self.mika).delete()
        ProjectMembers.objects.filter(attendee=self.mika).delete()
        content_reports.answer(self.editor, first.pk, "kept")
        CustomUser.objects.filter(pk=self.mika.pk).update(is_deleted=True)
        content_reports.answer(self.editor, second.pk, "kept")
        self.assertEqual(self.results(self.mika), [])

    def test_a_reporter_who_blocks_the_answerer_still_reads_it(self):
        UserBlock.objects.create(blocker=self.mika, blocked=self.editor)
        content_reports.answer(self.editor, self.report_message().pk, "kept")
        res = self.call(
            self.mika, "get", f"{INBOX}?team_id={self.team.team_id}&user_id={self.mika.pk}"
        )
        self.assertIn("content_report_result", json.dumps(res.data, default=str))


class CostTests(NoticeBase):
    def test_with_the_switch_off_no_query_runs(self):
        report = self.report_message()
        self.authenticate(self.editor)
        with override_settings(REPORT_AND_BLOCK_ENABLED=False):
            with CaptureQueriesContext(connection) as ctx:
                self.client.post(f"{REPORTS}{report.pk}/answer/", {"outcome": "kept"})
        self.assertFalse([q for q in ctx.captured_queries if "content_report" in q["sql"]])
