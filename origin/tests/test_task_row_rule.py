"""Which chat rows follow a task's read rule, in the feed, the push and the email (MIP-3560).

Two kinds of row do, both only in a PROJECT chat: a row of a task comment (mirrored there with its
number) and the "X replied" row of a reply typed under a task's card. A holder of the task who
cannot open the project chat keeps those rows, linked to the task (`meta.taskUrl` in the feed).
Every other chat row follows its chat.

From `Cards`: `self.assignee` is not on the project and is the assignee of `self.held`;
`self.colleague` is on the project; `self.member` is on the team only. `self.user` writes.
"""

from __future__ import annotations

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Activity, ActivityType, Message
from origin.models.common.notification_models import EmailNotificationEvent
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.fence import unwrap
from origin.search_engine.agent.tools.base import ToolContext
from origin.services import unread_digest
from origin.services.activity_minimal_card import is_comment_row, task_links
from origin.tests.test_email_send_read_rule import SendBase
from origin.tests.test_nonmember_mention_card import FEED, MINIMAL_URL, comment_body

SURFACE = "/api/v3/activities/surface/"


class Base(SendBase):
    def setUp(self):
        super().setUp()
        self.aid = str(self.assignee.id)
        self.url = f"/workspace/tasks/project/{self.project.project_id}/task/{self.held.task_id}"

    def feed(self, user, **params):
        self.authenticate(user)
        res = self.client.get(FEED, {"team_id": self.team_id, **params})
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()

    def send(self, channel, *mentions, parent=None, metadata=None, text="the new figures"):
        """`self.user` posts through the real send route: (response, pushes, emails)."""
        self.authenticate(self.user)
        data = {"body": comment_body(*mentions), "body_text": text}
        if parent is not None:
            data["parent_id"] = str(parent.id)
        if metadata is not None:
            data["metadata"] = metadata
        res, pushes, emails = self.fan_out(
            lambda: self.client.post(
                f"/api/v3/channels/{channel.id}/messages/", data, format="json"
            )
        )
        self.assertEqual(res.status_code, 201, res.content)
        return res.json(), pushes, emails

    def raw_row(self, channel, recipient, *, activity_type=ActivityType.THREAD_REPLY, **message):
        """A stored row, written without a producer."""
        message.setdefault("seq", 300 + Message.objects.filter(channel=channel).count())
        msg = Message.objects.create(
            channel=channel, sender=self.user, body=[], body_text="chat text", **message
        )
        return Activity.objects.create(
            team=self.team,
            recipient=recipient,
            actor=self.user,
            activity_type=activity_type,
            channel=channel,
            message=msg,
            meta={},
        )


