"""Report content or a person, block a person, a team's allowed words: the API (MIP-3627).

How long the rows stay is in `test_content_report_storage`."""

import json
import re
import uuid
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageAttachment,
)
from origin.models.common.api_key_models import SCOPE_WRITE, ApiKey, generate_key, hash_key
from origin.models.common.content_report_models import (
    ContentReport,
    ContentReportText,
    ReportKind,
    ReportReason,
    ReportStatus,
    TeamAllowedWord,
    UserBlock,
)
from origin.models.common.security_event_models import SecurityEvent
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.html_note_models import NoteHtmlRevision
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.models import AgentRun
from origin.services import allowed_words, content_reports, user_blocks
from origin.services.report_and_block import NotFound
from origin.tests.test_base import BaseAPITestCase

REPORTS = "/api/v3/reports/"
BLOCKS = "/api/v3/blocks/"
CONFIG = "/api/v2/runtime-config/"


def paragraph(text, link=None):
    content = [{"type": "text", "text": text, "styles": {}}]
    if link:
        content.append(
            {
                "type": "link",
                "href": link,
                "content": [{"type": "text", "text": "here", "styles": {}}],
            }
        )
    return [{"type": "paragraph", "content": content}]


@override_settings(REPORT_AND_BLOCK_ENABLED=True)
class Base(BaseAPITestCase):
    """`owner` owns the team, `editor` and `editor2` manage it, `mika` and `viktor` are members;
    `outsider` has nothing to do with it. Mika and Viktor share a group chat and a project."""

    def setUp(self):
        super().setUp()
        self.owner = self.user
        self.editor = self.person("editor", role="editor")
        self.editor2 = self.person("editor2", role="editor")
        self.mika = self.person("mika")
        self.viktor = self.person("viktor")
        self.outsider = self.person("outsider", member=False)
        self.support = self.person("support", member=False)
        CustomUser.objects.filter(pk=self.support.pk).update(is_staff=True)
        self.channel = self.chat(self.mika, self.viktor)
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Kiosk",
            code="KSK",
            owner=self.owner,
            project_system_user=self.owner,
        )
        for user in (self.mika, self.viktor):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=user)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="Hours", status="Open"
        )

    def person(self, name, *, role="viewer", member=True, team=None):
        user = CustomUser.objects.create_user(
            username=name, email=f"{name}@example.com", password="somepass123"
        )
        if member:
            TeamMembers.objects.create(team=team or self.team, attendee=user, member_role=role)
        return user

    def chat(self, *people, kind=ChannelKind.GM):
        channel = Channel.objects.create(team=self.team, kind=kind, title="Room", owner=people[0])
        for user in people:
            ChannelMember.objects.create(channel=channel, user=user)
        return channel

    def message(self, sender=None, text="You are useless", channel=None, link=None):
        channel = channel or self.channel
        return Message.objects.create(
            channel=channel,
            sender=sender or self.viktor,
            seq=Message.objects.filter(channel=channel).count() + 1,
            body=paragraph(text, link),
            body_text=text,
        )

    def call(self, user, method, url, data=None):
        self.authenticate(user)
        if data is None or method == "get":
            return getattr(self.client, method)(url)
        # `json.dumps` writes half a character as an escape, like a browser does.
        return getattr(self.client, method)(url, json.dumps(data), content_type="application/json")

    def send(self, user, item, **extra):
        return self.call(user, "post", REPORTS, {"item": item, "reason": "harassment", **extra})

    def report_message(self, user=None, message=None, **extra):
        message = message or self.message()
        res = self.send(user or self.mika, self.item(message), **extra)
        self.assertEqual(res.status_code, 201, res.data)
        return ContentReport.objects.get(pk=res.data["report"]["id"])

    def item(self, message):
        return {"kind": "message", "messageId": str(message.pk)}

    def copy(self, report_id):
        return json.loads(ContentReportText.objects.get(report=report_id).item_copy)

    def visible_to(self, user, report):
        """The list, the page of one report, and answering it must agree."""
        listed = str(report.pk) in {
            r["id"] for r in self.call(user, "get", REPORTS).data["reports"]
        }
        one = self.call(user, "get", f"{REPORTS}{report.pk}/")
        if not listed:
            answer = self.call(
                user, "post", f"{REPORTS}{report.pk}/answer/", {"outcome": "handled"}
            )
            missing = self.call(user, "get", f"{REPORTS}{uuid.uuid4()}/")
            delete = self.call(user, "post", f"{REPORTS}{report.pk}/delete-item/", {})
            for res in (one, answer, delete):
                self.assertEqual((res.status_code, res.data), (404, missing.data))
        else:
            self.assertEqual(one.status_code, 200)
        return listed


