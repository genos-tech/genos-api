"""MIP-2809: a guest sees no mention groups, so `mentions[]` and the activity rows must not name
the people a chat message mentions only through a group. A team member reads what they did."""

from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, MessageMention
from origin.models.common.mention_group_models import MentionGroupMaster, MentionGroupMembers
from origin.models.common.user_models import CustomUser as User
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.tests.test_base import BaseAPITestCase


class GuestChatGroupMentionTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.guest = User.objects.create_user(
            username="guest2809", email="g@2809.test", password="x"
        )
        self.grouped = self.user2
        self.named = User.objects.create_user(
            username="named2809", email="n@2809.test", password="x"
        )
        self.join_team(self.grouped)
        self.join_team(self.named)
        self.channel = self.make_channel(self.user, self.grouped, self.named, self.guest)
        group = MentionGroupMaster.objects.create(
            team=self.team, group_name="design", created_by=self.user
        )
        MentionGroupMembers.objects.create(group=group, user=self.grouped)
        self.body = [
            {
                "type": "paragraph",
                "content": [
                    {"type": "mentionGroup", "props": {"groupId": str(group.group_id)}},
                    {"type": "mention", "props": {"userId": str(self.named.id)}},
                ],
            }
        ]
        self.everyone = {str(self.grouped.id), str(self.named.id)}
        self.direct = {str(self.named.id)}
        self.url = f"/api/v3/channels/{self.channel.id}/messages/"

    def join_team(self, user):
        from origin.models.common.team_models import TeamMembers

        TeamMembers.objects.get_or_create(team=self.team, attendee=user)

    def make_channel(self, *members):
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="g", owner=self.user
        )
        for member in members:
            ChannelMember.objects.create(channel=channel, user=member, role="member")
        return channel

    def send(self, who, **extra):
        self.authenticate(who)
        res = self.client.post(
            self.url, {"body": self.body, "body_text": "x", **extra}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res

    @staticmethod
    def mentioned(message):
        return {str(m["mentionedUserId"]) for m in message["mentions"]}

    def test_guest_send_and_edit_name_only_direct_mentions(self):
        with patch("origin.services.realtime_push.push_activities") as push:
            res = self.send(self.guest)
        self.assertEqual(self.mentioned(res.data), self.direct)
        self.assertEqual(res.data["_v3_activities"], [])
        # The rows are still delivered to the people, over the internal push.
        pushed = {str(a.recipient_id) for a in push.call_args.args[0]}
        self.assertLessEqual(self.everyone, pushed)
        # Stored rows, which notifications are worked out from, are whole.
        stored = MessageMention.objects.filter(message_id=res.data["id"])
        self.assertEqual({str(m.mentioned_user_id) for m in stored}, self.everyone)

        res = self.client.patch(
            f"/api/v3/messages/{res.data['id']}/",
            {"body": self.body, "body_text": "y"},
            format="json",
        )
        self.assertEqual(self.mentioned(res.data), self.direct)

    def test_reads_depend_on_the_reader(self):
        parent = self.send(self.user).data["id"]
        reply = self.send(self.user, parent_id=parent).data["id"]
        for who, expected in ((self.guest, self.direct), (self.user, self.everyone)):
            self.authenticate(who)
            for url, key in (
                (self.url, "messages"),
                (self.url + "?since=2020-01-01T00:00:00Z", "messages"),
                (f"/api/v3/channels/{self.channel.id}/threads/", "messages"),
                (self.url + f"older/?before={reply}", "messages"),
            ):
                data = self.client.get(url).data
                rows = (data.get("data") or data)[key]
                self.assertTrue(rows, url)
                for row in rows:
                    self.assertEqual(self.mentioned(row), expected, url)
            one = self.client.get(f"/api/v3/messages/{parent}/").data
            self.assertEqual(self.mentioned(one), expected)

            data = self.client.get(f"/api/v3/channels/?team_id={self.team.team_id}").data
            rows = [c for c in data["channels"] if c["latestMessage"]]
            if who == self.user:
                self.assertEqual(self.mentioned(rows[0]["latestMessage"]), expected)
            detail = self.client.get(f"/api/v3/channels/{self.channel.id}/").data
            self.assertEqual(self.mentioned(detail["channel"]["latestMessage"]), expected)

    def test_room_payload_with_a_guest_is_direct_only(self):
        # What genos-sockets relays to the whole room, sent by a team member.
        res = self.send(self.user)
        self.assertEqual(self.mentioned(res.data), self.direct)
        # Each activity row is read by its recipient, a team member here.
        for activity in res.data["_v3_activities"]:
            expected = (
                self.direct
                if str(activity["recipientUserId"]) == str(self.guest.id)
                else self.everyone
            )
            self.assertEqual(self.mentioned(activity["message"]), expected)

    def test_guest_reaction_and_task_comment_hand_over_the_rows(self):
        message = self.send(self.user).data["id"]
        project = ProjectMaster.objects.create(
            team=self.team, project_name="P", owner=self.user, project_system_user=self.user
        )
        for member in (self.user, self.guest, self.grouped, self.named):
            ProjectMembers.objects.create(team=self.team, project=project, attendee=member)
        task = TaskMaster.objects.create(
            team=self.team, project=project, title="T", status="Open", reporter=self.user
        )
        self.authenticate(self.guest)
        with patch("origin.services.realtime_push.push_activities") as push:
            res = self.client.post(
                f"/api/v3/messages/{message}/reactions/", {"emoji": "x"}, format="json"
            )
        self.assertEqual(res.data["_v3_activities"], [])
        self.assertEqual({str(a.recipient_id) for a in push.call_args.args[0]}, {str(self.user.id)})

        with patch("origin.services.realtime_push.push_activities") as push:
            res = self.client.post(
                "/api/v2/task/comment/",
                {"task_id": task.task_id, "comment_body": self.body},
                format="json",
            )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["_v3_activities"], [])
        pushed = {str(a.recipient_id) for a in push.call_args.args[0]}
        self.assertLessEqual(self.everyone, pushed)

    def test_room_without_a_guest_is_unchanged(self):
        channel = self.make_channel(self.user, self.grouped, self.named)
        self.url = f"/api/v3/channels/{channel.id}/messages/"
        res = self.send(self.user)
        self.assertEqual(self.mentioned(res.data), self.everyone)
        self.assertTrue(res.data["_v3_activities"])

    def test_chat_list_asks_membership_once(self):
        counts = []
        for more in (1, 1, 3):  # the first read only warms the caches
            for _ in range(more):
                channel = self.make_channel(self.user, self.grouped, self.named)
                self.url = f"/api/v3/channels/{channel.id}/messages/"
                self.send(self.user)
            self.authenticate(self.user)
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(f"/api/v3/channels/?team_id={self.team.team_id}")
            counts.append(len(ctx.captured_queries))
        self.assertEqual(counts[1], counts[2], counts)

    def test_query_count_does_not_grow_with_messages(self):
        for who in (self.guest, self.user):
            counts = []
            for more in (1, 1, 4):  # the first read only warms the caches
                for _ in range(more):
                    self.send(self.user)
                self.authenticate(who)
                with CaptureQueriesContext(connection) as ctx:
                    self.client.get(self.url)
                counts.append(len(ctx.captured_queries))
            self.assertEqual(counts[1], counts[2], who.username)
            print("queries", who.username, counts)
