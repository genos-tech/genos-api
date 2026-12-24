"""Every writer of a message, a comment or a note comment passes the check before sending (MIP-3630).

`WRITERS` below is the list: a new way to write one of these gets a row here. What the check finds is
in `test_content_filter`."""

import uuid
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.api_key_models import SCOPE_WRITE, ApiKey, generate_key, hash_key
from origin.models.common.content_report_models import TeamAllowedWord
from origin.models.common.schedule_models import MemberSchedule
from origin.models.common.user_models import CustomUser
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.models.task.task_question_models import TaskQuestion
from origin.search_engine.agent.tools import MCP_ONLY_REGISTRY, REGISTRY
from origin.search_engine.agent.tools.base import ToolContext, ToolError
from origin.services import chat_messages, content_filter, schedules
from origin.tests.test_content_filter import line, listed_links
from origin.tests.test_task_personal_note_roles_revoked import TaskNoteBase

WORD = "faggot"
CLEAN = "Good morning"
TEXT_CHECK = "/api/v3/text-check/"


class Base(TaskNoteBase):
    """`author` writes; the project's chat, one task, one note on it, one message and one comment."""

    def setUp(self):
        super().setUp()
        cache.clear()
        patch = listed_links()
        patch.start()
        self.addCleanup(patch.stop)
        self.project = self.project_of("Alpha", self.author)
        self.task = self.task_in(self.project)
        self.note = self.create_task_note(self.author, self.task)
        self.channel = Channel.objects.get(project=self.project, kind=ChannelKind.PM)
        ChannelMember.objects.get_or_create(channel=self.channel, user=self.author)
        self.message = chat_messages.send_message(
            self.author, self.channel.id, body=[line("Hello")], body_text="Hello"
        ).message
        self.comment = TaskComments.objects.create(
            task=self.task, sender=self.author, comment_id=1, comment_body=[line("Hello")]
        )
        self.ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.author.id))
        self.collab = mock.Mock(return_value={"threadId": "t", "commentId": "c"})
        for name in (
            "create_thread_in",
            "reply_thread_in",
            "create_note_thread",
            "reply_note_thread",
        ):
            patch = mock.patch(f"origin.services.collab_push.{name}", self.collab)
            patch.start()
            self.addCleanup(patch.stop)
        self.authenticate(self.author)

    # Each writer takes the text and returns why it was refused, or None.

    def request(self, method, url, data):
        res = getattr(self.client, method)(url, data, format="json")
        if res.status_code == content_filter.REFUSED_STATUS:
            self.assertEqual(set(res.data), {"error", "code", "found"})
            return res.data["error"]
        self.assertLess(res.status_code, 300, res.data)

    def tool(self, name, **args):
        try:
            (REGISTRY.get(name) or MCP_ONLY_REGISTRY[name]).run(args, self.ctx)
        except ToolError as exc:
            return str(exc)

    def chat_send(self, text):
        url = f"/api/v3/channels/{self.channel.id}/messages/"
        return self.request("post", url, {"body": [line(text)], "body_text": text})

    def chat_send_with_the_word_only_in_the_plain_text(self, text):
        url = f"/api/v3/channels/{self.channel.id}/messages/"
        return self.request("post", url, {"body": [line(CLEAN)], "body_text": text})

    def chat_reply(self, text):
        url = f"/api/v3/channels/{self.channel.id}/messages/"
        data = {"body": [line(text)], "body_text": text, "parent_id": str(self.message.id)}
        return self.request("post", url, data)

    def chat_edit(self, text):
        url = f"/api/v3/messages/{self.message.id}/"
        return self.request("patch", url, {"body": [line(text)], "body_text": text})

    def comment_send(self, text):
        data = {"task_id": self.task.task_id, "comment_body": [line(text)]}
        return self.request("post", "/api/v2/task/comment/", data)

    def comment_edit(self, text):
        data = {"task_id": self.task.task_id, "comment_id": 1, "comment_body": [line(text)]}
        return self.request("put", "/api/v2/task/comment/", data)

    def tool_comment(self, text):
        return self.tool("add_comment", task_id=self.task.task_id, body_text=text)

    def tool_comment_edit(self, text):
        return self.tool("update_comment", task_id=self.task.task_id, comment_id=1, body_text=text)

    def tool_status_reason(self, text):
        return self.tool("update_task", task_id=self.task.task_id, status="WIP", reason=text)

    def tool_bulk_status_reason(self, text):
        row = {"task_id": self.task.task_id, "status": "WIP", "rationale": text}
        return self.tool("update_tasks_bulk", updates=[row])

    def tool_note_comment(self, text):
        return self.tool(
            "comment_on_note",
            note_type="task",
            note_id=self.note.note_id,
            anchor_text="secret",
            text=text,
        )

    def tool_note_reply(self, text):
        return self.tool(
            "reply_to_note_comment",
            note_type="task",
            note_id=self.note.note_id,
            thread_id=str(uuid.uuid4()),
            text=text,
        )

    def tool_task_body_comment(self, text):
        return self.tool(
            "comment_on_task_body", task_id=self.task.task_id, anchor_text="secret", text=text
        )

    def tool_task_body_reply(self, text):
        return self.tool(
            "reply_to_task_body_comment",
            task_id=self.task.task_id,
            thread_id=str(uuid.uuid4()),
            text=text,
        )

    def public_api_status_reason(self, text):
        key = generate_key()
        ApiKey.objects.create(
            user=self.author,
            team=self.team,
            name="k",
            key_hash=hash_key(key),
            prefix=key[:11],
            scope=SCOPE_WRITE,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"ApiKey {key}")
        try:
            res = self.client.patch(
                f"/api/public/v1/tasks/{self.task.task_id}/",
                {"status": "WIP", "reason": text},
                format="json",
            )
        finally:
            self.authenticate(self.author)
        if res.status_code == 400:
            return res.data["error"]
        self.assertEqual(res.status_code, 200, res.data)

    def scheduled_message(self, text):
        try:
            schedules.create(
                self.ctx,
                name=text[:3] + uuid.uuid4().hex,
                job="scheduled_message",
                params={"body": [line(text)]},
                deliver_channel_id=self.channel.id,
                frequency="daily",
                time_of_day="09:30",
            )
        except schedules.ScheduleError as exc:
            return str(exc)

    def note_comment_in_the_app(self, text):
        data = {"teamId": str(self.team.team_id), "body": [line(text)]}
        return self.request("post", TEXT_CHECK, data)

    WRITERS = (
        chat_send,
        chat_send_with_the_word_only_in_the_plain_text,
        chat_reply,
        chat_edit,
        comment_send,
        comment_edit,
        tool_comment,
        tool_comment_edit,
        tool_status_reason,
        tool_bulk_status_reason,
        tool_note_comment,
        tool_note_reply,
        tool_task_body_comment,
        tool_task_body_reply,
        public_api_status_reason,
        scheduled_message,
        note_comment_in_the_app,
    )

    def written(self):
        """Everything these writers can change."""
        return (
            list(Message.objects.order_by("pk").values_list("pk", "body", "body_text")),
            list(TaskComments.objects.order_by("pk").values_list("pk", "comment_body")),
            TaskMaster.objects.get(pk=self.task.pk).status,
            MemberSchedule.objects.count(),
            self.collab.call_count,
        )