class SwitchTests(Base):
    def routes(self):
        report = f"{REPORTS}{uuid.uuid4()}/"
        words = f"/api/v3/teams/{self.team.team_id}/allowed-words/"
        return [
            ("get", REPORTS),
            ("post", REPORTS),
            ("get", report),
            ("post", f"{report}answer/"),
            ("post", f"{report}delete-item/"),
            ("get", BLOCKS),
            ("post", BLOCKS),
            ("delete", f"{BLOCKS}{self.viktor.pk}/"),
            ("get", words),
            ("post", words),
            ("delete", f"{words}1/"),
        ]

    def test_with_the_switch_off_no_route_answers_and_the_config_is_what_it_was(self):
        with override_settings(REPORT_AND_BLOCK_ENABLED=False):
            for method, url in self.routes():
                res = self.call(self.owner, method, url, {})
                self.assertEqual(res.status_code, 404, (method, url))
            config = self.call(self.owner, "get", CONFIG)
        self.assertEqual(config.status_code, 200)
        self.assertNotIn("report_and_block", config.data)
        self.assertNotIn("report_reasons_to_support", config.data)

    def test_with_the_switch_on_the_config_names_it(self):
        config = self.call(self.mika, "get", CONFIG).data
        self.assertIs(config["report_and_block"], True)
        self.assertEqual(config["report_reasons_to_support"], ["hate", "sexual"])

    def test_a_person_must_be_signed_in_and_an_api_key_is_not_enough(self):
        key = generate_key()
        ApiKey.objects.create(
            team=self.team,
            user=self.owner,
            name="k",
            key_hash=hash_key(key),
            scope=SCOPE_WRITE,
        )
        for headers in ({}, {"HTTP_AUTHORIZATION": f"Bearer {key}"}):
            self.client.credentials(**headers)
            for method, url in self.routes():
                self.assertEqual(getattr(self.client, method)(url).status_code, 401, url)


