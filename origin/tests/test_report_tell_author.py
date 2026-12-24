"""The author of a deleted item is told what was deleted and why (MIP-3629), and nothing about a
report or who sent it."""

import json
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from origin.models.common.content_report_models import ReportReason
from origin.models.common.inbox_models import InboxItems
from origin.models.common.security_event_models import SecurityEvent
from origin.models.common.team_models import TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectMembers
from origin.services import content_reports
from origin.services.report_notices import _written_at
from origin.tests.test_report_and_block import REPORTS
from origin.tests.test_report_delete_item import DeleteBase


def _english(at):
    return f"{at:%b} {at.day}, {at.year}, {at.hour % 12 or 12}:{at:%M %p}"


class TellAuthorTests(DeleteBase):
    def notices(self):
        return list(InboxItems.objects.filter(receiver=self.viktor))

    def words(self, row):
        return "\n".join(b["content"][0]["text"] for b in row.item_body)

    def test_what_why_and_where_to_object(self):
        message = self.message()
        report = self.report_message(message=message, note="secret-note")
        with (
            mock.patch("origin.services.webpush_dispatch.dispatch_push_for_inbox_item") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(self.delete(self.editor, report).status_code, 200)

        (row,) = self.notices()
        self.assertEqual(
            self.words(row).split("\n"),
            [
                "Your message was deleted",
                f"You wrote it on {_english(message.ts_sent_at)} UTC in the team "
                f"“{self.team.team_name}”.",
                "The team's owner or an editor decided this.",
                "Why: harassment or bullying",
                "Do you think this is wrong? Write to genos.support@genosai.dev, and a person will "
                "look at it again.",
            ],
        )
        self.assertEqual(
            row.item_optionals,
            {"kind": "content_deleted", "item_kind": "message", "reason": "harassment"},
        )
        self.assertEqual((row.sender, row.item_type, row.request_status), (None, 0, ""))
        # Not who reported, who decided, or that there was a report.
        stored = json.dumps([row.item_body, row.item_optionals]).lower()
        for word in ("report", "secret", "mika", "editor2", str(self.mika.pk), str(report.pk)):
            self.assertNotIn(word, stored)
        self.assertNotIn(str(self.editor.pk), stored)
        titles = [c.kwargs["title"] for c in push.call_args_list if c.args[0].pk == row.pk]
        self.assertEqual(titles, ["Your message was deleted"])

    def test_the_time_is_in_the_authors_own_zone_and_language(self):
        message = self.message()
        local = message.ts_sent_at.astimezone(ZoneInfo("Asia/Tokyo"))
        CustomUser.objects.filter(pk=self.viktor.pk).update(timezone="Asia/Tokyo", language="ja")
        self.delete(self.editor, self.report_message(message=message))
        (row,) = self.notices()
        self.assertEqual(
            self.words(row).split("\n")[1],
            f"{local:%Y/%m/%d %H:%M}にチーム「{self.team.team_name}」で書かれたものです。",
        )

    def test_support_decided(self):
        # Also when they are an editor of the team: the team never saw this report.
        TeamMembers.objects.create(team=self.team, attendee=self.support, member_role="editor")
        self.delete(self.support, self.report_message(reason="sexual"))
        words = self.words(self.notices()[0])
        self.assertIn("Genos support decided this.", words)
        self.assertIn("Why: sexual content", words)

    def test_a_note_is_named_by_its_title(self):
        self.delete(self.owner, self.note_report(self.note()))
        words = self.words(self.notices()[0])
        self.assertIn("Your note was deleted", words)
        self.assertIn("“List”", words)
        self.assertNotIn("Rude", words)

    def test_a_task_comment(self):
        self.comment()
        report = self.report({"kind": "task_comment", "taskId": self.task.task_id, "commentId": 3})
        self.delete(self.owner, report)
        self.assertIn("Your comment was deleted", self.words(self.notices()[0]))

    def test_every_reason_in_both_languages(self):
        for language in ("en", "ja"):
            CustomUser.objects.filter(pk=self.viktor.pk).update(language=language)
            for reason in ReportReason.values:
                InboxItems.objects.all().delete()
                self.delete(
                    self.editor if reason not in ("hate", "sexual") else self.support,
                    self.report_message(reason=reason),
                )
                (row,) = self.notices()
                self.assertEqual("理由：" in self.words(row), language == "ja", (language, reason))

    def test_the_person_who_answers_can_choose_not_to_tell(self):
        report = self.report_message()
        url = f"{REPORTS}{report.pk}/delete-item/"
        for wrong in ("false", 0, None):
            res = self.call(self.editor, "post", url, {"tellAuthor": wrong})
            self.assertEqual(res.status_code, 400, wrong)
        res = self.call(self.editor, "post", url, {"tellAuthor": False})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.notices(), [])
        event = SecurityEvent.objects.get(action="report.answered")
        self.assertEqual(event.metadata, {"outcome": "item_deleted", "author": "not_told"})

    def test_told_once_and_only_when_it_was_deleted_here(self):
        ben = self.person("ben")
        channel = self.chat(self.mika, self.viktor, ben)
        message = self.message(channel=channel)
        first = self.report_message(message=message)
        self.report_message(ben, message)
        for_support = self.report_message(self.owner_in(channel), message, toSupport=True)
        self.delete(self.editor, first)
        self.delete(self.support, for_support)
        self.assertEqual(len(self.notices()), 1)

    def owner_in(self, channel):
        channel.members.create(user=self.owner)
        return self.owner

    def test_no_other_answer_tells_them(self):
        for outcome in ("kept", "handled"):
            content_reports.answer(self.editor, self.report_message().pk, outcome)
        self.assertEqual(self.notices(), [])

    def test_an_author_who_is_gone_does_not_stop_the_deletion(self):
        message, other = self.message(), self.message()
        reports = [self.report_message(message=m) for m in (message, other)]
        TeamMembers.objects.filter(attendee=self.viktor).delete()
        ProjectMembers.objects.filter(attendee=self.viktor).delete()
        self.assertEqual(self.delete(self.editor, reports[0]).status_code, 200)
        CustomUser.objects.filter(pk=self.viktor.pk).update(is_deleted=True)
        self.assertEqual(self.delete(self.editor, reports[1]).status_code, 200)
        self.assertTrue(self.gone(message) and self.gone(other))
        self.assertEqual(self.notices(), [])


