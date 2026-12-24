"""While A blocks B, nothing B does tells A anything, and B cannot see that (MIP-3628)."""

from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from origin.models.chat.unified_models import Activity, ActivityType, ChannelKind, Message
from origin.models.common.inbox_models import InboxItems
from origin.models.common.notification_models import EmailNotificationEvent
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.search_engine.agent.tools.base import ToolContext
from origin.search_engine.agent.tools.list_my_inbox import LIST_MY_INBOX
from origin.search_engine.agent.tools.list_my_mentions import LIST_MY_MENTIONS
from origin.services import block_effects, email_enqueue, unread_digest, user_blocks, v3_activity
from origin.services.comments_for_me import build_comments_for_me
from origin.services.email_send_access import unopenable_row_ids
from origin.services.request_notices import tell_approved
from origin.services.unread_badge import unread_badge_total
from origin.tests.block_support import BlockTestCase, said

ACTIVITIES = "/api/v3/activities/"
INBOX = "/api/v2/inbox/"


def mention(*users) -> list:
    return [
        {
            "type": "paragraph",
            "content": [
                {"type": "mention", "props": {"userId": str(u.id), "userName": u.username}}
                for u in users
            ],
        }
    ]


def names(callbacks) -> list:
    return [c.__qualname__.split(".")[0] for c in callbacks]


class SendTests(BlockTestCase):
    def setUp(self):
        super().setUp()
        self.room = self.group()
        self.url = f"/api/v3/channels/{self.room.id}/messages/"

    def send(self, client=None, **body):
        client = client or self.client_of(self.bob)
        return client.post(self.url, {"body": said("hi"), "body_text": "hi", **body}, format="json")

    def told(self, *kinds):
        rows = Activity.objects.filter(actor=self.bob)
        if kinds:
            rows = rows.filter(activity_type__in=kinds)
        return {row.recipient.username for row in rows}

    def test_a_message_tells_everyone_but_the_person_who_blocked(self):
        self.block()
        with patch("origin.services.webpush_dispatch.schedule_push_for_message") as push:
            self.assertEqual(self.send().status_code, 201)
        self.assertEqual(self.told(), {"cleo"})
        self.assertEqual(push.call_args.args[1], [str(self.cleo.id)])

    def test_a_mention_a_reply_and_a_reaction_tell_nothing(self):
        mine = Message.objects.create(
            channel=self.room, sender=self.anna, seq=1, body=said("mine"), body_text="mine"
        )
        self.block()
        self.send(body=mention(self.anna, self.cleo))
        self.assertEqual(self.told(ActivityType.MENTION), {"cleo"})
        self.send(parent_id=str(mine.id))
        self.assertEqual(self.told(ActivityType.THREAD_REPLY), set())
        reacted = self.client_of(self.bob).post(
            f"/api/v3/messages/{mine.id}/reactions/", {"emoji": "👍"}, format="json"
        )
        self.assertEqual(reacted.status_code, 201)
        self.assertEqual(self.told(ActivityType.REACTION), set())

    def test_the_sender_is_answered_the_same(self):
        mine = Message.objects.create(
            channel=self.room, sender=self.anna, seq=1, body=said("mine"), body_text="mine"
        )
        for body in ({}, {"body": mention(self.anna)}, {"parent_id": str(mine.id)}):
            with self.subTest(body=body):
                before, during = self.assert_same_answer(lambda: self.send(**body))
                self.assertNotIn(str(self.anna.id), str(during.json().get("_v3_activities")))
                self.unblock()

    def test_reacting_is_answered_the_same(self):
        mine = Message.objects.create(
            channel=self.room, sender=self.anna, seq=1, body=said("mine"), body_text="mine"
        )

        def react():
            mine.reactions.all().delete()
            return self.client_of(self.bob).post(
                f"/api/v3/messages/{mine.id}/reactions/", {"emoji": "👍"}, format="json"
            )

        before, _ = self.assert_same_answer(react)
        self.assertEqual(before.json()["_v3_activities"], [])

    def test_the_rows_are_handed_to_sockets_only(self):
        signed = self.send(self.client_of(self.bob, sockets=True)).json()["_v3_activities"]
        self.assertEqual(
            {row["recipientUserId"] for row in signed}, {str(self.anna.id), str(self.cleo.id)}
        )
        with patch("origin.services.realtime_push.push_activities") as pushed:
            self.assertEqual(self.send().json()["_v3_activities"], [])
        self.assertEqual(len(pushed.call_args.args[0]), 2)

    def test_a_signature_of_another_token_or_time_is_not_sockets(self):
        for wrong in (
            {"HTTP_AUTHORIZATION": "Bearer other"},
            {"HTTP_X_GENOS_TIMESTAMP": "1"},
            {"HTTP_X_GENOS_TIMESTAMP": "²"},
            {"HTTP_X_GENOS_SIGNATURE": "sha256=é"},
        ):
            with self.subTest(wrong=wrong):
                client = self.client_of(self.bob, sockets=True)
                client._credentials.update(wrong)
                self.assertEqual(self.send(client).json()["_v3_activities"], [])

    def test_unblocking_brings_new_messages_back(self):
        self.block()
        self.send()
        self.unblock()
        self.send()
        self.assertEqual(Activity.objects.filter(actor=self.bob, recipient=self.anna).count(), 1)

    @override_settings(REPORT_AND_BLOCK_ENABLED=False)
    def test_with_the_switch_off_a_block_does_nothing(self):
        self.block()
        rows = self.send().json()["_v3_activities"]
        self.assertEqual(
            {row["recipientUserId"] for row in rows}, {str(self.anna.id), str(self.cleo.id)}
        )