class ReportItemTests(Base):
    def test_a_message_is_copied_by_the_server(self):
        message = self.message(link="https://scam.example/x")
        MessageAttachment.objects.create(
            message=message,
            file="chats/a/b/stored.png",
            original_name="photo.png",
            mime="image/png",
        )
        res = self.send(
            self.mika,
            {**self.item(message), "text": "forged", "copy": {"text": "forged"}},
            note=" He does this daily. ",
            copy={"text": "forged"},
            reportedUserId=str(self.owner.pk),
        )

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["report"]["goesTo"], "team")
        row = ContentReport.objects.get()
        self.assertEqual((row.reporter, row.reported_user), (self.mika, self.viktor))
        self.assertEqual((str(row.team_id), row.reason), (str(self.team.team_id), "harassment"))
        self.assertEqual(row.text.note, "He does this daily.")
        copy = self.copy(row)
        self.assertIn("You are useless", copy["text"])
        self.assertIn("https://scam.example/x", copy["text"])
        self.assertEqual(copy["files"][0]["name"], "photo.png")
        self.assertNotIn("forged", json.dumps(copy))

    def test_the_copy_stays_when_the_message_is_changed_or_erased(self):
        message = self.message()
        report = self.report_message(message=message)
        Message.objects.filter(pk=message.pk).update(
            body=[], body_text="", deleted_at=timezone.now()
        )
        self.assertIn("You are useless", self.copy(report)["text"])
        Message.objects.filter(pk=message.pk).delete()
        self.assertTrue(self.visible_to(self.editor, report))

    def test_a_long_text_is_cut_and_says_so(self):
        copy = self.copy(self.report_message(message=self.message(text="a" * 30_000)))
        self.assertEqual((len(copy["text"]), copy["truncated"]), (20_000, True))

    def test_a_message_the_person_cannot_open_does_not_exist(self):
        private = self.message(channel=self.chat(self.viktor, self.owner))
        gone = self.message()
        Message.objects.filter(pk=gone.pk).update(deleted_at=timezone.now())
        closed_chat = self.chat(self.mika, self.viktor)
        in_closed = self.message(channel=closed_chat)
        Channel.objects.filter(pk=closed_chat.pk).update(is_deleted=True)
        missing = self.send(self.mika, {"kind": "message", "messageId": str(uuid.uuid4())})
        self.assertEqual(missing.status_code, 404)
        for item in (
            self.item(private),
            self.item(gone),
            self.item(in_closed),
            {"kind": "message", "messageId": "nonsense"},
            {"kind": "message"},
        ):
            res = self.send(self.mika, item)
            self.assertEqual((res.status_code, res.data), (404, missing.data), item)
        self.assertFalse(ContentReport.objects.exists())

    def test_a_message_older_than_the_plans_history_does_not_exist(self):
        message = self.message()
        cutoff = (90, timezone.now() + timedelta(minutes=1))
        with mock.patch("origin.views.chat.message_views._retention_cutoff", return_value=cutoff):
            self.assertEqual(self.send(self.mika, self.item(message)).status_code, 404)

    def test_a_task_comment(self):
        comment = TaskComments.objects.create(
            task=self.task, sender=self.viktor, comment_id=3, comment_body=paragraph("Idiot")
        )
        item = {"kind": "task_comment", "taskId": self.task.task_id, "commentId": 3}

        self.assertEqual(self.send(self.outsider, item).status_code, 404)
        self.assertEqual(self.send(self.editor, item).status_code, 404)  # not on the project
        self.assertEqual(self.send(self.mika, {**item, "commentId": 9}).status_code, 404)
        res = self.send(self.mika, item)

        self.assertEqual(res.status_code, 201, res.data)
        row = ContentReport.objects.get()
        self.assertEqual((row.reported_user, row.team), (self.viktor, self.team))
        self.assertEqual(self.copy(row)["text"], "Idiot")
        TaskComments.objects.filter(pk=comment.pk).update(is_deleted=True)
        self.assertEqual(self.send(self.owner, item).status_code, 404)

    def _shared_note(self):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.viktor, title="List", body=paragraph("Rude words")
        )
        NotePermissionMaster.objects.create(
            team=self.team, user=self.mika, note_type=1, note_id=note.note_id, role_id=1
        )
        return note

    def test_a_note(self):
        note = self._shared_note()
        item = {"kind": "note", "noteType": 1, "noteId": note.note_id}

        self.assertEqual(self.send(self.editor, item).status_code, 404)
        self.assertEqual(self.send(self.mika, {**item, "noteType": 2}).status_code, 404)
        res = self.send(self.mika, item)

        self.assertEqual(res.status_code, 201, res.data)
        row = ContentReport.objects.get()
        self.assertEqual(row.reported_user, self.viktor)
        self.assertEqual((self.copy(row)["title"], self.copy(row)["text"]), ("List", "Rude words"))

    def _threads(self, author):
        return [
            {
                "id": "t1",
                "comments": [
                    {"id": "gone", "userId": str(author), "deleted": True, "body": []},
                    {"id": "c1", "userId": str(author), "body": paragraph("Nasty")},
                ],
            }
        ]

    def test_a_comment_in_a_note(self):
        note = self._shared_note()
        item = {"kind": "note_comment", "noteType": 1, "noteId": note.note_id, "commentId": "c1"}
        with mock.patch("origin.services.collab_push.read_note_threads") as read:
            read.return_value = self._threads(self.viktor.pk)
            self.assertEqual(self.send(self.editor, item).status_code, 404)
            read.assert_not_called()
            for other in ("gone", "c9", "", None, ["c1"]):
                self.assertEqual(
                    self.send(self.mika, {**item, "commentId": other}).status_code, 404
                )
            res = self.send(self.mika, item)
            # Only the document says who wrote it, so support looks, not the team.
            self.assertEqual((res.status_code, res.data["report"]["goesTo"]), (201, "support"))
            read.assert_called_with("personal", note.note_id)
            read.return_value = None
            unreadable = self.send(self.mika, {**item, "commentId": "c2"})
        self.assertEqual(
            (unreadable.status_code, unreadable.data["code"]), (503, "comments_unavailable")
        )
        row = ContentReport.objects.get()
        self.assertEqual((row.reported_user, self.copy(row)["text"]), (None, "Nasty"))
        self.assertEqual(self.copy(row)["authorInDocument"], str(self.viktor.pk))

    def test_a_document_comment_with_an_unusual_id_or_text_can_be_reported(self):
        for number, comment_id in enumerate(("x" * 300, "a:b\x00c")):
            comment = {
                "id": comment_id,
                "userId": str(self.mika.pk),  # the document names the reporter: no reason to refuse
                "body": paragraph("half \ud83d"),
                "createdAt": "\ud83d" * 100,
            }
            item = {
                "kind": "task_body_comment",
                "taskId": self.task.task_id,
                "commentId": comment_id,
            }
            with mock.patch("origin.services.collab_push.read_task_body_threads") as read:
                read.return_value = [{"id": "t", "comments": [comment]}]
                res = self.send(self.mika, item)
                again = self.send(self.mika, item)
            self.assertEqual((res.status_code, again.status_code), (201, 200), number)
            detail = self.call(self.support, "get", f"{REPORTS}{res.data['report']['id']}/")
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.data["report"]["copy"]["text"], "half ?")
            self.assertEqual(detail.data["report"]["copy"]["commentId"], comment_id)
            detail.render()

    def test_the_copy_of_a_page_has_its_addresses(self):
        note = self._shared_note()
        page = (
            '<!doctype html><title>T</title><a href="https://scam.example/a?x=1&amp;y=2">Sign in</a>'
            '<a href="#top">Up</a><img src="data:image/png;base64,AAAA"><img src="/i.png">'
            '<form action="https://scam.example/post"></form><a href="https://scam.example/a?x=1&amp;y=2">'
        )
        PersonalNoteMaster.objects.filter(pk=note.pk).update(body_format="html")
        NoteHtmlRevision.objects.create(
            note_type=1, note_id=note.note_id, rev=4, html=page, sha256="0", size=len(page)
        )
        res = self.send(self.mika, {"kind": "note", "noteType": 1, "noteId": note.note_id})
        copy = self.copy(res.data["report"]["id"])
        self.assertEqual((copy["format"], copy["pageVersion"]), ("html", 4))
        self.assertEqual(
            copy["addresses"],
            [
                "https://scam.example/a?x=1&y=2",
                "data:image/png;base64",
                "/i.png",
                "https://scam.example/post",
            ],
        )

    def test_a_comment_in_a_tasks_text(self):
        item = {"kind": "task_body_comment", "taskId": self.task.task_id, "commentId": "c1"}
        with mock.patch("origin.services.collab_push.read_task_body_threads") as read:
            read.return_value = self._threads(uuid.uuid4())
            self.assertEqual(self.send(self.outsider, item).status_code, 404)
            res = self.send(self.mika, item)
        self.assertEqual((res.status_code, res.data["report"]["goesTo"]), (201, "support"))
        self.assertIsNone(ContentReport.objects.get().reported_user)

    def test_a_person(self):
        CustomUser.objects.filter(pk=self.viktor.pk).update(role="Technician")
        item = {"kind": "person", "teamId": str(self.team.team_id), "userId": str(self.viktor.pk)}

        self.assertEqual(self.send(self.outsider, item).status_code, 404)
        self.assertEqual(
            self.send(self.mika, {**item, "userId": str(self.outsider.pk)}).status_code, 404
        )
        self.assertEqual(self.send(self.mika, {**item, "teamId": "x"}).status_code, 404)
        res = self.send(self.mika, item)

        self.assertEqual(res.status_code, 201, res.data)
        copy = self.copy(res.data["report"]["id"])
        self.assertEqual((copy["name"], copy["jobTitle"]), ("viktor", "Technician"))

    def test_an_assistant_answer_goes_to_support_and_the_question_only_when_allowed(self):
        run = AgentRun.objects.create(
            team_id=str(self.team.team_id),
            user_id=str(self.mika.pk),
            query="my private question",
            final_answer_text="A bad answer",
        )
        item = {"kind": "assistant_answer", "runId": str(run.run_id)}

        self.assertEqual(self.send(self.viktor, item).status_code, 404)
        res = self.send(self.mika, item)
        self.assertEqual((res.status_code, res.data["report"]["goesTo"]), (201, "support"))
        self.assertNotIn("question", self.copy(res.data["report"]["id"]))
        self.assertFalse(self.visible_to(self.owner, ContentReport.objects.get()))

        ContentReport.objects.all().delete()
        res = self.send(self.mika, {**item, "includeQuestion": True})
        self.assertEqual(self.copy(res.data["report"]["id"])["question"], "my private question")

    def test_nobody_reports_their_own(self):
        res = self.send(self.viktor, self.item(self.message()))
        self.assertEqual((res.status_code, res.data["code"]), (400, "own_item"))
        me = {"kind": "person", "teamId": str(self.team.team_id), "userId": str(self.viktor.pk)}
        self.assertEqual(self.send(self.viktor, me).data["code"], "own_item")

    def test_a_malformed_request_is_refused(self):
        item = self.item(self.message())
        for body in (
            {},
            {"item": item},
            {"item": item, "reason": "nonsense"},
            {"item": item, "reason": ["spam"]},
            {"item": "text", "reason": "spam"},
            {"item": {"kind": "planet"}, "reason": "spam"},
            {"item": {"kind": ["message"]}, "reason": "spam"},
            {"item": item, "reason": "spam", "note": 5},
            {"item": item, "reason": "spam", "note": "half \ud83d"},
            {"item": item, "reason": "spam", "note": "a" * 1001},
            {"item": item, "reason": "spam", "toSupport": "yes"},
        ):
            self.assertEqual(self.call(self.mika, "post", REPORTS, body).status_code, 400, body)
        self.assertFalse(ContentReport.objects.exists())