class ReplyUnderACard(Base):
    """A holder outside the project is told of it in every channel, and linked to the task."""

    def reply(self, *mentions, metadata=None):
        return self.send(self.channel, *mentions, parent=self.card(self.held), metadata=metadata)

    def test_the_feed_lists_the_row_with_a_link_to_the_task(self):
        self.reply()

        got = self.feed(self.assignee)

        (row,) = got["activities"]
        self.assertEqual(row["activityType"], int(ActivityType.THREAD_REPLY))
        self.assertEqual(row["meta"]["taskUrl"], self.url)
        self.assertEqual(got["tombstones"], [])

    def test_the_push_and_the_email_link_to_the_task(self):
        _, pushes, emails = self.reply()

        self.assertEqual(pushes[self.aid]["url"], self.url)
        self.assertEqual(pushes[self.aid]["category"], "thread_replies")
        (mail,) = emails[self.aid]
        self.assertEqual(mail.url, self.url)

        self.tick()

        self.assert_sent(self.assignee)

    def test_the_live_row_carries_the_link_too(self):
        data, _, _ = self.reply()

        rows = {a["recipientUserId"]: a for a in data["_v3_activities"]}
        self.assertEqual(rows[self.aid]["meta"]["taskUrl"], self.url)

    def test_a_holder_mentioned_in_the_reply_is_told_the_same_way(self):
        _, pushes, _ = self.reply(self.assignee)

        self.assertEqual(pushes[self.aid]["url"], self.url)
        self.assertEqual(self.feed(self.assignee)["activities"][0]["meta"]["taskUrl"], self.url)

    def test_the_task_is_the_cards_whatever_the_reply_names(self):
        _, pushes, _ = self.reply(metadata={"taskId": self.task.task_id})

        self.assertEqual(pushes[self.aid]["url"], self.url)
        self.assertEqual(self.feed(self.assignee)["activities"][0]["meta"]["taskUrl"], self.url)

    def test_the_ids_of_a_delta_list_it(self):
        self.reply()
        row = Activity.objects.get(recipient=self.assignee)

        got = self.feed(self.assignee, read_state="1")

        self.assertEqual(got["ids"], [str(row.id)])

    def test_a_project_member_keeps_the_chat_link(self):
        TaskMaster.objects.filter(task_id=self.held.task_id).update(reporter=self.colleague)

        _, pushes, _ = self.reply()

        cid = str(self.colleague.id)
        self.assertIn("/workspace/chat/pm/", pushes[cid]["url"])
        (row,) = self.feed(self.colleague)["activities"]
        self.assertNotIn("taskUrl", row["meta"])

    def test_the_row_leaves_the_feed_once_they_cannot_open_the_task(self):
        self.reply()
        TaskMaster.objects.filter(task_id=self.held.task_id).update(assignee=self.user)

        got = self.feed(self.assignee)

        self.assertEqual(got["activities"], [])
        self.assertEqual(len(got["tombstones"]), 1)

    def test_the_holders_of_a_deleted_task_are_not_told(self):
        card = self.card(self.held)
        TaskMaster.objects.filter(task_id=self.held.task_id).update(is_deleted=True)

        _, pushes, _ = self.send(self.channel, parent=card)

        self.assertNotIn(self.aid, pushes)
        self.assertFalse(Activity.objects.filter(recipient=self.assignee).exists())

    def test_a_card_of_another_projects_task_tells_no_holder(self):
        other = ProjectMaster.objects.create(
            team=self.team,
            project_name="Other",
            code="OTH",
            owner=self.user,
            project_system_user=self.user,
        )
        TaskMaster.objects.filter(task_id=self.held.task_id).update(project=other)

        _, pushes, _ = self.reply()

        self.assertNotIn(self.aid, pushes)
        self.assertFalse(Activity.objects.filter(recipient=self.assignee).exists())

    def test_a_holder_who_reads_the_chat_of_such_a_card_is_told(self):
        """A card that stayed in its old chat when the task moved."""
        other = ProjectMaster.objects.create(
            team=self.team,
            project_name="Other",
            code="OTH",
            owner=self.user,
            project_system_user=self.user,
        )
        TaskMaster.objects.filter(task_id=self.held.task_id).update(project=other)
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.assignee)

        _, pushes, _ = self.reply()

        self.assertIn(self.aid, pushes)

    def test_a_stored_row_under_such_a_card_is_not_listed(self):
        card = self.card(self.task)
        TaskMaster.objects.filter(task_id=self.held.task_id).update(project=None)
        card.task_id = self.held.task_id
        card.save(update_fields=["task"])
        row = self.raw_row(self.channel, self.assignee, thread_root=card, is_thread_reply=True)

        self.assertEqual(task_links([row]), {})
        self.assertEqual(self.feed(self.assignee)["activities"], [])

    def test_a_reply_under_a_plain_message_follows_the_chat(self):
        root = Message.objects.create(
            channel=self.channel, sender=self.user, seq=200, body=[], body_text="plain"
        )
        row = self.raw_row(self.channel, self.assignee, thread_root=root, is_thread_reply=True)

        self.assertEqual(task_links([row]), {})
        got = self.feed(self.assignee)
        self.assertEqual(got["activities"], [])
        self.assertEqual(got["tombstones"], [str(row.id)])