class ProducerTests(BlockTestCase):
    """The producers with no chat message behind them."""

    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="P", owner=self.owner
        )
        for user in (self.owner, self.anna, self.bob, self.cleo):
            ProjectMembers.objects.get_or_create(
                team=self.team, project=self.project, attendee=user
            )
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="T",
            assignee=self.anna,
            reporter=self.cleo,
        )
        self.block()

    def recipients(self, rows):
        return {row.recipient.username for row in rows}

    def test_a_mention_in_a_task_or_a_note(self):
        rows = v3_activity.create_surface_mention_activities(
            team_id=self.team.team_id,
            actor=self.bob,
            surface_type=v3_activity.SURFACE_TASK_BODY,
            entity_key=f"task:{self.task.task_id}",
            newly_mentioned_user_ids=[self.anna.id, self.cleo.id],
            meta={"taskId": self.task.task_id},
        )
        self.assertEqual(self.recipients(rows), {"cleo"})

    def test_a_comment_on_a_task_body_and_a_closed_task(self):
        rows = v3_activity.create_surface_comment_activities(
            team_id=self.team.team_id,
            actor=self.bob,
            surface_type=v3_activity.SURFACE_TASK_BODY,
            entity_key="comment-participant:1",
            meta={"taskId": self.task.task_id},
        )
        self.assertEqual(self.recipients(rows), {"cleo"})
        rows = v3_activity.create_task_closed_activities(
            task=self.task,
            actor=self.bob,
            closing_activity_id=1,
            recipient_ids=[self.anna.id, self.cleo.id],
        )
        self.assertEqual(self.recipients(rows), {"cleo"})

    def test_a_task_comment(self):
        response = self.client_of(self.bob).post(
            "/api/v2/task/comment/",
            {"task_id": self.task.task_id, "comment_body": mention(self.anna, self.cleo)},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(response.json()["_v3_activities"], [])
        self.assertEqual(
            self.recipients(Activity.objects.filter(actor=self.bob).select_related("recipient")),
            {"cleo"},
        )

    def test_waiting_comments_leave_out_the_blocked_person(self):
        for number, sender in enumerate((self.bob, self.cleo), start=1):
            TaskComments.objects.create(
                task=self.task, sender=sender, comment_id=number, comment_body=said("?")
            )
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.anna.id))
        text = str(build_comments_for_me(ctx))
        self.assertIn("cleo", text)
        self.assertNotIn(str(self.bob.id), text)
        self.assertNotIn("bob", text)