class LimitTests(Base):
    def test_a_second_report_is_the_first_one_until_it_is_answered(self):
        message = self.message()
        first = self.report_message(message=message)

        again = self.send(self.mika, self.item(message), reason="spam", note="other")

        self.assertEqual((again.status_code, again.data["report"]["id"]), (200, str(first.pk)))
        self.assertEqual(ContentReport.objects.count(), 1)
        content_reports.answer(self.editor, first.pk, "kept")
        self.assertEqual(self.send(self.mika, self.item(message)).status_code, 201)

    def test_asking_for_support_passes_the_open_report_on(self):
        message = self.message()
        first = self.report_message(message=message)
        self.assertFalse(self.visible_to(self.support, first))

        for _ in range(2):
            again = self.send(self.mika, self.item(message), toSupport=True)
            self.assertEqual((again.status_code, again.data["report"]["goesTo"]), (200, "support"))

        self.assertTrue(self.visible_to(self.support, first))
        self.assertTrue(self.visible_to(self.editor, first))
        events = SecurityEvent.objects.filter(target_id=str(first.pk)).order_by("event_id")
        self.assertEqual(
            [e.metadata for e in events], [{}, {"passed_on": "support", "why": "reporter"}]
        )

    def test_it_is_passed_on_when_the_author_became_an_editor(self):
        message = self.message()
        first = self.report_message(message=message)
        TeamMembers.objects.filter(attendee=self.viktor).update(member_role="editor")
        self.send(self.mika, self.item(message))
        self.assertTrue(self.visible_to(self.support, first))

    def test_an_account_being_deleted_sends_nothing(self):
        message = self.message()
        CustomUser.objects.filter(pk=self.mika.pk).update(is_deleted=True)
        with self.assertRaises(NotFound):  # `self.mika` was read before the deletion
            content_reports.send_report(self.mika, item=self.item(message), reason="spam")
        self.assertFalse(ContentReport.objects.exists())

    def test_two_people_can_report_the_same_item(self):
        chat = self.chat(self.mika, self.viktor, self.owner)
        message = self.message(channel=chat)
        self.report_message(self.mika, message)
        self.report_message(self.owner, message)

    def test_the_daily_number(self):
        with mock.patch.object(content_reports, "REPORTS_PER_DAY", 2):
            open_one = self.message()
            self.report_message(message=open_one)
            self.report_message()
            res = self.send(self.mika, self.item(self.message()))
            self.assertEqual((res.status_code, res.data["code"]), (429, "report_limit"))
            # The one that is open already is still answered with.
            self.assertEqual(self.send(self.mika, self.item(open_one)).status_code, 200)
            ContentReport.objects.update(created_at=timezone.now() - timedelta(hours=25))
            self.report_message()