@override_settings(REPORT_AND_BLOCK_ENABLED=True)
class SwitchedOn(Base):
    def test_every_writer_refuses_and_writes_nothing(self):
        for writer in self.WRITERS:
            for text, kind in ((WORD, "word"), ("https://evil.example.com/a", "link")):
                with self.subTest(writer=writer.__name__, kind=kind):
                    before = self.written()
                    said = writer(self, f"{CLEAN} {text}")
                    self.assertIn(content_filter.Refusal(kind).sentence, said or "")
                    self.assertNotIn(text, said)
                    self.assertEqual(self.written(), before)

    def test_every_writer_takes_an_ordinary_text_and_an_allowed_word(self):
        TeamAllowedWord.objects.create(team=self.team, word=WORD, added_by=self.author)
        for writer in self.WRITERS:
            for text in (CLEAN, f"{CLEAN} {WORD}"):
                with self.subTest(writer=writer.__name__, text=text):
                    TaskMaster.objects.filter(pk=self.task.pk).update(status="Open")
                    self.assertIsNone(writer(self, text))

    def test_a_mark_inside_a_word_does_not_hide_it(self):
        for text, kind in (("f**aggot**", "word"), ("https://evil.exa**mple.com**", "link")):
            for writer in (self.tool_comment, self.tool_comment_edit):
                said = writer(text)
                self.assertEqual(said, content_filter.Refusal(kind).sentence, (text, writer))

    def test_a_refused_answer_to_a_question_is_not_stored_and_can_be_given_again(self):
        question = TaskQuestion.objects.create(
            team=self.team,
            task=self.task,
            comment_id=1,
            asked_by=self.author,
            decider=self.author,
            question="Which?",
        )

        def answer(text):
            return self.tool(
                "record_question_answer",
                task_id=self.task.task_id,
                question_comment_id=1,
                answer_text=text,
            )

        before = self.written()
        self.assertEqual(answer(WORD), content_filter.Refusal("word").sentence)
        question.refresh_from_db()
        self.assertIsNone(question.answered_at)
        self.assertEqual(self.written(), before)
        self.assertIsNone(answer(CLEAN))

    def test_the_answer_names_the_word_or_the_link_for_the_writer(self):
        url = f"/api/v3/channels/{self.channel.id}/messages/"
        for text, code in ((WORD, "filter_word"), ("https://evil.example.com/a", "filter_link")):
            res = self.client.post(url, {"body": [line(f"a {text}.")]}, format="json")
            self.assertEqual(
                (res.status_code, res.data["code"], res.data["found"]), (422, code, text)
            )

    def test_an_ordinary_comment_costs_no_query_more(self):
        def queries():
            with CaptureQueriesContext(connection) as seen:
                self.assertIsNone(self.comment_send(CLEAN))
                self.assertIsNone(self.chat_send(CLEAN))
            return len(seen)

        queries()  # fills the caches
        # Only this check off: the switch turns on blocking too, which has queries of its own.
        with mock.patch.object(content_filter, "enabled", return_value=False):
            off = queries()
        self.assertEqual(queries(), off)