class FeedTests(BlockTestCase):
    """Rows from before the block: left out while it lasts, back after it."""

    def setUp(self):
        super().setUp()
        self.room = self.group()
        for number, sender in enumerate((self.bob, self.cleo), start=1):
            message = Message.objects.create(
                channel=self.room, sender=sender, seq=number, body=said("x"), body_text="x"
            )
            Activity.objects.create(
                team=self.team,
                recipient=self.anna,
                actor=sender,
                activity_type=ActivityType.MESSAGE,
                channel=self.room,
                message=message,
            )

    def feed(self, **query):
        return (
            self.client_of(self.anna)
            .get(ACTIVITIES, {"team_id": self.team.team_id, **query})
            .json()
        )

    def test_the_feed(self):
        self.assertEqual(len(self.feed()["activities"]), 2)
        self.block()
        bobs = str(Activity.objects.get(actor=self.bob).id)
        answer = self.feed(read_state="1")
        self.assertEqual([a["actor"]["userName"] for a in answer["activities"]], ["cleo"])
        self.assertNotIn(bobs, answer["ids"])
        self.assertIn(bobs, answer["tombstones"])
        self.unblock()
        answer = self.feed(read_state="1")
        self.assertIn(bobs, answer["ids"])
        self.assertNotIn(bobs, answer["tombstones"])

    def test_marking_all_read_leaves_the_hidden_row_unread(self):
        self.block()
        self.client_of(self.anna).put("/api/v3/activities/read-all/", {}, format="json")
        unread = Activity.objects.filter(recipient=self.anna, is_read=False)
        self.assertEqual([a.actor_id for a in unread], [self.bob.id])

    def test_the_unread_digest(self):
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.anna.id))
        self.assertEqual(unread_digest.build_unread(ctx)["stats"]["unread"], 2)
        self.block()
        self.assertEqual(unread_digest.build_unread(ctx)["stats"]["unread"], 1)

    def test_the_unread_numbers(self):
        def unread():
            rows = (
                self.client_of(self.anna)
                .get("/api/v3/channels/", {"team_id": self.team.team_id})
                .json()["channels"]
            )
            return [row["unreadCount"] for row in rows if row["id"] == str(self.room.id)]

        self.assertEqual(unread(), [2])
        self.block()
        self.assertEqual(unread(), [1])
        self.assertEqual(unread_badge_total(self.anna.id, self.team.team_id), 1)
        self.block(blocked=self.cleo)
        self.assertEqual(unread(), [0])
        self.assertEqual(unread_badge_total(self.anna.id, self.team.team_id), 0)

    def test_a_message_of_a_deleted_account_still_counts(self):
        Message.objects.create(channel=self.room, sender=None, seq=3, body=said("y"))
        self.block()
        rows = (
            self.client_of(self.anna)
            .get("/api/v3/channels/", {"team_id": self.team.team_id})
            .json()["channels"]
        )
        self.assertEqual([r["unreadCount"] for r in rows if r["id"] == str(self.room.id)], [2])

    def test_mentions_the_assistant_lists(self):
        for sender in (self.bob, self.cleo):
            message = Message.objects.create(
                channel=self.room, sender=sender, seq=10 + sender.id.int % 1000, body=said("m")
            )
            message.mentions.create(mentioned_user=self.anna)
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.anna.id))
        self.block()
        found = LIST_MY_MENTIONS.run({}, ctx)["mentions"]
        self.assertEqual([m["sender_username"] for m in found], ["cleo"])