class WhoReadsTests(Base):
    """One rule, `readable_reports`, for the list, one report and the answer."""

    def readers(self, report, *people):
        return {p.username for p in people if self.visible_to(p, report)}

    def everybody(self):
        guest = self.person("guest", member=False)
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=guest, member_role="guest"
        )
        other_team = TeamMaster.objects.create(
            team_name="Other", team_email="o@example.com", owner=self.outsider
        )
        # Editor there, viewer here.
        TeamMembers.objects.create(team=other_team, attendee=self.user2, member_role="editor")
        return (
            self.owner,
            self.editor,
            self.editor2,
            self.mika,
            self.viktor,
            self.user2,
            self.outsider,
            guest,
            self.support,
        )

    def test_a_report_for_the_team(self):
        report = self.report_message()
        self.assertEqual(self.readers(report, *self.everybody()), {"testuser", "editor", "editor2"})

    def test_a_report_for_support(self):
        report = self.report_message(toSupport=True)
        self.assertEqual(self.readers(report, *self.everybody()), {"support"})

    def test_a_report_passed_on_is_read_by_both(self):
        report = self.report_message()
        ContentReport.objects.filter(pk=report.pk).update(escalated_at=timezone.now())
        self.assertEqual(
            self.readers(report, *self.everybody()), {"testuser", "editor", "editor2", "support"}
        )

    def test_a_report_about_an_owner_or_editor_goes_to_support(self):
        for author in (self.owner, self.editor):
            chat = self.chat(self.mika, author)
            report = self.report_message(message=self.message(author, channel=chat))
            self.assertEqual(report.audience, "support")
            self.assertEqual(self.readers(report, *self.everybody_once()), {"support"})

    def everybody_once(self):
        return (self.owner, self.editor, self.editor2, self.mika, self.support)

    def test_the_reported_person_never_reads_it_whatever_they_become(self):
        report = self.report_message()
        TeamMembers.objects.filter(attendee=self.viktor).update(member_role="editor")
        self.assertFalse(self.visible_to(self.viktor, report))
        TeamMaster.objects.filter(pk=self.team.pk).update(owner=self.viktor)
        self.assertFalse(self.visible_to(self.viktor, report))
        CustomUser.objects.filter(pk=self.viktor.pk).update(is_staff=True)
        ContentReport.objects.filter(pk=report.pk).update(escalated_at=timezone.now())
        self.assertFalse(self.visible_to(self.viktor, report))
        self.assertTrue(self.visible_to(self.editor, report))

    def test_a_manager_does_not_answer_the_report_they_sent(self):
        chat = self.chat(self.editor, self.viktor)
        report = self.report_message(self.editor, self.message(channel=chat))
        self.assertEqual(report.audience, "team")
        self.assertEqual(
            self.readers(report, self.owner, self.editor, self.editor2), {"testuser", "editor2"}
        )

    def test_it_goes_to_support_when_only_the_reporter_could_answer(self):
        TeamMembers.objects.filter(member_role="editor").update(member_role="viewer")
        chat = self.chat(self.owner, self.viktor)
        report = self.report_message(self.owner, self.message(channel=chat))
        self.assertEqual(report.audience, "support")

    def test_somebody_who_left_or_lost_the_role_reads_nothing(self):
        report = self.report_message()
        TeamMembers.objects.filter(attendee=self.editor).update(is_deleted=True)
        TeamMembers.objects.filter(attendee=self.editor2).update(member_role="viewer")
        self.assertEqual(
            self.readers(report, self.owner, self.editor, self.editor2, self.support), {"testuser"}
        )

    def test_support_reads_it_when_nobody_in_the_team_can_answer_any_more(self):
        TeamMembers.objects.filter(attendee=self.editor2).update(member_role="viewer")
        chat = self.chat(self.owner, self.viktor)
        report = self.report_message(self.owner, self.message(channel=chat))
        self.assertFalse(self.visible_to(self.support, report))
        CustomUser.objects.filter(pk=self.editor.pk).update(is_deleted=True)
        self.assertTrue(self.visible_to(self.support, report))
        # The reporter's account is gone: the owner may answer again.
        ContentReport.objects.filter(pk=report.pk).update(reporter=None)
        self.assertFalse(self.visible_to(self.support, report))
        self.assertTrue(self.visible_to(self.owner, report))

    def test_a_closed_teams_reports_are_read_by_support_only(self):
        report = self.report_message()
        TeamMaster.objects.filter(pk=self.team.pk).update(is_deleted=True)
        self.assertFalse(self.visible_to(self.owner, report))
        self.assertTrue(self.visible_to(self.support, report))


