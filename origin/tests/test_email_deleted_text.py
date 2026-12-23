"""A message or task comment that is deleted while its email waits is not emailed (MIP-3586).

A row written from an activity row is judged when it is sent (`email_send_access`): its message
must not be deleted. A plain message's row names no message, so the delete takes it from the
outbox (`message_tombstone.tombstone_message`).

Each test writes its rows through the real producers, deletes through the real routes and runs the
tick. `self.user` writes. From `Cards`: `self.member` and `self.user2` are on the team and not on
the project, `self.colleague` is on the project.
"""

from __future__ import annotations

from django.core import mail

from origin.models.chat.unified_models import Message
from origin.models.common.notification_models import EmailNotificationEvent
from origin.tests.test_email_send_read_rule import PENDING, SendBase
from origin.tests.test_nonmember_mention_card import COMMENT, COMMENT_TEXT, comment_body

TEXT = "the figures nobody should get"
KEPT = "the figures that stay"


class DeletedBase(SendBase):
    def delete(self, message, *, as_user=None):
        self.authenticate(as_user or self.user)
        res, _, _ = self.fan_out(lambda: self.client.delete(f"/api/v3/messages/{message.id}/"))
        self.assertEqual(res.status_code, 204, res.content)

    def said(self, channel, text=TEXT):
        return Message.objects.get(channel=channel, body_text=text)

    def mailed(self):
        return " ".join(f"{m.subject} {m.body} {m.alternatives}" for m in mail.outbox)


class ActivityRows(DeletedBase):
    def test_a_mention_in_a_deleted_message_is_not_sent(self):
        room = self.chat(self.member, self.user2)
        self.post(self.user, room, self.member, text=TEXT)
        self.delete(self.said(room))

        self.tick()

        self.assert_skipped(self.member)
        self.assertNotIn(TEXT, self.mailed())

    def test_a_deleted_thread_reply_is_not_sent(self):
        room = self.chat(self.member)
        self.post(self.member, room, text="a question")
        root = Message.objects.get(channel=room)
        self.clear_outbox()
        self.post(self.user, room, parent=root, text=TEXT)
        self.delete(self.said(room))

        self.tick()

        self.assert_skipped(self.member)

    def test_a_reaction_on_a_deleted_message_is_not_sent(self):
        room = self.chat(self.member)
        self.post(self.member, room, text=TEXT)
        self.clear_outbox()
        self.wants(self.member, "reactions")
        message = self.said(room)
        self.authenticate(self.user)
        res, _, _ = self.fan_out(
            lambda: self.client.post(
                f"/api/v3/messages/{message.id}/reactions/", {"emoji": "👍"}, format="json"
            )
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.delete(message, as_user=self.member)

        self.tick()

        self.assert_skipped(self.member)

    def comment_then_delete(self, mentioned):
        self.card(self.held)
        self.authenticate(self.user)
        res, _, emails = self.fan_out(
            lambda: self.client.post(
                COMMENT,
                {
                    "task_id": self.held.task_id,
                    "sender_id": str(self.user.id),
                    "comment_body": comment_body(mentioned),
                },
                format="json",
            )
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertIn(str(mentioned.id), emails)
        comment_id = res.json()["comment_id"]
        res, _, _ = self.fan_out(
            lambda: self.client.delete(
                f"{COMMENT}?task_id={self.held.task_id}&comment_id={comment_id}"
            )
        )
        self.assertEqual(res.status_code, 200, res.content)

    def test_a_deleted_task_comment_is_not_sent(self):
        self.comment_then_delete(self.colleague)

        self.tick()

        self.assert_skipped(self.colleague)
        self.assertNotIn(COMMENT_TEXT, self.mailed())

    def test_the_card_of_a_mention_in_a_deleted_comment_is_not_sent(self):
        """The minimal card of a person who cannot open the task quotes the comment."""
        self.comment_then_delete(self.member)

        self.tick()

        self.assert_skipped(self.member)
        self.assertNotIn(COMMENT_TEXT, self.mailed())

    def test_a_message_that_is_still_there_is_sent(self):
        room = self.chat(self.member)
        self.post(self.user, room, self.member, text=TEXT)
        self.post(self.user, room, self.member, text=KEPT)
        self.delete(self.said(room))

        self.tick()

        self.assertEqual(sorted(self.statuses(self.member)), [2, 3])
        self.assertIn(KEPT, self.mailed())
        self.assertNotIn(TEXT, self.mailed())


class PlainMessageRows(DeletedBase):
    def setUp(self):
        super().setUp()
        self.room = self.chat(self.member)
        self.wants(self.member, "chats")

    def bodies(self):
        rows = EmailNotificationEvent.objects.filter(user=self.member, status=PENDING)
        return sorted(rows.values_list("body", flat=True))

    def test_a_deleted_message_is_not_sent(self):
        self.post(self.user, self.room, text=TEXT)
        self.assertEqual(self.bodies(), [TEXT])
        self.delete(self.said(self.room))

        self.tick()

        self.assertEqual(self.bodies(), [])
        self.assertEqual(mail.outbox, [])

    def test_a_message_edited_and_then_deleted_is_not_sent(self):
        self.post(self.user, self.room, text=TEXT)
        message = self.said(self.room)
        self.authenticate(self.user)
        res, _, _ = self.fan_out(
            lambda: self.client.patch(
                f"/api/v3/messages/{message.id}/",
                {"body": comment_body(), "body_text": "reworded"},
                format="json",
            )
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.delete(message)

        self.tick()

        self.assertEqual(mail.outbox, [])

    def test_the_messages_that_are_still_there_are_sent(self):
        self.wants(self.user2, "chats")
        other = self.chat(self.member)
        self.post(self.user, self.room, text="earlier")
        self.post(self.user, self.room, text=TEXT)
        self.post(self.user, other, text="in another chat")
        self.post(self.user, self.room, text=KEPT)
        self.delete(self.said(self.room))

        self.assertEqual(self.bodies(), sorted(["earlier", "in another chat", KEPT]))
        self.tick()

        self.assert_sent(self.member, rows=3)
        self.assertNotIn(TEXT, self.mailed())

    def test_the_same_words_sent_again_are_still_sent(self):
        self.post(self.user, self.room, text=TEXT)
        first = self.said(self.room)
        self.post(self.user, self.room, text=TEXT)
        self.delete(first)

        self.assertEqual(self.bodies(), [TEXT])

    def test_another_persons_message_after_it_is_still_sent(self):
        room = self.chat(self.member, self.user2)
        self.post(self.user, room, text=TEXT)
        self.post(self.user2, room, text=KEPT)
        self.delete(self.said(room))

        self.assertEqual(self.bodies(), [KEPT])