class InboxTests(BlockTestCase):
    def notice(self, sender, *, sockets=False):
        return self.client_of(sender, sockets=sockets).post(
            INBOX,
            {
                "team_id": self.team.team_id,
                "receiver_id": str(self.anna.id),
                "item_body": said("added you"),
                "item_type": 0,
            },
            format="json",
        )

    def inbox(self):
        items = self.client_of(self.anna).get(INBOX, {"team_id": self.team.team_id}).json()
        return [i["senderId"] for i in items["data"]["items"]]

    def test_a_notice_is_stored_quietly_and_shown_after_unblocking(self):
        self.block()
        with self.captureOnCommitCallbacks() as callbacks:
            self.assertEqual(self.notice(self.bob).status_code, 201)
        # The row's own save asks the receiver's app to sync, which finds nothing new.
        self.assertEqual(names(callbacks), ["push_inbox_changed"])
        self.assertEqual(self.inbox(), [])
        self.assertEqual(unread_badge_total(self.anna.id, self.team.team_id), 0)
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.anna.id))
        self.assertEqual(LIST_MY_INBOX.run({}, ctx)["items"], [])
        self.unblock()
        self.assertEqual(self.inbox(), [str(self.bob.id)])

    def test_a_synced_device_drops_and_gets_back_a_notice(self):
        self.notice(self.bob)
        self.notice(self.cleo)

        def sync(change):
            since = timezone.now().isoformat()
            with self.captureOnCommitCallbacks() as callbacks:
                change()
            query = {"team_id": self.team.team_id, "since": since}
            items = self.client_of(self.anna).get(INBOX, query).json()["data"]["items"]
            return [(i["senderId"], i["isDeleted"], bool(i["itemBody"])) for i in items], names(
                callbacks
            )

        bob = str(self.bob.id)
        gone, told = sync(lambda: user_blocks.block(self.anna, self.bob.id))
        self.assertEqual(gone, [(bob, True, False)])
        self.assertIn("push_inbox_changed", told)
        self.assertEqual(sync(lambda: user_blocks.block(self.anna, self.bob.id)), ([], []))
        back, _ = sync(lambda: user_blocks.unblock(self.anna, self.bob.id))
        self.assertEqual(back, [(bob, False, True)])

    def test_marking_all_read_leaves_the_hidden_notice_unread(self):
        self.notice(self.bob)
        self.notice(self.cleo)
        self.block()
        up_to = InboxItems.objects.latest("item_id").item_id
        self.client_of(self.anna).post(
            f"{INBOX}mark-read/",
            {"team_id": self.team.team_id, "scope": "activities", "up_to_item_id": up_to},
            format="json",
        )
        unread = InboxItems.objects.filter(is_read=False)
        self.assertEqual([i.sender_id for i in unread], [self.bob.id])

    def test_a_claim_on_the_readers_team_is_announced(self):
        self.block()
        self.assertFalse(block_effects.inbox_item_is_quiet(self.request_from(self.bob, 5)))

    def test_the_sender_is_answered_the_same(self):
        def call():
            InboxItems.objects.all().delete()
            first, second = self.notice(self.bob), self.notice(self.bob)
            self.assertTrue(second.json()["alreadyExist"])
            return first

        before, during = self.assert_same_answer(call)
        self.assertNotIn(block_effects.QUIET_KEY, during.json())

    def test_sockets_is_told_to_leave_the_live_card_out(self):
        self.assertNotIn(block_effects.QUIET_KEY, self.notice(self.bob, sockets=True).json())
        self.block()
        self.assertIs(self.notice(self.bob, sockets=True).json()[block_effects.QUIET_KEY], True)

    def test_a_notice_of_the_team_owner_arrives(self):
        self.block(blocked=self.owner)
        with self.captureOnCommitCallbacks() as callbacks:
            self.notice(self.owner)
        self.assertIn("schedule_push_for_inbox_item", names(callbacks))
        self.assertEqual(self.inbox(), [str(self.owner.id)])

    def request_from(self, sender, item_type=2, receiver=None):
        return InboxItems.objects.create(
            team=self.team,
            sender=sender,
            receiver=receiver or self.anna,
            item_type=item_type,
            item_body=said("wants to join"),
        )

    def test_a_request_stays_in_the_inbox_without_a_push(self):
        self.block()
        item = self.request_from(self.bob)
        self.assertEqual(self.inbox(), [str(self.bob.id)])
        self.assertTrue(block_effects.inbox_item_is_quiet(item))
        self.assertFalse(block_effects.inbox_item_is_quiet(self.request_from(self.cleo)))
        self.assertFalse(block_effects.inbox_item_is_quiet(self.request_from(self.bob, 7)))
        self.assertFalse(block_effects.inbox_item_is_quiet(self.request_from(self.bob, 9)))

    def test_the_answer_to_ones_own_request_arrives(self):
        self.block()
        with self.captureOnCommitCallbacks() as callbacks:
            tell_approved(self.request_from(self.anna, receiver=self.bob), self.bob, "P")
        self.assertIn("schedule_push_for_inbox_item", names(callbacks))
        self.assertEqual(self.inbox(), [str(self.bob.id)])
        answer = self.client_of(self.anna).get(INBOX, {"team_id": self.team.team_id})
        self.assertNotIn(block_effects.ANSWER_KEY, answer.content.decode())

    def test_a_client_cannot_claim_to_be_such_an_answer(self):
        self.block()
        self.client_of(self.bob).post(
            INBOX,
            {
                "team_id": self.team.team_id,
                "receiver_id": str(self.anna.id),
                "item_body": said("added you"),
                "item_type": 0,
                "item_optionals": {block_effects.ANSWER_KEY: True},
            },
            format="json",
        )
        self.assertEqual(self.inbox(), [])