class AnswerTests(Base):
    def test_the_page_of_a_report(self):
        report = self.report_message(note="Please look")
        data = self.call(self.editor, "get", f"{REPORTS}{report.pk}/").data["report"]
        self.assertEqual(data["item"], {"kind": "message", "messageId": report.item_key})
        self.assertEqual((data["note"], data["copy"]["text"]), ("Please look", "You are useless"))
        self.assertEqual(data["reporter"]["name"], "mika")
        self.assertEqual(data["reportedPerson"]["name"], "viktor")
        self.assertEqual((data["status"], data["outcome"]), ("open", None))

    def test_the_list_holds_no_private_words(self):
        self.report_message(note="Please look")
        body = json.dumps(self.call(self.editor, "get", REPORTS).data, default=str)
        self.assertNotIn("Please look", body)
        self.assertNotIn("useless", body)

    def test_an_answer_closes_it_once(self):
        report = self.report_message()
        url = f"{REPORTS}{report.pk}/answer/"
        for wrong in ({}, {"outcome": "item_deleted"}, {"outcome": "x"}, {"outcome": ["kept"]}):
            self.assertEqual(self.call(self.editor, "post", url, wrong).status_code, 400)

        res = self.call(self.editor, "post", url, {"outcome": "handled"})
        second = self.call(self.owner, "post", url, {"outcome": "kept"})

        self.assertEqual((res.status_code, res.data["report"]["outcome"]), (200, "handled"))
        self.assertEqual((second.status_code, second.data["code"]), (409, "already_answered"))
        report.refresh_from_db()
        self.assertEqual((report.outcome, report.answered_by), ("handled", self.editor))
        self.assertEqual(self.call(self.owner, "get", REPORTS).data["reports"], [])
        done = self.call(self.owner, "get", f"{REPORTS}?status=answered").data["reports"]
        self.assertEqual([r["id"] for r in done], [str(report.pk)])

    def test_a_report_whose_words_were_removed_still_opens(self):
        report = self.report_message()
        content_reports.answer(self.editor, report.pk, "kept")
        ContentReportText.objects.all().delete()
        data = self.call(self.editor, "get", f"{REPORTS}{report.pk}/").data["report"]
        self.assertEqual((data["note"], data["copy"]), (None, None))

    def test_pages_and_the_team_filter(self):
        made = [str(self.report_message().pk) for _ in range(5)]
        ContentReport.objects.update(created_at=timezone.now())  # one moment: the id decides
        with mock.patch("origin.views.common.report_block_views.PAGE_SIZE", 2):
            seen, before = [], None
            for _ in range(3):
                url = REPORTS + (f"?before={before}" if before else "")
                page = self.call(self.editor, "get", url).data
                seen += [r["id"] for r in page["reports"]]
                before = page["nextBefore"]
        self.assertIsNone(before)
        self.assertEqual(sorted(seen), sorted(made))
        for query, code in (
            (f"teamId={self.team.team_id}", 200),
            ("teamId=x", 400),
            ("status=x", 400),
            ("before=x", 400),
            (f"before={uuid.uuid4()}", 400),
        ):
            self.assertEqual(self.call(self.editor, "get", f"{REPORTS}?{query}").status_code, code)
        other = self.call(self.editor, "get", f"{REPORTS}?teamId={uuid.uuid4()}")
        self.assertEqual(other.data["reports"], [])

    def test_the_next_page_after_its_last_report_was_answered(self):
        for _ in range(3):
            self.report_message()
        with mock.patch("origin.views.common.report_block_views.PAGE_SIZE", 2):
            before = self.call(self.editor, "get", REPORTS).data["nextBefore"]
            content_reports.answer(self.editor, before, "kept")
            page = self.call(self.editor, "get", f"{REPORTS}?before={before}")
        self.assertEqual((page.status_code, len(page.data["reports"])), (200, 1))

    def test_a_longer_list_costs_no_more_queries(self):
        def cost():
            with CaptureQueriesContext(connection) as ctx:
                self.call(self.editor, "get", REPORTS)
            return len(ctx.captured_queries)

        self.report_message()
        one = cost()
        for _ in range(4):
            self.report_message()
        self.assertEqual(cost(), one)


