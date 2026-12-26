"""An answer typed inside a notification on the phone (MIP-4040)."""

import json
import uuid
from datetime import timedelta
from unittest import mock

from django.core import signing
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.chat.unified_models import (
    Activity,
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    ReadCursor,
)
from origin.models.common.app_session_models import AppSession
from origin.models.common.create_correlation_models import CreateCorrelation
from origin.models.common.notification_models import AppPushDevice
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import app_push_message, chat_messages, push_replies, webpush_dispatch
from origin.services.credential_revocation import end_all_credentials
from origin.services.unified_writer import task_comment_message_uuid
from origin.tests.test_app_push import CONFIGURED, END, PHONE_KEY, PUSH, _AppBase, opened

REPLY = "/api/v2/app/push/reply/"
COMMENT = "/api/v2/task/comment/"


class ReplyWordsTests(SimpleTestCase):
    def test_an_address_is_a_link_and_the_rest_is_text(self):
        block = push_replies._paragraph("see https://example.com/a_(b), ok")
        self.assertEqual(
            [(part["type"], part.get("href") or part.get("text")) for part in block["content"]],
            [("text", "see "), ("link", "https://example.com/a_(b)"), ("text", ", ok")],
        )

    def test_an_address_alone_and_none_at_all(self):
        self.assertEqual(
            push_replies._paragraph("https://example.com")["content"][0]["href"],
            "https://example.com",
        )
        self.assertEqual(push_replies._paragraph("")["content"], [])
        self.assertEqual(push_replies._paragraph("https://")["content"][0]["type"], "text")

    def test_with_a_reply_the_longest_one_still_fits_what_apple_takes(self):
        reply = {
            "id": str(uuid.uuid4()),
            "pass": "x" * 240,
            "chat": str(uuid.uuid4()),
            "thread": str(uuid.uuid4()),
        }
        payload, _ = app_push_message.compose(
            key_b64=PHONE_KEY,
            language="ja",
            title="🙂" * 400,
            subtitle="🙂" * 400,
            body="🙂" * 400,
            url="/workspace/chat/mdm/" + "x" * 280,
            category="thread_replies",
            tag="x",
            badge=999999,
            who=str(uuid.uuid4()),
            app="chatgpt",
            direct=True,
            team_id=uuid.uuid4(),
            reply=reply,
        )
        self.assertLess(len(payload), 4096)
        self.assertEqual(opened(payload)["reply"], reply)
        self.assertNotIn(reply["id"], payload.decode())