class TheUnreadListOfAReplyUnderACard(Base):
    """`list_my_unread` has the same rows as the feed: for a holder outside the project, the
    reply is an item of the card's task."""

    def reply(self, task=None, **kwargs):
        return self.send(self.channel, parent=self.card(task or self.held), **kwargs)

    def unread(self, user, **args):
        ctx = ToolContext(team_id=self.team_id, user_id=str(user.id))
        return unread_digest.build_unread(ctx, **args)

    def test_it_is_an_item_of_the_cards_task(self):
        data, _, _ = self.reply()

        got = self.unread(self.assignee)

        (item,) = got["items"]
        self.assertEqual((item["type"], item["place"]), ("task", "task"))
        self.assertEqual(item["task_id"], self.held.task_id)
        self.assertEqual(item["by_reason"], {"reply": 1})
        (event,) = item["events"]
        self.assertEqual(event["message_id"], data["id"])
        self.assertEqual(unwrap(event["text"]), "the new figures")
        self.assertEqual(got["stats"]["by_place"], {"task": 1})
        self.assertEqual(got["stats"]["hidden"], {})

    def test_nothing_of_the_chat_comes_with_it(self):
        self.reply()

        (item,) = self.unread(self.assignee)["items"]

        for key in ("chat_id", "thread_id", "thread_root"):
            self.assertNotIn(key, item)

    def test_the_task_filter_keeps_it(self):
        self.reply()

        got = self.unread(self.assignee, task_id=self.held.task_id)

        self.assertEqual([i["task_id"] for i in got["items"]], [self.held.task_id])

    def test_it_is_left_out_once_they_cannot_open_the_task(self):
        self.reply()
        TaskMaster.objects.filter(task_id=self.held.task_id).update(assignee=self.user)

        got = self.unread(self.assignee)

        self.assertEqual(got["items"], [])
        self.assertEqual(got["stats"]["hidden"], {"no_access": 1})

    def test_it_is_left_out_once_they_are_off_the_team(self):
        """The feed's rule: a holder off the project is a reader only while on the team."""
        TaskMaster.objects.filter(task_id=self.held.task_id).update(
            assignee=self.user, reporter=self.assignee
        )
        self.reply()
        self.leave_team(self.assignee)

        got = self.unread(self.assignee)

        self.assertEqual(got["items"], [])
        self.assertEqual(got["stats"]["hidden"], {"no_access": 1})
        self.assertEqual(self.feed(self.assignee)["activities"], [])

    def test_a_project_member_keeps_it_under_the_thread(self):
        TaskMaster.objects.filter(task_id=self.held.task_id).update(reporter=self.colleague)
        self.reply()

        (item,) = self.unread(self.colleague)["items"]

        self.assertEqual(item["type"], "thread")

    def test_another_row_of_the_thread_follows_the_chat(self):
        card = self.card(self.held)
        self.send(self.channel, parent=card)
        self.raw_row(
            self.channel,
            self.assignee,
            activity_type=ActivityType.REACTION,
            thread_root=card,
            is_thread_reply=True,
        )

        got = self.unread(self.assignee)

        self.assertEqual([i["by_reason"] for i in got["items"]], [{"reply": 1}])
        self.assertEqual(got["stats"]["hidden"], {"no_access": 1})

    def test_a_card_of_another_projects_task_follows_the_chat(self):
        card = self.card(self.task)
        TaskMaster.objects.filter(task_id=self.held.task_id).update(project=None)
        card.task_id = self.held.task_id
        card.save(update_fields=["task"])
        self.raw_row(self.channel, self.assignee, thread_root=card, is_thread_reply=True)

        got = self.unread(self.assignee)

        self.assertEqual(got["items"], [])
        self.assertEqual(got["stats"]["hidden"], {"no_access": 1})

    def test_the_queries_do_not_grow_with_the_replies(self):
        self.reply()
        with CaptureQueriesContext(connection) as one:
            self.unread(self.assignee)
        TaskMaster.objects.filter(task_id=self.task.task_id).update(assignee=self.assignee)
        self.reply(self.task)
        self.send(self.channel, parent=Message.objects.get(task_id=self.held.task_id))

        with CaptureQueriesContext(connection) as three:
            got = self.unread(self.assignee)

        self.assertEqual(got["stats"]["unread"], 3)
        self.assertEqual(got["stats"]["items"], 2)
        self.assertEqual(len(three), len(one))