class PrivacyTests(Base):
    def test_every_step_is_logged_without_a_word_and_not_on_the_teams_log(self):
        with self.assertLogs("origin", level="INFO") as logs:
            report = self.report_message(
                note="secret-note", message=self.message(text="secret-text")
            )
            self.call(self.editor, "post", f"{REPORTS}{report.pk}/answer/", {"outcome": "handled"})
        events = SecurityEvent.objects.filter(target_id=str(report.pk)).order_by("event_id")
        self.assertEqual(
            [(e.action, str(e.actor_id)) for e in events],
            [("report.sent", str(self.mika.pk)), ("report.answered", str(self.editor.pk))],
        )
        stored = json.dumps(list(events.values()), default=str) + "\n".join(logs.output)
        for word in ("secret-note", "secret-text", "harassment", "viktor", str(self.viktor.pk)):
            self.assertNotIn(word, stored)
        log = self.call(
            self.owner, "get", f"/api/v2/team/security-events/?team_id={self.team.team_id}"
        )
        self.assertEqual(log.status_code, 200)
        self.assertNotIn(str(report.pk), json.dumps(log.data, default=str))


class BlockTests(Base):
    def block(self, user, person_id):
        return self.call(user, "post", BLOCKS, {"userId": str(person_id)})

    def names(self, user):
        return [b["person"]["name"] for b in self.call(user, "get", BLOCKS).data["blocks"]]

    def test_block_list_and_unblock(self):
        self.assertEqual(self.block(self.mika, self.viktor.pk).status_code, 201)
        self.assertEqual(self.block(self.mika, self.viktor.pk).status_code, 200)
        self.assertEqual(self.block(self.mika, self.owner.pk).status_code, 201)
        self.assertEqual(self.names(self.mika), ["testuser", "viktor"])

        for _ in range(2):
            res = self.call(self.mika, "delete", f"{BLOCKS}{self.viktor.pk}/")
            self.assertEqual(res.status_code, 204)
        self.assertEqual(self.names(self.mika), ["testuser"])

    def test_a_person_who_cannot_be_seen_does_not_exist(self):
        system = self.person("system")
        CustomUser.objects.filter(pk=system.pk).update(is_system_user=True)
        left = self.person("left")
        CustomUser.objects.filter(pk=left.pk).update(is_deleted=True)
        missing = self.block(self.mika, uuid.uuid4())
        self.assertEqual(missing.status_code, 404)
        for person_id in (self.outsider.pk, system.pk, left.pk, "nonsense"):
            res = self.block(self.mika, person_id)
            self.assertEqual((res.status_code, res.data), (404, missing.data))
        self.assertEqual(self.block(self.mika, self.mika.pk).data["code"], "own_account")

    def test_a_guest_and_a_member_can_block_each_other(self):
        guest = self.person("guest", member=False)
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=guest, member_role="guest"
        )
        self.assertEqual(self.block(guest, self.viktor.pk).status_code, 201)
        self.assertEqual(self.block(self.viktor, guest.pk).status_code, 201)
        self.assertEqual(self.block(guest, self.user2.pk).status_code, 404)

    def test_somebody_who_left_but_wrote_in_the_chat_can_be_blocked(self):
        self.message()
        ChannelMember.objects.filter(user=self.viktor).update(is_deleted=True)
        TeamMembers.objects.filter(attendee=self.viktor).update(is_deleted=True)
        ProjectMembers.objects.filter(attendee=self.viktor).delete()
        self.assertEqual(self.block(self.mika, self.viktor.pk).status_code, 201)
        self.assertEqual(self.block(self.user2, self.viktor.pk).status_code, 404)

    def test_the_cap(self):
        with mock.patch.object(user_blocks, "MAX_BLOCKS", 1):
            self.block(self.mika, self.viktor.pk)
            res = self.block(self.mika, self.owner.pk)
            self.assertEqual((res.status_code, res.data["code"]), (409, "block_limit"))
            self.assertEqual(self.block(self.mika, self.viktor.pk).status_code, 200)

    def test_nothing_the_blocked_person_reads_changes(self):
        """The same requests before and after the block and the report: same status, same body, same
        number of queries."""
        message = self.message()
        team, mika = self.team.team_id, self.mika.pk
        urls = [
            BLOCKS,
            REPORTS,
            CONFIG,
            f"/api/v2/team/getTeamMembers/?team_id={team}&team_name=T&user_id={self.viktor.pk}",
            f"/api/v3/channels/?team_id={team}",
            f"/api/v3/channels/{self.channel.pk}/messages/",
            f"/api/v3/channels/{self.channel.pk}/members/",
            "/api/v3/activities/",
            f"/api/v2/user/security-events/?user={mika}",
        ]

        def read():
            seen = {}
            for url in urls:
                self.authenticate(self.viktor)
                with CaptureQueriesContext(connection) as ctx:
                    res = self.client.get(url)
                body = json.dumps(res.data, default=str, sort_keys=True)
                # Times counted from the moment of the answer.
                body = re.sub(r'"(server_time|since|cutoff)": "[^"]*"', "", body)
                seen[url] = (res.status_code, body, len(ctx.captured_queries))
            return seen

        read()  # fills the caches
        before = read()
        self.assertEqual({s for s, _b, _q in before.values()}, {200}, before)
        self.assertEqual(self.block(self.mika, self.viktor.pk).status_code, 201)
        self.report_message(message=message)
        self.assertEqual(read(), before)
        # Acting on the person who blocked them answers as it does for anybody else.
        self.assertEqual(self.block(self.viktor, self.mika.pk).status_code, 201)