class _ReplyBase(_AppBase):
    """`self.user` has the phone; `self.user2` writes."""

    def setUp(self):
        super().setUp()
        self.client_app, self.tokens = self.sign_in()
        self.register(self.client_app)
        self.device = AppPushDevice.objects.get()
        self.chat = self.make_chat()
        self.phones = []
        self.live = []
        self.live_rows = []
        for target, name, value in (
            (webpush_dispatch, "send_app_push", lambda **kw: self.phones.append(kw)),
            (push_replies.realtime_push, "push_message", lambda m, e: self.live.append((m, e))),
            (push_replies.realtime_push, "push_activities", self.live_rows.append),
        ):
            patcher = mock.patch.object(target, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        pool = mock.patch.object(
            webpush_dispatch._app_executor, "submit", side_effect=lambda fn, **kw: fn(**kw)
        )
        pool.start()
        self.addCleanup(pool.stop)

    def make_chat(self, kind=ChannelKind.GM):
        chat = Channel.objects.create(kind=kind, team=self.team, title="Design")
        for user in (self.user, self.user2):
            ChannelMember.objects.create(channel=chat, user=user)
        return chat

    def write(self, text="Can we start at 3?", parent=None, by=None, chat=None):
        return chat_messages.send_message(
            by or self.user2,
            (chat or self.chat).id,
            body=[{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
            body_text=text,
            parent_id=parent.id if parent else None,
        )

    def notified(self, sent) -> dict:
        """What the phone reads from the notification of that message."""
        self.phones.clear()
        webpush_dispatch.dispatch_push_for_message(sent.message, [self.user.id])
        return opened(self.phones[0]["payload"])

    def answer(self, given, text="Yes, at 3."):
        return APIClient().post(REPLY, {"pass": given, "text": text}, format="json")


@override_settings(**CONFIGURED)
class ReplyTests(_ReplyBase):
    def test_an_answer_is_a_message_of_the_person_in_that_chat(self):
        words = self.notified(self.write())
        response = self.answer(words["reply"]["pass"], "Yes.\nSee https://example.com")
        self.assertEqual(response.status_code, 201, response.content)
        message = Message.objects.get(sender=self.user)
        self.assertEqual(message.channel_id, self.chat.id)
        self.assertIsNone(message.parent_id)
        self.assertEqual(message.body_text, "Yes.")
        self.assertEqual(len(message.body), 2)
        self.assertEqual(message.body[1]["content"][1]["href"], "https://example.com")
        self.assertEqual(message.correlation_id, words["reply"]["id"])
        self.assertEqual([event for _, event in self.live], ["created"])

    def test_an_answer_to_a_reply_goes_into_its_thread(self):
        first = self.write(by=self.user).message
        reply = self.write("In the thread", parent=first)
        (row,) = reply.activities
        webpush_dispatch.dispatch_push_for_activities([row])
        words = opened(self.phones[-1]["payload"])
        self.assertTrue(words["url"].endswith(f"/thread/{first.id}"))
        self.assertEqual(words["reply"]["chat"], str(self.chat.id))
        self.assertEqual(words["reply"]["thread"], str(first.id))
        self.assertEqual(self.answer(words["reply"]["pass"]).status_code, 201)
        mine = Message.objects.filter(sender=self.user).order_by("-seq").first()
        self.assertEqual(mine.thread_root_id, first.id)

    def test_the_same_answer_sent_again_is_one_message(self):
        given = self.notified(self.write())["reply"]["pass"]
        self.assertEqual(self.answer(given).status_code, 201)
        self.assertEqual(self.answer(given, "something else").status_code, 201)
        self.assertEqual(Message.objects.filter(sender=self.user).count(), 1)

    def test_the_apps_own_queue_with_the_same_id_makes_no_second_message(self):
        reply = self.notified(self.write())["reply"]
        self.assertEqual(self.answer(reply["pass"]).status_code, 201)
        again = self.client_app.post(
            f"/api/v3/channels/{self.chat.id}/messages/",
            {
                "body": [{"type": "paragraph", "content": []}],
                "body_text": "Yes, at 3.",
                "correlation_id": reply["id"],
            },
            format="json",
        )
        self.assertEqual(again.status_code, 201, again.content)
        self.assertEqual(Message.objects.filter(sender=self.user).count(), 1)

    def test_a_pass_ends_with_the_sign_out(self):
        given = self.notified(self.write())["reply"]["pass"]
        APIClient().post(END, {"renewal_token": self.tokens["renewal_token"]}, format="json")
        self.assertEqual(self.answer(given).status_code, 403)
        self.assertFalse(Message.objects.filter(sender=self.user).exists())

    def test_a_pass_ends_with_a_password_reset(self):
        given = self.notified(self.write())["reply"]["pass"]
        end_all_credentials(self.user, by="password_reset")
        self.assertEqual(self.answer(given).status_code, 403)

    def test_a_pass_ends_with_the_session_and_the_registration(self):
        given = self.notified(self.write())["reply"]["pass"]
        AppSession.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.answer(given).status_code, 403)
        AppSession.objects.update(expires_at=timezone.now() + timedelta(days=1))
        self.client_app.delete(PUSH)
        self.assertEqual(self.answer(given).status_code, 403)

    def test_a_pass_of_a_deleted_or_switched_off_account_ends(self):
        given = self.notified(self.write())["reply"]["pass"]
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertEqual(self.answer(given).status_code, 403)

    def test_a_pass_ends_after_a_week(self):
        sent = self.write()
        with mock.patch("time.time", return_value=timezone.now().timestamp() - 8 * 24 * 3600):
            given = push_replies.offer(self.device, sent.message)["pass"]
        self.assertEqual(self.answer(given).status_code, 403)

    def test_what_is_no_pass_of_ours_is_refused(self):
        other = signing.dumps(
            {"d": self.device.pk.hex, "m": self.write().message.pk.hex, "i": str(uuid.uuid4())},
            salt="something-else",
        )
        for given in (other, "abc", signing.dumps(["x"], salt=push_replies._SALT)):
            self.assertEqual(self.answer(given).status_code, 403, given)
        for given, text in ((None, "a"), (5, "a"), ("abc", None), ("abc", "  "), ("abc", ["a"])):
            self.assertEqual(self.answer(given, text).status_code, 400)
        self.assertEqual(
            APIClient().post(REPLY, json.dumps([1]), content_type="application/json").status_code,
            400,
        )
        self.assertFalse(Message.objects.filter(sender=self.user).exists())

    def test_an_answer_that_is_too_long_is_refused(self):
        given = self.notified(self.write())["reply"]["pass"]
        self.assertEqual(self.answer(given, "x" * 10_001).status_code, 400)

    def test_who_left_the_chat_writes_nothing_there(self):
        given = self.notified(self.write())["reply"]["pass"]
        ChannelMember.objects.filter(channel=self.chat, user=self.user).delete()
        self.assertEqual(self.answer(given).status_code, 404)
        self.assertFalse(Message.objects.filter(sender=self.user).exists())

    def test_an_archived_chat_offers_no_reply_and_takes_none(self):
        sent = self.write()
        given = self.notified(sent)["reply"]["pass"]
        Channel.objects.filter(pk=self.chat.pk).update(archived_at=timezone.now())
        self.assertGreaterEqual(self.answer(given).status_code, 400)
        self.assertFalse(Message.objects.filter(sender=self.user).exists())
        sent.message.channel.refresh_from_db()
        self.assertNotIn("reply", self.notified(sent))

    def test_only_what_a_person_wrote_in_a_chat_can_be_answered(self):
        message = self.write().message
        self.assertTrue(push_replies.can_answer(self.user, message, "chats"))
        for category in ("reactions", "task_comments", "mention_task", "message_reminder"):
            self.assertFalse(push_replies.can_answer(self.user, message, category))
        self.assertFalse(push_replies.can_answer(self.user, None, "chats"))
        message.task_id, message.metadata = 5, {"taskCommentId": 7}
        self.assertFalse(push_replies.can_answer(self.user, message, "mention_chat"))

    def test_an_assignment_has_no_reply(self):
        message = self.write().message
        webpush_dispatch._queue_push(
            recipient_id=self.user.id,
            category="mention_chat",
            title="Aoi assigned you a task",
            body="",
            url="/",
            tag="x",
            message=message,
        )
        self.assertNotIn("reply", opened(self.phones[-1]["payload"]))

    def test_a_reply_that_cannot_be_offered_does_not_cost_the_notification(self):
        sent = self.write()
        with mock.patch.object(push_replies, "can_answer", side_effect=RuntimeError):
            words = self.notified(sent)
        self.assertNotIn("reply", words)
        self.assertEqual(words["body"], "Can we start at 3?")

    def cursor(self, root=None):
        return ReadCursor.objects.filter(
            user=self.user, channel=self.chat, thread_root=root
        ).first()

    def test_answering_the_only_unread_message_reads_the_chat(self):
        sent = self.write()
        words = self.notified(sent)
        response = self.answer(words["reply"]["pass"])
        mine = Message.objects.get(sender=self.user)
        self.assertEqual(self.cursor().last_read_message_id, mine.id)
        self.assertIn("badge", response.json())

    def test_what_was_not_seen_stays_unread(self):
        self.write("earlier")
        given = self.notified(self.write())["reply"]["pass"]
        self.assertEqual(self.answer(given).status_code, 201)
        self.assertIsNone(self.cursor())

    def test_answering_in_a_thread_reads_the_thread_and_its_row(self):
        first = self.write(by=self.user).message
        reply = self.write("In the thread", parent=first)
        (row,) = reply.activities
        given = push_replies.offer(self.device, reply.message)["pass"]
        with mock.patch.object(push_replies.realtime_push, "push_activity_read") as told:
            self.assertEqual(self.answer(given).status_code, 201)
        self.assertTrue(Activity.objects.get(pk=row.pk).is_read)
        told.assert_called_once_with(self.user.id, [str(row.pk)], True)
        self.assertIsNotNone(self.cursor(first))
        self.assertIsNone(self.cursor())

    def test_a_read_mark_that_fails_does_not_say_it_was_not_sent(self):
        given = self.notified(self.write())["reply"]["pass"]
        with mock.patch.object(push_replies, "_read_until", side_effect=RuntimeError):
            self.assertEqual(self.answer(given).status_code, 201)


def paragraph(text):
    return [{"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}]}]


@override_settings(**CONFIGURED)
class CommentReplyTests(_ReplyBase):
    """An answer to a task comment, or to a mention in one (MIP-4049)."""

    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Site",
            code="SIT",
            owner=self.user2,
            project_system_user=self.user2,
        )
        for member in (self.user, self.user2):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=member)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="Pump", assignee=self.user
        )

    def comment(self, body=None, task=None, **more):
        """A comment the other person writes on the task, as their app sends it."""
        client = APIClient()
        client.force_authenticate(self.user2)
        self.phones.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(
                COMMENT,
                {
                    "task_id": (task or self.task).task_id,
                    "comment_body": body or paragraph("The pump leaks"),
                    **more,
                },
                format="json",
            )
        self.assertEqual(response.status_code, 201, response.content)

    def notified_of_comment(self, body=None) -> dict:
        self.comment(body)
        (sent,) = self.phones
        return opened(sent["payload"])

    def answer(self, given, text="I will look."):
        with self.captureOnCommitCallbacks(execute=True):
            return super().answer(given, text)

    def mine(self):
        return TaskComments.objects.filter(task=self.task, sender=self.user)

    def queued(self, reply_id, task=None, text="I will look."):
        """The same answer, sent by the app itself with its own sign-in."""
        return self.client_app.post(
            COMMENT,
            {
                "task_id": (task or self.task).task_id,
                "comment_body": paragraph(text),
                "correlation_id": reply_id,
            },
            format="json",
        )

    def test_a_comment_offers_a_reply_that_names_the_task(self):
        words = self.notified_of_comment()
        self.assertEqual(words["category"], "task_comments")
        self.assertEqual(sorted(words["commentReply"]), ["id", "pass", "task"])
        self.assertEqual(words["commentReply"]["task"], str(self.task.task_id))
        # An app from before reads `reply` only, and wants a chat in it.
        self.assertNotIn("reply", words)

    def test_a_mention_in_a_comment_offers_one_too(self):
        mention = {"type": "mention", "props": {"userId": str(self.user.id)}}
        words = self.notified_of_comment([{"type": "paragraph", "content": [mention]}])
        self.assertEqual(words["category"], "mention_chat")
        self.assertEqual(words["commentReply"]["task"], str(self.task.task_id))
        self.assertNotIn("reply", words)

    def test_an_answer_is_a_comment_of_the_person_on_the_task(self):
        words = self.notified_of_comment()
        response = self.answer(words["commentReply"]["pass"], "Yes.\nSee https://example.com")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertIn("badge", response.json())
        row = self.mine().get()
        self.assertEqual(len(row.comment_body), 2)
        self.assertEqual(row.comment_body[1]["content"][1]["href"], "https://example.com")
        # The project chat has its copy, and the task's history says who wrote it.
        copy = Message.objects.get(pk=task_comment_message_uuid(self.task.task_id, row.comment_id))
        self.assertEqual(copy.sender_id, self.user.id)
        history = TaskActivity.objects.filter(task=self.task, field_name="comment").latest("pk")
        self.assertEqual(history.actor_id, self.user.id)
        self.assertEqual(history.metadata.get("via"), {"kind": "app"})
        # Whoever wrote the first comment is told.
        self.assertTrue(Activity.objects.filter(recipient=self.user2, message=copy).exists())
        # A comment, not a chat message as well.
        self.assertEqual(
            Message.objects.filter(sender=self.user, is_thread_reply=True).get().pk, copy.pk
        )

    def test_answering_the_only_unread_comment_reads_it(self):
        words = self.notified_of_comment()
        row = Activity.objects.get(recipient=self.user)
        self.assertEqual(self.answer(words["commentReply"]["pass"]).status_code, 201)
        row.refresh_from_db()
        self.assertTrue(row.is_read)

    def test_the_same_answer_sent_again_is_one_comment(self):
        given = self.notified_of_comment()["commentReply"]["pass"]
        self.assertEqual(self.answer(given).status_code, 201)
        self.assertEqual(self.answer(given, "something else").status_code, 201)
        self.assertEqual(self.mine().count(), 1)

    def test_the_app_sending_it_again_gets_the_comment_the_notification_wrote(self):
        reply = self.notified_of_comment()["commentReply"]
        self.assertEqual(self.answer(reply["pass"]).status_code, 201)
        again = self.queued(reply["id"])
        self.assertEqual(again.status_code, 201, again.content)
        row = self.mine().get()
        self.assertEqual(again.json()["comment_id"], row.comment_id)
        self.assertEqual(again.json()["_v3_activities"], [])

    def test_the_notification_after_the_app_writes_nothing_more(self):
        reply = self.notified_of_comment()["commentReply"]
        self.assertEqual(self.queued(reply["id"]).status_code, 201)
        self.assertEqual(self.answer(reply["pass"]).status_code, 201)
        self.assertEqual(self.mine().count(), 1)

    def test_one_written_is_answered_again_after_the_person_lost_the_task(self):
        given = self.notified_of_comment()["commentReply"]["pass"]
        self.assertEqual(self.answer(given).status_code, 201)
        ProjectMembers.objects.filter(attendee=self.user).delete()
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=None)
        self.assertEqual(self.answer(given).status_code, 201)
        self.assertEqual(self.mine().count(), 1)

    def test_who_may_no_longer_see_the_task_writes_nothing(self):
        given = self.notified_of_comment()["commentReply"]["pass"]
        ProjectMembers.objects.filter(attendee=self.user).delete()
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=None)
        self.assertEqual(self.answer(given).status_code, 404)
        self.assertFalse(self.mine().exists())
        self.assertFalse(CreateCorrelation.objects.exists())

    def test_a_person_who_may_not_comment_gets_no_reply(self):
        self.comment()
        message = Message.objects.get(sender=self.user2, task_id=self.task.task_id, seq__gt=1)
        self.assertTrue(push_replies.can_answer(self.user, message, "task_comments"))
        self.assertTrue(push_replies.can_answer(self.user, message, "mention_chat"))
        self.assertFalse(push_replies.can_answer(self.user, message, "reactions"))
        ProjectMembers.objects.filter(attendee=self.user).delete()
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=None)
        self.assertFalse(push_replies.can_answer(self.user, message, "task_comments"))

    def test_a_project_shared_to_view_only_offers_no_reply_and_takes_none(self):
        given = self.notified_of_comment()["commentReply"]["pass"]
        message = Message.objects.filter(sender=self.user2, task_id=self.task.task_id).latest("seq")
        with mock.patch(
            "origin.services.share_roles.is_view_only_project", return_value=True
        ) as asked:
            self.assertEqual(self.answer(given).status_code, 403)
            self.assertFalse(push_replies.can_answer(self.user, message, "task_comments"))
        # Asked about this person: nobody is signed in on the request of an answer.
        self.assertEqual(asked.call_args.args[1], self.user.id)
        self.assertFalse(self.mine().exists())

    def test_an_archived_project_offers_no_reply_and_takes_none(self):
        given = self.notified_of_comment()["commentReply"]["pass"]
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        self.assertEqual(self.answer(given).status_code, 409)
        self.assertFalse(self.mine().exists())
        message = Message.objects.filter(sender=self.user2, task_id=self.task.task_id).latest("seq")
        self.assertFalse(push_replies.can_answer(self.user, message, "task_comments"))

    def test_a_deleted_task_takes_none(self):
        given = self.notified_of_comment()["commentReply"]["pass"]
        TaskMaster.objects.filter(pk=self.task.pk).update(is_deleted=True)
        self.assertEqual(self.answer(given).status_code, 404)
        self.assertFalse(self.mine().exists())

    def test_what_the_content_check_refuses_is_not_written(self):
        given = self.notified_of_comment()["commentReply"]["pass"]
        refusal = mock.Mock(payload={"error": "refused"})
        with mock.patch.object(push_replies, "check_text", return_value=refusal):
            self.assertEqual(self.answer(given).status_code, 422)
        self.assertFalse(self.mine().exists())

    def test_the_route_refuses_an_id_that_is_none_or_used_elsewhere(self):
        self.assertEqual(self.queued("nothing").status_code, 400)
        reply_id = str(uuid.uuid4())
        self.assertEqual(self.queued(reply_id).status_code, 201)
        other = TaskMaster.objects.create(
            team=self.team, project=self.project, title="Valve", assignee=self.user
        )
        self.assertEqual(self.queued(reply_id, task=other).status_code, 409)
        self.assertFalse(TaskComments.objects.filter(task=other).exists())

    def test_a_comment_deleted_since_is_not_written_again(self):
        reply_id = str(uuid.uuid4())
        self.assertEqual(self.queued(reply_id).status_code, 201)
        self.mine().update(is_deleted=True)
        again = self.queued(reply_id)
        self.assertEqual(again.status_code, 410, again.content)
        self.assertEqual(self.mine().count(), 1)

    def test_without_an_id_each_send_is_a_comment(self):
        for _ in range(2):
            self.comment()
        self.assertEqual(TaskComments.objects.filter(task=self.task).count(), 2)
        self.assertFalse(CreateCorrelation.objects.exists())