class WaitingEmailTests(BlockTestCase):
    """An email that waits in the outbox when the block is made is not sent."""

    def outbox(self, **fields):
        return EmailNotificationEvent.objects.create(
            user=self.anna, title="t", url="/workspace", **fields
        )

    def test_a_plain_message(self):
        room = self.chat(ChannelKind.DM, self.anna, self.bob, title="")
        for sender in (self.bob, self.anna):
            message = Message.objects.create(
                channel=room, sender=sender, seq=1 + (sender == self.anna), body=said("x")
            )
            self.outbox(
                id=email_enqueue._message_row_id(message.id, self.anna.id), category="chats"
            )
        user_blocks.block(self.anna, self.bob.id)
        self.assertEqual(EmailNotificationEvent.objects.count(), 1)

    def test_rows_of_the_feed_and_the_inbox(self):
        activity = Activity.objects.create(
            team=self.team, recipient=self.anna, actor=self.bob, activity_type=ActivityType.MENTION
        )
        item = InboxItems.objects.create(
            team=self.team, sender=self.bob, receiver=self.anna, item_type=0, item_body=[]
        )
        rows = [
            self.outbox(category="mention", activity=activity),
            self.outbox(category="inbox", inbox_item=item),
        ]
        self.block()
        self.assertEqual(unopenable_row_ids(self.anna.id, rows), {row.id for row in rows})
        self.unblock()
        self.assertNotIn(rows[1].id, unopenable_row_ids(self.anna.id, rows))


class CostTests(BlockTestCase):
    def setUp(self):
        super().setUp()
        self.room = self.group()
        for number in range(1, 6):
            Message.objects.create(
                channel=self.room, sender=self.bob, seq=number, body=said("x"), body_text="x"
            )

    def queries(self, call):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        call()  # warm caches
        with CaptureQueriesContext(
            connection,
        ) as seen:
            call()
        return len(seen), sum("user_block" in q["sql"] for q in seen.captured_queries)

    def test_what_each_route_asks(self):
        anna, bob = self.client_of(self.anna), self.client_of(self.bob, sockets=True)
        since = (timezone.now() - timedelta(days=1)).isoformat()
        calls = {
            "feed": lambda: anna.get(ACTIVITIES, {"team_id": self.team.team_id, "since": since}),
            "chat list": lambda: anna.get("/api/v3/channels/", {"team_id": self.team.team_id}),
            "inbox": lambda: anna.get(INBOX, {"team_id": self.team.team_id}),
            "send": lambda: bob.post(
                f"/api/v3/channels/{self.room.id}/messages/",
                {"body": said("hi"), "body_text": "hi"},
                format="json",
            ),
        }
        extra = {"feed": 1, "chat list": 1, "inbox": 1, "send": 2}
        for name, call in calls.items():
            with self.subTest(name):
                with override_settings(REPORT_AND_BLOCK_ENABLED=False):
                    off, off_blocks = self.queries(call)
                on, on_blocks = self.queries(call)
                self.assertEqual(off_blocks, 0)
                self.assertEqual((on - off, on_blocks), (extra[name], extra[name]))