@override_settings(REPORT_AND_BLOCK_ENABLED=False)
class SwitchedOff(Base):
    def test_every_writer_takes_any_text(self):
        with mock.patch.object(content_filter, "_read") as read:
            for writer in self.WRITERS:
                if writer.__name__ == "note_comment_in_the_app":
                    continue
                with self.subTest(writer=writer.__name__):
                    TaskMaster.objects.filter(pk=self.task.pk).update(status="Open")
                    self.assertIsNone(writer(self, WORD))
        read.assert_not_called()

    def test_the_text_check_does_not_exist(self):
        data = {"teamId": str(self.team.team_id), "body": WORD}
        self.assertEqual(self.client.post(TEXT_CHECK, data, format="json").status_code, 404)


@override_settings(REPORT_AND_BLOCK_ENABLED=True)
class TextCheck(Base):
    def check(self, body, team_id=None):
        data = {"teamId": team_id or str(self.team.team_id), "body": body}
        return self.client.post(TEXT_CHECK, data, format="json")

    def test_a_teams_allowed_words_are_not_told_to_anyone_outside(self):
        TeamAllowedWord.objects.create(team=self.team, word=WORD, added_by=self.author)
        self.assertEqual(self.check(WORD).status_code, 200)
        stranger = CustomUser.objects.create_user(
            username="nobody", email="nobody@example.com", password="somepass123"
        )
        self.authenticate(stranger)
        here, nowhere = self.check(WORD), self.check(WORD, str(uuid.uuid4()))
        self.assertEqual((here.status_code, here.data), (nowhere.status_code, nowhere.data))
        self.assertEqual(here.status_code, 422)

    def test_a_wrong_team_id_and_nobody_signed_in(self):
        self.assertEqual(self.check(CLEAN, "x").status_code, 400)
        self.assertEqual(self.check(None).status_code, 200)
        self.assertEqual(self.check("a" * 200_001).status_code, 413)
        self.unauthenticate()
        self.assertEqual(self.check(CLEAN).status_code, 401)
