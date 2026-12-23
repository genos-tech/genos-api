"""The feed's delta re-serves a changed message on a task row (MIP-3587).

A row is served by its own `ts_created_at`, so a delta sends a cached row again when its message
was deleted (or, with `read_state=1`, changed at all) since `since`. That holds for the task rows
a holder keeps in a project chat they cannot open (`activity_minimal_card.TASK_ROW_Q`), and for
nothing else of that chat.

From `Cards`: `self.assignee` is not on the project and is the assignee of `self.held`;
`self.user` writes.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import Activity, Message
from origin.models.task.task_models import TaskMaster
from origin.tests.test_nonmember_mention_card import comment_body
from origin.tests.test_task_row_rule import Base
from origin.views.chat import activity_views_v3

COMMENT = "/api/v2/task/comment/"


class DeltaBase(Base):
    def setUp(self):
        super().setUp()
        self.since = (timezone.now() - timedelta(hours=1)).isoformat()

    def reply(self, card=None, text="the new figures"):
        data, _, _ = self.send(self.channel, parent=card or self.card(self.held), text=text)
        return Message.objects.get(id=data["id"])

    def cached(self, days=2):
        """Everything so far was written, and held by the client, before `since`."""
        then = timezone.now() - timedelta(days=days)
        Activity.objects.filter(ts_created_at__gt=then).update(ts_created_at=then)
        Message.objects.filter(ts_updated_at__gt=then).update(ts_updated_at=then)

    def delete(self, message):
        self.authenticate(self.user)
        res = self.client.delete(f"/api/v3/messages/{message.id}/")
        self.assertEqual(res.status_code, 204, res.content)

    def edit(self, message, text):
        self.authenticate(self.user)
        res, _, _ = self.fan_out(
            lambda: self.client.patch(
                f"/api/v3/messages/{message.id}/",
                {"body": comment_body(), "body_text": text},
                format="json",
            )
        )
        self.assertEqual(res.status_code, 200, res.content)

    def delta(self, user=None, **params):
        return self.feed(user or self.assignee, since=self.since, **params)


class AReplyUnderACard(DeltaBase):
    def test_nothing_is_sent_again_while_nothing_changed(self):
        self.reply()
        self.cached()

        self.assertEqual(self.delta()["activities"], [])
        self.assertEqual(self.delta(read_state="1")["activities"], [])

    def test_a_deleted_reply_is_sent_again_as_its_tombstone(self):
        message = self.reply()
        self.cached()
        self.delete(message)

        for params in ({}, {"read_state": "1"}):
            (row,) = self.delta(**params)["activities"]
            self.assertIsNotNone(row["message"]["deletedAt"])
            self.assertEqual(row["message"]["bodyText"], "")
            self.assertEqual(row["meta"]["taskUrl"], self.url)

    def test_an_edited_reply_is_sent_again_with_its_new_text(self):
        message = self.reply()
        self.cached()
        self.edit(message, "the corrected figures")

        (row,) = self.delta(read_state="1")["activities"]

        self.assertEqual(row["message"]["bodyText"], "the corrected figures")
        self.assertEqual(row["meta"]["taskUrl"], self.url)
        # As for any chat row, only a delete re-serves it without the flag.
        self.assertEqual(self.delta()["activities"], [])

    def test_another_row_of_that_chat_stays_a_tombstone(self):
        card = self.card(self.held)
        message = self.reply(card)
        plain = Message.objects.create(
            channel=self.channel, sender=self.user, seq=200, body=[], body_text="plain"
        )
        other = self.raw_row(self.channel, self.assignee, thread_root=plain, is_thread_reply=True)
        self.cached()
        self.delete(message)
        Message.objects.filter(pk=other.message_id).update(ts_updated_at=timezone.now())

        got = self.delta(read_state="1")

        kept = Activity.objects.get(recipient=self.assignee, message=message)
        self.assertEqual([a["id"] for a in got["activities"]], [str(kept.id)])
        self.assertEqual(got["tombstones"], [str(other.id)])

    def test_it_is_not_sent_again_once_they_cannot_open_the_task(self):
        message = self.reply()
        self.cached()
        self.delete(message)
        TaskMaster.objects.filter(task_id=self.held.task_id).update(assignee=self.user)

        got = self.delta(read_state="1")

        self.assertEqual(got["activities"], [])
        self.assertEqual(len(got["tombstones"]), 1)

    def test_a_later_page_of_the_delta_still_carries_it(self):
        card = self.card(self.held)
        old = self.reply(card)
        self.cached()
        self.reply(card, text="a later one")
        self.delete(old)

        with mock.patch.object(activity_views_v3, "_MAX_ROWS", 1):
            first = self.delta()
            second = self.delta(cursor=first["next_cursor"])

        (row,) = second["activities"]
        self.assertIsNotNone(row["message"]["deletedAt"])

    def test_the_queries_do_not_grow_with_the_rows(self):
        card = self.card(self.held)
        messages = [self.reply(card)]
        self.cached()
        self.delete(messages[0])
        with CaptureQueriesContext(connection) as one:
            self.assertEqual(len(self.delta()["activities"]), 1)

        messages = [self.reply(card), self.reply(card)]
        self.cached()
        for message in messages:
            self.delete(message)
        Message.objects.filter(deleted_at__isnull=False).update(ts_updated_at=timezone.now())

        with CaptureQueriesContext(connection) as three:
            self.assertEqual(len(self.delta()["activities"]), 3)

        self.assertEqual(len(three), len(one))


class ATaskComment(DeltaBase):
    def comment(self):
        self.card(self.held)
        self.authenticate(self.user)
        res, _, _ = self.fan_out(
            lambda: self.client.post(
                COMMENT,
                {
                    "task_id": self.held.task_id,
                    "sender_id": str(self.user.id),
                    "comment_body": comment_body(),
                },
                format="json",
            )
        )
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()["comment_id"]

    def test_a_deleted_comment_is_sent_again_as_its_tombstone(self):
        comment_id = self.comment()
        self.cached()
        self.authenticate(self.user)
        res, _, _ = self.fan_out(
            lambda: self.client.delete(
                f"{COMMENT}?task_id={self.held.task_id}&comment_id={comment_id}"
            )
        )
        self.assertEqual(res.status_code, 200, res.content)

        (row,) = self.delta()["activities"]

        self.assertIsNotNone(row["message"]["deletedAt"])
        self.assertEqual(row["message"]["bodyText"], "")
        self.assertEqual(row["meta"]["taskUrl"], self.url)