class OnlyAProjectChat(Base):
    """A group chat's rows are the group chat's, whatever task its message names."""

    def left_room(self):
        room = self.chat(self.assignee)
        root = Message.objects.create(
            channel=room, sender=self.user, seq=1, body=[], body_text="root"
        )
        row = self.raw_row(
            room,
            self.assignee,
            thread_root=root,
            task_id=self.held.task_id,
            is_thread_reply=True,
            metadata={"taskCommentId": 5},
        )
        self.leave_chat(self.assignee, room)
        return row

    def test_it_is_not_a_comment_row(self):
        self.assertFalse(is_comment_row(self.left_room()))

    def test_the_feed_does_not_list_it(self):
        row = self.left_room()

        got = self.feed(self.assignee)

        self.assertEqual(got["activities"], [])
        self.assertEqual(got["tombstones"], [str(row.id)])

    def test_no_link_to_the_task_is_made_of_it(self):
        self.assertEqual(task_links([self.left_room()]), {})

    def test_the_unread_digest_files_it_under_the_chat(self):
        row = self.left_room()

        got = unread_digest.build_unread(ToolContext(team_id=self.team_id, user_id=self.aid))

        self.assertEqual(got["items"], [])
        self.assertEqual(got["stats"]["hidden"], {"no_access": 1})
        self.assertIsNotNone(row)

    def test_the_email_tick_judges_it_by_the_chat(self):
        row = self.left_room()
        EmailNotificationEvent.objects.create(
            user=self.assignee,
            category="task_comments",
            title="commented",
            url=f"/workspace/chat/gm/{row.channel_id}",
            activity=row,
        )

        self.tick()

        self.assert_skipped(self.assignee)

    def test_a_mention_beside_a_task_is_a_chat_mention(self):
        room = self.chat(self.member)

        _, pushes, _ = self.send(room, self.member, metadata={"taskId": self.task.task_id})

        mid = str(self.member.id)
        self.assertNotEqual(pushes[mid]["url"], MINIMAL_URL)
        self.assertIn("/workspace/chat/gm/", pushes[mid]["url"])


class TheCommentNumberIsTheServers(Base):
    def stored(self, channel):
        _, _, _ = self.send(
            channel, metadata={"taskId": self.task.task_id, "taskCommentId": 7, "kept": 1}
        )
        return Message.objects.filter(channel=channel).latest("ts_sent_at").metadata

    def test_the_send_route_does_not_store_it_in_a_group_chat(self):
        room = self.chat(self.member)

        self.assertEqual(self.stored(room), {"taskId": self.task.task_id, "kept": 1})

    def test_nor_in_a_project_chat(self):
        card = self.card(self.held)
        self.send(self.channel, parent=card, metadata={"taskCommentId": 7, "kept": 1})

        self.assertEqual(Message.objects.filter(thread_root=card).get().metadata, {"kept": 1})


class TheLinkIsTheServers(Base):
    def test_a_link_filed_with_a_surface_row_is_not_served(self):
        self.authenticate(self.user)
        meta = {**self.meta(self.task), "taskUrl": "https://elsewhere.example/"}
        res, _, _ = self.fan_out(
            lambda: self.client.post(
                SURFACE,
                {
                    "surface_type": 5,
                    "team_id": self.team_id,
                    "entity_key": f"task:{self.task.task_id}",
                    "newly_mentioned_user_ids": [str(self.colleague.id)],
                    "meta": meta,
                },
                format="json",
            )
        )
        self.assertEqual(res.status_code, 201, res.content)

        (row,) = self.feed(self.colleague)["activities"]

        self.assertNotIn("taskUrl", row["meta"])
        self.assertNotIn("elsewhere.example", str(res.json()))