class AllowedWordTests(Base):
    def url(self, word_id=None, team_id=None):
        base = f"/api/v3/teams/{team_id or self.team.team_id}/allowed-words/"
        return base if word_id is None else f"{base}{word_id}/"

    def add(self, word, user=None):
        return self.call(user or self.editor, "post", self.url(), {"word": word})

    def test_owner_and_editors_change_the_list(self):
        res = self.add("  ＢＡＳＴＡＲＤ  file ")
        self.assertEqual((res.status_code, res.data["word"]["word"]), (201, "bastard file"))
        self.assertEqual(self.add("Bastard File", self.owner).status_code, 200)
        listed = self.call(self.owner, "get", self.url()).data["words"]
        self.assertEqual([w["word"] for w in listed], ["bastard file"])
        word_id = listed[0]["id"]
        self.assertEqual(self.call(self.owner, "delete", self.url(word_id)).status_code, 204)
        self.assertEqual(self.call(self.owner, "delete", self.url(word_id)).status_code, 404)

    def test_other_members_may_not_and_for_outsiders_the_team_does_not_exist(self):
        self.add("heron")
        word_id = TeamAllowedWord.objects.get().pk
        guest = self.person("guest", member=False)
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=guest, member_role="guest"
        )
        missing = self.call(self.owner, "get", self.url(team_id=uuid.uuid4()))
        self.assertEqual(missing.status_code, 404)
        for method, url in (
            ("get", self.url()),
            ("post", self.url()),
            ("delete", self.url(word_id)),
        ):
            self.assertEqual(self.call(self.mika, method, url, {"word": "x"}).status_code, 403)
            for user in (self.outsider, guest, self.support):
                res = self.call(user, method, url, {"word": "x"})
                self.assertEqual((res.status_code, res.data), (404, missing.data))
        self.assertEqual(TeamAllowedWord.objects.count(), 1)

    def test_a_word_of_another_team_is_not_reached_through_this_one(self):
        other = TeamMaster.objects.create(team_name="O", team_email="o@example.com")
        word = TeamAllowedWord.objects.create(team=other, word="heron")
        self.assertEqual(self.call(self.owner, "delete", self.url(word.pk)).status_code, 404)
        self.assertTrue(TeamAllowedWord.objects.filter(pk=word.pk).exists())

    def test_what_is_not_a_word_is_refused(self):
        for word in (None, 5, "", "   ", "a" * 65, "a\x00b", "\ud800"):
            self.assertEqual(self.add(word).status_code, 400, repr(word))

    def test_the_cap(self):
        with mock.patch.object(allowed_words, "MAX_WORDS", 1):
            self.add("heron")
            res = self.add("crane")
            self.assertEqual((res.status_code, res.data["code"]), (409, "word_limit"))
            self.assertEqual(self.add("heron").status_code, 200)


class ReportAndBlockAreApartTests(Base):
    def test_a_report_does_not_block_and_a_block_does_not_report(self):
        self.report_message()
        self.assertFalse(UserBlock.objects.exists())
        self.assertEqual(ContentReport.objects.get().status, ReportStatus.OPEN)
        self.assertIn(ContentReport.objects.get().kind, ReportKind.values)
        self.assertIn(ContentReport.objects.get().reason, ReportReason.values)
