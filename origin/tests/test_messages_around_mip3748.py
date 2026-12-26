"""The messages around one message of a chat, by its id or its number (MIP-3748).

`GET /api/v3/channels/{id}/messages/around/?message_id=|seq=&before=&after=`.
"""

import uuid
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
    MessageMention,
    MessageReaction,
)
from origin.models.common.content_report_models import UserBlock
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster

from .test_base import User
from .test_message_retention import RetentionTestBase
from .test_quota_monthly import TEST_QUOTAS, _search_engine_with_quotas


class AroundBase(RetentionTestBase):
    def around(self, message=None, *, channel=None, **params):
        if message is not None:
            params["message_id"] = str(message.id)
        return self.client.get(
            f"/api/v3/channels/{(channel or self.channel).id}/messages/around/", params
        )

    def texts(self, res):
        self.assertEqual(res.status_code, 200, res.content[:300])
        return [m["bodyText"] for m in res.data["messages"]]

    def ten(self):
        return [self.make_message(str(i)) for i in range(10)]

    def other_chat(self, people):
        chat = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Other", owner=people[0]
        )
        for person in people:
            ChannelMember.objects.create(channel=chat, user=person)
        return chat

    def say_in(self, chat, text, *, sender=None, **more):
        seq = Message.all_rows.filter(channel=chat).count() + 1
        return Message.objects.create(
            channel=chat,
            sender=sender or self.user,
            seq=seq,
            body=[],
            body_text=text,
            **more,
        )