class WrittenAtTests(SimpleTestCase):
    def written(self, at, language="en", *, timezone=None, current_location=None):
        author = SimpleNamespace(timezone=timezone, current_location=current_location)
        return _written_at({"sentAt": at}, author, language)

    def test_the_day_and_year_are_the_readers(self):
        # 23:05 UTC on the 31st is already the next year in Tokyo.
        at = "2026-12-31T23:05:00+00:00"
        self.assertEqual(self.written(at, timezone="Asia/Tokyo"), "Jan 1, 2027, 8:05 AM")
        self.assertEqual(self.written(at, "ja", timezone="Asia/Tokyo"), "2027/01/01 08:05")

    def test_noon_and_midnight(self):
        for hour, shown in (("00", "12:00 AM"), ("12", "12:00 PM")):
            at = f"2026-12-24T{hour}:00:00+00:00"
            self.assertEqual(self.written(at, timezone="UTC"), f"Dec 24, 2026, {shown}")

    def test_daylight_saving_on_the_day_it_was_written(self):
        for month, shown in (("01", "Jan 15, 2026, 7:00 AM"), ("07", "Jul 15, 2026, 8:00 AM")):
            at = f"2026-{month}-15T12:00:00+00:00"
            self.assertEqual(self.written(at, timezone="America/New_York"), shown)

    def test_a_time_at_the_edge_of_the_calendar_is_left_out(self):
        for at, zone in (
            ("0001-01-01T00:00:00+00:00", "America/New_York"),
            ("9999-12-31T23:59:59+00:00", "Asia/Tokyo"),
        ):
            self.assertEqual(self.written(at, timezone=zone), "")

    def test_which_zone(self):
        at = "2026-12-24T12:00:00+00:00"
        # The browser's zone, which stamps their messages, before the one in their profile.
        both = {"timezone": "Asia/Tokyo", "current_location": "Europe/London"}
        self.assertEqual(self.written(at, **both), "Dec 24, 2026, 9:00 PM")
        self.assertEqual(self.written(at, current_location="Asia/Kolkata"), "Dec 24, 2026, 5:30 PM")
        # Neither known: UTC, and it says so.
        self.assertEqual(self.written(at, timezone="Not/AZone"), "Dec 24, 2026, 12:00 PM UTC")
        self.assertEqual(self.written(at, "ja"), "2026/12/24 12:00（UTC）")

    def test_no_time_in_the_copy(self):
        self.assertEqual(self.written(None, timezone="Asia/Tokyo"), "")
