"""Deleting a reported comment that lives inside a note or a task's text (MIP-3672). genos-collab
holds the document, so it is stubbed at `requests.post`; what its endpoint does to a real document
is tested there (`threadsDelete.test.js`)."""

import json
import uuid
from unittest import mock

import jwt
import requests
from django.db import DatabaseError
from django.test import override_settings

from origin.models.chat.unified_models import Activity
from origin.models.common.content_report_models import ContentReport, ContentReportText
from origin.models.common.inbox_models import InboxItems
from origin.models.common.security_event_models import SecurityEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.task.task_models import TaskMaster
from origin.services import report_notices, v3_activity
from origin.services.collab_push import INTERNAL_AUDIENCE
from origin.services.reported_items import comment_key
from origin.tests.test_report_and_block import REPORTS, paragraph
from origin.tests.test_report_delete_item import DeleteBase

COLLAB = "http://collab.test"
SECRET = "collab-internal-secret-for-tests-only"
ROUTE = f"{COLLAB}/internal/documents/delete-comment"


def answer(status=200, body=None, text=None):
    res = requests.Response()
    res.status_code = status
    res._content = (text if text is not None else json.dumps(body)).encode()
    return res


DELETED = {"ok": True, "deleted": True}
GONE = {"ok": True, "deleted": False}