class AroundTests(AroundBase):
    def test_the_message_with_those_around_it_oldest_first(self):
        messages = self.ten()
        res = self.around(messages[5], before=2, after=3)
        self.assertEqual(self.texts(res), ["3", "4", "5", "6", "7", "8"])
        self.assertEqual(res.data["messageId"], str(messages[5].id))
        self.assertTrue(res.data["hasOlder"])
        self.assertTrue(res.data["hasNewer"])

    def test_has_older_and_newer_end_at_the_ends(self):
        messages = self.ten()
        res = self.around(messages[2], before=2, after=7)
        self.assertEqual(len(self.texts(res)), 10)
        self.assertFalse(res.data["hasOlder"])
        self.assertFalse(res.data["hasNewer"])

    def test_by_number(self):
        messages = self.ten()
        res = self.around(seq=messages[4].seq, before=1, after=1)
        self.assertEqual(self.texts(res), ["3", "4", "5"])
        self.assertEqual(res.data["messageId"], str(messages[4].id))

    def test_a_number_is_one_of_this_chat(self):
        self.ten()
        other = self.other_chat([self.user])
        theirs = self.say_in(other, "in the other chat")
        res = self.around(seq=theirs.seq, before=0, after=0)
        self.assertEqual(self.texts(res), ["0"])
        self.assertEqual(self.around(theirs).status_code, 404)

    def test_a_project_chats_card_by_its_tasks_number(self):
        project = ProjectMaster.objects.create(team=self.team, project_name="P", code="PRJ")
        ProjectMembers.objects.create(project=project, attendee=self.user)
        chat = Channel.objects.get(project=project, kind=ChannelKind.PM)
        ChannelMember.objects.update_or_create(
            channel=chat, user=self.user, defaults={"is_deleted": False}
        )
        task = TaskMaster.objects.create(team=self.team, project=project, title="t")
        self.say_in(chat, "before")
        card = self.say_in(chat, "card", task=task)
        self.say_in(chat, "comment copy", task=task, is_thread_reply=True, thread_root=card)
        res = self.around(channel=chat, task_id=task.task_id, before=1, after=1)
        self.assertEqual(self.texts(res), ["before", "card"])
        self.assertEqual(res.data["messageId"], str(card.id))
        # Another chat has no card of this task, and a task of nothing has none anywhere.
        self.assertEqual(self.around(task_id=task.task_id).status_code, 404)
        self.assertEqual(self.around(channel=chat, task_id=task.task_id + 1).status_code, 404)
        self.authenticate(self.user2)
        self.assertEqual(self.around(channel=chat, task_id=task.task_id).status_code, 404)

    def test_nothing_on_a_side_when_none_is_asked_for(self):
        messages = self.ten()
        res = self.around(messages[5], before=0, after=2)
        self.assertEqual(self.texts(res), ["5", "6", "7"])
        self.assertTrue(res.data["hasOlder"])
        res = self.around(messages[5], before=0, after=0)
        self.assertEqual(self.texts(res), ["5"])
        self.assertTrue(res.data["hasNewer"])

    def test_messages_of_one_time_are_neither_lost_nor_twice(self):
        messages = self.ten()
        Message.objects.filter(channel=self.channel).update(ts_sent_at=timezone.now())
        middle = sorted(messages, key=lambda m: m.id)[5]
        res = self.around(middle, before=250, after=250)
        self.assertEqual(sorted(self.texts(res)), [str(i) for i in range(10)])

    def test_the_older_route_continues_from_the_first_one(self):
        messages = self.ten()
        first = self.around(messages[7], before=2, after=0).data["messages"][0]
        res = self.client.get(
            f"/api/v3/channels/{self.channel.id}/messages/older/", {"before": first["id"]}
        )
        self.assertEqual([m["bodyText"] for m in res.data["messages"]], ["0", "1", "2", "3", "4"])

    def test_deleted_messages_are_left_out_and_cannot_be_named(self):
        messages = self.ten()
        Message.objects.filter(pk=messages[4].pk).update(deleted_at=timezone.now())
        res = self.around(messages[5], before=2, after=1)
        self.assertEqual(self.texts(res), ["2", "3", "5", "6"])
        self.assertEqual(self.around(messages[4]).status_code, 404)
        self.assertEqual(self.around(seq=messages[4].seq).status_code, 404)

    def test_replies_are_in_it_only_when_also_sent_to_the_chat(self):
        root = self.make_message("root")
        hidden = self.make_message("only in the thread", thread_root=root)
        shown = self.make_message("also in the chat", thread_root=root)
        Message.objects.filter(pk=shown.pk).update(also_in_channel=True)
        self.make_message("after")
        res = self.around(root)
        self.assertEqual(self.texts(res), ["root", "also in the chat", "after"])
        self.assertEqual(self.texts(self.around(shown, before=1, after=0))[-1], "also in the chat")
        self.assertEqual(self.around(hidden).status_code, 404)
        self.assertEqual(self.around(seq=hidden.seq).status_code, 404)

    def test_in_a_thread(self):
        root = self.make_message("root")
        replies = [self.make_message(f"r{i}", thread_root=root) for i in range(5)]
        other_root = self.make_message("other root")
        elsewhere = self.make_message("elsewhere", thread_root=other_root)
        res = self.around(seq=replies[2].seq, thread_root_id=str(root.id), before=1, after=1)
        self.assertEqual(self.texts(res), ["r1", "r2", "r3"])
        self.assertTrue(res.data["hasOlder"] and res.data["hasNewer"])
        for wrong in (root, other_root, elsewhere):
            self.assertEqual(self.around(wrong, thread_root_id=str(root.id)).status_code, 404)

    def test_bad_requests(self):
        message = self.make_message("one")
        for params in (
            {},
            {"message_id": str(message.id), "seq": "1"},
            {"seq": "1", "task_id": "1"},
            {"task_id": "PRJ-1"},
            {"message_id": "nope"},
            {"seq": "one"},
            {"seq": "1.5"},
            {"seq": "1", "before": "-1"},
            {"seq": "1", "after": "many"},
            {"seq": "1", "thread_root_id": "nope"},
        ):
            self.assertEqual(self.around(**params).status_code, 400, params)
        for seq in ("0", "-3", "999", str(10**30)):
            self.assertEqual(self.around(seq=seq).status_code, 404, seq)

    def test_the_sides_are_capped(self):
        messages = [self.make_message(str(i)) for i in range(8)]
        with mock.patch("origin.views.chat.message_views.MAX_AROUND_SIDE", 2):
            res = self.around(messages[4], before=1000, after=1000)
        self.assertEqual(self.texts(res), ["2", "3", "4", "5", "6"])