class _ReportedComment(DeleteBase):
    """A report of a comment in a document, with genos-collab stubbed."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch("origin.services.collab_push.requests.post")
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        self.post.return_value = answer(body=DELETED)

    def reported(self, item, comment_id="c1", reporter=None, **said_by_collab):
        """A report of a reply in a thread, sent through the API."""
        thread = {
            "id": "t1",
            "comments": [
                {"id": "c0", "userId": str(self.mika.pk), "body": paragraph("Question")},
                {
                    "id": comment_id,
                    "userId": str(self.viktor.pk),
                    "body": paragraph("Nasty"),
                    **said_by_collab,
                },
            ],
        }
        self.post.return_value = answer(body={"threads": [thread]})
        report = self.report({**item, "commentId": comment_id}, reporter)
        self.post.reset_mock()
        self.post.return_value = answer(body=DELETED)
        return report


@override_settings(COLLAB_INTERNAL_URL=COLLAB, COLLAB_INTERNAL_SECRET=SECRET)
class DocumentCommentTests(_ReportedComment):
    def in_a_task(self, comment_id="c1", reporter=None):
        item = {"kind": "task_body_comment", "taskId": self.task.task_id}
        return self.reported(item, comment_id, reporter)

    def in_a_note(self, note=None):
        note = note or self.note()
        return self.reported({"kind": "note_comment", "noteType": 1, "noteId": note.note_id})

    def announce(self, surface, name, object_id, comment_id, words):
        """The feed rows the editor makes for a new comment."""
        v3_activity.create_surface_mention_activities(
            team_id=self.team.team_id,
            actor=self.viktor,
            surface_type=surface,
            entity_key=f"comment:{comment_id}",
            newly_mentioned_user_ids=[str(self.mika.pk)],
            meta={name: object_id, "firstLineContent": words},
        )

    def words_in_the_feed(self):
        return sorted(a.meta["firstLineContent"] for a in Activity.objects.all())

    def open_still(self, report):
        report.refresh_from_db()
        return report.status == "open"

    def test_support_deletes_exactly_the_reported_comment(self):
        note = self.note()
        for report, document in (
            (self.in_a_task(), f"task-body:{self.task.task_id}"),
            (self.in_a_note(note), f"my-note:{note.note_id}"),
        ):
            self.post.reset_mock()
            page = self.call(self.support, "get", f"{REPORTS}{report.pk}/").data["report"]
            self.assertIs(page["canDeleteItem"], True)
            self.post.assert_not_called()

            res = self.delete(self.support, report)

            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data["report"]["outcome"], "item_deleted")
            self.post.assert_called_once()
            self.assertEqual(self.post.call_args.args, (ROUTE,))
            sent = self.post.call_args.kwargs
            self.assertEqual(
                sent["json"],
                {"documentName": document, "commentId": "c1", "userId": str(self.viktor.pk)},
            )
            self.assertIs(sent["allow_redirects"], False)
            token = sent["headers"]["Authorization"].removeprefix("Bearer ")
            jwt.decode(token, SECRET, algorithms=["HS256"], audience=INTERNAL_AUDIENCE)

    def test_a_comment_in_a_task_note_or_a_chat_note(self):
        common = {"team": self.team, "owner": self.viktor, "title": "List", "body": []}
        task_note = TaskNoteMaster.objects.create(project=self.project, task=self.task, **common)
        chat_note = ChatNoteMaster.objects.create(
            channel=self.channel, chat_type=2, is_thread=False, **common
        )
        for number, note, document, surface in (
            (2, task_note, "task-note", v3_activity.SURFACE_TASK_NOTE),
            (3, chat_note, "chat-note", v3_activity.SURFACE_CHAT_NOTE),
        ):
            report = self.reported(
                {"kind": "note_comment", "noteType": number, "noteId": note.note_id}
            )
            self.announce(surface, "noteId", note.note_id, "c1", "nasty")
            self.assertEqual(self.delete(self.support, report).status_code, 200)
            self.assertEqual(
                self.post.call_args.kwargs["json"]["documentName"], f"{document}:{note.note_id}"
            )
            self.assertEqual(self.words_in_the_feed(), [])

    def test_only_support_while_the_report_is_open(self):
        report = self.in_a_task()
        for user in (self.owner, self.editor, self.mika, self.viktor, self.outsider):
            self.assertEqual(self.delete(user, report).status_code, 404, user.username)
        with override_settings(REPORT_AND_BLOCK_ENABLED=False):
            self.assertEqual(self.delete(self.support, report).status_code, 404)
        self.post.assert_not_called()
        self.assertEqual(self.delete(self.support, report).status_code, 200)
        self.post.reset_mock()
        res = self.delete(self.support, report)
        self.assertEqual((res.status_code, res.data["code"]), (409, "already_answered"))
        self.post.assert_not_called()

    def test_the_reporter_is_told_and_nobody_is_told_as_the_author(self):
        for report in (self.in_a_task(), self.in_a_note()):
            InboxItems.objects.all().delete()
            self.delete(self.support, report)
            # Viktor is only who the document names: it may be wrong.
            (row,) = InboxItems.objects.all()
            self.assertEqual(
                (row.receiver, row.item_optionals["kind"]), (self.mika, "content_report_result")
            )
            event = SecurityEvent.objects.get(action="report.answered", target_id=str(report.pk))
            self.assertEqual(event.metadata, {"outcome": "item_deleted", "author": "not_known"})

    def test_the_words_exist_for_an_author_our_records_name(self):
        for report in (self.in_a_task(), self.in_a_note()):
            InboxItems.objects.all().delete()
            ContentReport.objects.filter(pk=report.pk).update(reported_user=self.viktor)
            report.refresh_from_db()
            for language, title in (
                ("en", "Your comment was deleted"),
                ("ja", "あなたのコメントは削除されました"),
            ):
                type(self.viktor).objects.filter(pk=self.viktor.pk).update(language=language)
                report = ContentReport.objects.get(pk=report.pk)
                self.assertTrue(report_notices.tell_author(report, by_support=True))
                row = InboxItems.objects.latest("pk")
                self.assertEqual(row.item_body[0]["content"][0]["text"], title)

    def test_its_first_line_leaves_the_feed_and_other_comments_stay(self):
        note = self.note()
        places = (
            (self.in_a_task(), v3_activity.SURFACE_TASK_BODY, "taskId", self.task.task_id),
            (self.in_a_note(note), v3_activity.SURFACE_PERSONAL_NOTE, "noteId", note.note_id),
        )
        for report, surface, name, object_id in places:
            Activity.objects.all().delete()
            self.announce(surface, name, object_id, "c1", "nasty")
            self.announce(surface, name, object_id, "c2", "kept")
            self.assertEqual(self.words_in_the_feed(), ["kept", "nasty"])
            self.delete(self.support, report)
            self.assertEqual(self.words_in_the_feed(), ["kept"])

    def test_a_comment_that_is_gone_closes_the_report(self):
        report = self.in_a_task()
        self.announce(v3_activity.SURFACE_TASK_BODY, "taskId", self.task.task_id, "c1", "nasty")
        self.post.return_value = answer(body=GONE)
        res = self.delete(self.support, report)
        self.assertEqual((res.status_code, res.data["report"]["outcome"]), (200, "item_deleted"))
        event = SecurityEvent.objects.get(action="report.answered")
        self.assertEqual(event.metadata, {"outcome": "item_deleted", "item": "already_gone"})
        self.assertEqual(self.words_in_the_feed(), [])

    def test_a_note_or_task_that_is_gone_is_not_asked_about(self):
        note = self.note()
        reports = [self.in_a_note(note), self.in_a_task()]
        PersonalNoteMaster.objects.filter(pk=note.pk).delete()
        TaskMaster.objects.filter(pk=self.task.pk).delete()
        for report in reports:
            self.assertEqual(self.delete(self.support, report).status_code, 200)
        self.post.assert_not_called()

    def test_a_note_or_task_that_is_in_another_team_now_is_left_alone(self):
        note = self.note()
        reports = [self.in_a_note(note), self.in_a_task()]
        other = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.outsider
        )
        PersonalNoteMaster.objects.filter(pk=note.pk).update(team=other)
        type(self.project).objects.filter(pk=self.project.pk).update(team=other)
        for report in reports:
            res = self.delete(self.support, report)
            self.assertEqual((res.status_code, res.data["code"]), (409, "item_moved"))
            self.assertTrue(self.open_still(report))
        self.post.assert_not_called()

    def test_without_collab_it_cannot_be_deleted_as_before(self):
        report = self.in_a_task()
        for missing in ("COLLAB_INTERNAL_URL", "COLLAB_INTERNAL_SECRET"):
            with override_settings(**{missing: ""}):
                page = self.call(self.support, "get", f"{REPORTS}{report.pk}/").data["report"]
                self.assertIs(page["canDeleteItem"], False)
                res = self.delete(self.support, report)
            self.assertEqual((res.status_code, res.data["code"]), (409, "cannot_delete"))
        self.post.assert_not_called()
        self.assertTrue(self.open_still(report))

    def test_the_report_stays_open_when_the_comment_was_not_deleted(self):
        report = self.in_a_task()
        self.announce(v3_activity.SURFACE_TASK_BODY, "taskId", self.task.task_id, "c1", "nasty")
        no_answer = requests.ReadTimeout("slow")
        for reply, status, code in (
            (answer(text="OK"), 409, "cannot_delete"),  # a genos-collab without the endpoint
            (answer(409, {"error": "by somebody else"}), 409, "cannot_delete"),
            (answer(500, {"error": "write failed"}), 503, "comments_unavailable"),
            (answer(503, {"error": "disabled"}), 503, "comments_unavailable"),
            (requests.ConnectTimeout("down"), 503, "comments_unavailable"),
            (no_answer, 503, "comments_unavailable"),
        ):
            self.post.side_effect = [reply]
            res = self.delete(self.support, report)
            self.assertEqual((res.status_code, res.data["code"]), (status, code), reply)
            self.assertTrue(self.open_still(report))
        self.assertEqual(self.words_in_the_feed(), ["nasty"])

    def test_deleting_again_after_closing_failed(self):
        report = self.in_a_task()
        with mock.patch.object(report_notices, "close_requests", side_effect=DatabaseError):
            self.client.raise_request_exception = False
            self.assertEqual(self.delete(self.support, report).status_code, 500)
        self.assertTrue(self.open_still(report))
        self.post.return_value = answer(body=GONE)
        self.assertEqual(self.delete(self.support, report).status_code, 200)

    def test_other_reports_of_the_comment_close_with_it_and_it_is_deleted_once(self):
        first, second = self.in_a_task(), self.in_a_task(reporter=self.viktor)
        other = self.in_a_task("c2")
        self.delete(self.support, first)
        self.post.assert_called_once()
        self.assertFalse(self.open_still(first) or self.open_still(second))
        self.assertTrue(self.open_still(other))

    def test_an_unusual_id_goes_as_it_is_and_never_another_one(self):
        unusual = "a:b\x00c"
        report = self.in_a_task(unusual)
        self.assertEqual(report.item_key, f"{self.task.task_id}:{comment_key(unusual)}")
        self.delete(self.support, report)
        self.assertEqual(self.post.call_args.kwargs["json"]["commentId"], unusual)

        self.post.reset_mock()
        cut = self.in_a_task("x" * 600)  # the copy holds the first 500 characters
        res = self.delete(self.support, cut)
        self.assertEqual((res.status_code, res.data["code"]), (409, "cannot_delete"))
        self.post.assert_not_called()
        self.assertEqual(ContentReportText.objects.filter(report=cut).count(), 1)

    def test_support_who_is_an_editor_of_the_team_is_still_support(self):
        TeamMembers.objects.create(team=self.team, attendee=self.support, member_role="editor")
        self.assertEqual(self.delete(self.support, self.in_a_note()).status_code, 200)


@override_settings(COLLAB_INTERNAL_URL=COLLAB, COLLAB_INTERNAL_SECRET=SECRET)
class ConfirmedAuthorTests(_ReportedComment):
    """A comment whose writer genos-collab's own record confirms is a report like any other
    (MIP-3644). Without the confirmation only the document names somebody, and support answers."""

    def confirmed(self, **said_by_collab):
        item = {"kind": "task_body_comment", "taskId": self.task.task_id}
        return self.reported(item, **{"confirmed": True, **said_by_collab})

    def test_the_team_answers_deletes_and_the_author_is_told(self):
        report = self.confirmed()
        self.assertEqual((report.audience, report.reported_user), ("team", self.viktor))
        InboxItems.objects.all().delete()
        self.assertEqual(self.delete(self.editor, report).status_code, 200)
        kinds = {r.receiver: r.item_optionals["kind"] for r in InboxItems.objects.all()}
        self.assertEqual(kinds[self.viktor], "content_deleted")
        event = SecurityEvent.objects.get(action="report.answered", target_id=str(report.pk))
        self.assertEqual(event.metadata, {"outcome": "item_deleted", "author": "told"})

    def test_a_note_comment_too(self):
        note = self.note()
        item = {"kind": "note_comment", "noteType": 1, "noteId": note.note_id}
        report = self.reported(item, confirmed=True)
        self.assertEqual((report.audience, report.reported_user), ("team", self.viktor))

    def test_anything_less_goes_to_support_and_names_nobody(self):
        stranger = str(uuid.uuid4())
        for said in ({"confirmed": "true"}, {"confirmed": False}, {"userId": stranger}):
            report = self.confirmed(**said)
            self.assertEqual((report.audience, report.reported_user), ("support", None), said)
            report.delete()

    def test_nobody_reports_their_own(self):
        comment = {"id": "c1", "userId": str(self.mika.pk), "confirmed": True}
        thread = {"id": "t1", "comments": [{**comment, "body": paragraph("Mine")}]}
        self.post.return_value = answer(body={"threads": [thread]})
        item = {"kind": "task_body_comment", "taskId": self.task.task_id, "commentId": "c1"}
        res = self.send(self.mika, item)
        self.assertEqual((res.status_code, res.data["code"]), (400, "own_item"))