class AroundAccessTests(AroundBase):
    def setUp(self):
        super().setUp()
        self.secret = self.make_message("secret")
        self.stranger = User.objects.create_user(
            username="stranger", email="stranger@example.com", password="pw-123456"
        )

    def test_a_person_outside_the_chat_gets_the_answer_of_a_chat_that_does_not_exist(self):
        self.authenticate(self.stranger)
        outside = [self.around(self.secret), self.around(seq=self.secret.seq)]
        nothing = self.client.get(f"/api/v3/channels/{uuid.uuid4()}/messages/around/", {"seq": "1"})
        for res in outside:
            self.assertEqual(res.status_code, 404)
            self.assertEqual(res.content, nothing.content)

    def test_signed_out(self):
        self.unauthenticate()
        self.assertEqual(self.around(self.secret).status_code, 401)

    def test_a_person_who_left_and_a_deleted_chat(self):
        ChannelMember.objects.filter(channel=self.channel, user=self.user).update(is_deleted=True)
        self.assertEqual(self.around(self.secret).status_code, 404)
        ChannelMember.objects.filter(channel=self.channel, user=self.user).update(is_deleted=False)
        Channel.objects.filter(pk=self.channel.pk).update(is_deleted=True)
        self.assertEqual(self.around(self.secret).status_code, 404)

    def test_a_message_kept_for_its_sender_is_only_theirs(self):
        kept = self.make_message("kept")
        Message.all_rows.filter(pk=kept.pk).update(withheld=True)
        self.assertEqual(self.texts(self.around(kept)), ["secret", "kept"])
        self.authenticate(self.user2)
        self.assertEqual(self.around(kept).status_code, 404)
        self.assertEqual(self.around(seq=kept.seq).status_code, 404)
        self.assertEqual(self.texts(self.around(self.secret)), ["secret"])

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_a_blocked_persons_message_is_marked(self):
        chat = self.other_chat([self.user, self.user2])
        theirs = self.say_in(chat, "theirs", sender=self.user2)
        self.say_in(chat, "mine")
        UserBlock.objects.create(blocker=self.user, blocked=self.user2)
        res = self.around(theirs, channel=chat)
        self.assertEqual([m.get("fromBlocked") for m in res.data["messages"]], [True, None])


@override_settings(SEARCH_ENGINE=_search_engine_with_quotas(TEST_QUOTAS))
class AroundHistoryWindowTests(AroundBase):
    def test_messages_before_the_window_are_not_shown_or_named(self):
        old = self.make_message("old", days_ago=120)
        first = self.make_message("first", days_ago=10)
        self.make_message("new")
        res = self.around(first)
        self.assertEqual(self.texts(res), ["first", "new"])
        self.assertFalse(res.data["hasOlder"])
        self.assertEqual(self.around(old).status_code, 404)
        self.assertEqual(self.around(seq=old.seq).status_code, 404)


class AroundQueryTests(AroundBase):
    def fill(self, count, start=0):
        for i in range(start, start + count):
            message = self.make_message(str(i))
            if i % 3 == 0:
                MessageReaction.objects.create(message=message, user=self.user2, emoji="+1")
                MessageMention.objects.create(message=message, mentioned_user=self.user2)
                MessageAttachment.objects.create(
                    message=message,
                    uploader=self.user,
                    file=f"chat/{i}.txt",
                    original_name=f"{i}.txt",
                    mime="text/plain",
                    size_bytes=1,
                )

    def queries(self, seq, side):
        with CaptureQueriesContext(connection) as ctx:
            res = self.around(seq=seq, before=side, after=side)
        self.assertEqual(res.status_code, 200)
        return len(ctx), len(res.data["messages"])

    def test_a_fixed_number_of_queries_on_a_large_chat(self):
        self.fill(12)
        # The first call also fills caches, such as the plan's.
        self.queries(seq=6, side=3)
        few, shown_few = self.queries(seq=6, side=3)
        self.fill(588, start=12)
        many, shown_many = self.queries(seq=300, side=250)
        self.assertEqual((shown_few, shown_many), (7, 501))
        self.assertEqual(many, few)
