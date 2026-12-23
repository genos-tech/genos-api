"""What a chat list row says about the reader and the room (MIP-3585).

`GET /api/v3/channels/` gives, on every row: `lastReadSeq` (where the reader's main-timeline
cursor is), `unreadMentionSeq` (the newest unread message that names them) and `memberCount`
(the roster of a group chat or channel).
"""

from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import (
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    MessageMention,
    ReadCursor,
)
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.tests.test_base import BaseAPITestCase, User


class RowBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.user3 = User.objects.create_user(
            username="third", email="third@example.com", password="thirdpass123"
        )
        self.authenticate(self.user)
        self._seq = 0

    def chat(self, kind=ChannelKind.GM, members=None, **fields):
        channel = Channel.objects.create(
            team=self.team, kind=kind, title="chat", owner=self.user, **fields
        )
        for member in members if members is not None else (self.user, self.user2):
            ChannelMember.objects.create(channel=channel, user=member)
        return channel

    def message(self, channel, *, sender=None, mentions=(), **fields):
        self._seq += 1
        message = Message.objects.create(
            channel=channel,
            sender=sender or self.user2,
            seq=self._seq,
            body=[],
            body_text="hi",
            **fields,
        )
        for user in mentions:
            MessageMention.objects.create(message=message, mentioned_user=user)
        return message

    def read(self, channel, message, **fields):
        return ReadCursor.objects.create(
            user=self.user, channel=channel, last_read_message=message, **fields
        )

    def rows(self, **params):
        res = self.client.get("/api/v3/channels/", params)
        self.assertEqual(res.status_code, 200, res.content[:300])
        return {row["id"]: row for row in res.json()["channels"]}

    def row(self, channel):
        return self.rows()[str(channel.id)]


class ReadPositionTests(RowBase):
    def test_a_chat_never_read_has_no_position(self):
        channel = self.chat()
        self.message(channel)
        self.assertIsNone(self.row(channel)["lastReadSeq"])

    def test_the_position_is_the_seq_of_the_main_cursor_only_of_the_reader(self):
        channel = self.chat()
        first = self.message(channel)
        root = self.message(channel)
        reply = self.message(channel, is_thread_reply=True, thread_root=root)
        self.read(channel, first)
        self.read(channel, reply, thread_root=root)
        ReadCursor.objects.create(user=self.user2, channel=channel, last_read_message=reply)
        self.assertEqual(self.row(channel)["lastReadSeq"], first.seq)

    def test_the_position_stays_when_the_message_read_is_deleted(self):
        channel = self.chat()
        read = self.message(channel)
        self.read(channel, read)
        Message.objects.filter(pk=read.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.row(channel)["lastReadSeq"], read.seq)


class UnreadMentionTests(RowBase):
    def test_the_newest_unread_message_naming_the_reader(self):
        channel = self.chat()
        self.message(channel, mentions=[self.user])
        newest = self.message(channel, mentions=[self.user, self.user2])
        self.message(channel)
        self.assertEqual(self.row(channel)["unreadMentionSeq"], newest.seq)

    def test_none_once_read_past_it(self):
        channel = self.chat()
        named = self.message(channel, mentions=[self.user])
        later = self.message(channel)
        cursor = self.read(channel, named)
        self.assertIsNone(self.row(channel)["unreadMentionSeq"])
        cursor.last_read_message = later
        cursor.save()
        self.assertIsNone(self.row(channel)["unreadMentionSeq"])

    def test_another_persons_mention_and_ones_own_message_do_not_count(self):
        channel = self.chat()
        self.message(channel, mentions=[self.user2])
        self.message(channel, sender=self.user, mentions=[self.user])
        self.assertIsNone(self.row(channel)["unreadMentionSeq"])

    def test_it_follows_the_main_timeline_and_leaves_deleted_messages_out(self):
        channel = self.chat()
        root = self.message(channel)
        self.message(channel, mentions=[self.user], is_thread_reply=True, thread_root=root)
        gone = self.message(channel, mentions=[self.user])
        Message.objects.filter(pk=gone.pk).update(deleted_at=timezone.now())
        self.assertIsNone(self.row(channel)["unreadMentionSeq"])
        shared = self.message(
            channel,
            mentions=[self.user],
            is_thread_reply=True,
            thread_root=root,
            also_in_channel=True,
        )
        self.assertEqual(self.row(channel)["unreadMentionSeq"], shared.seq)

    def test_it_looks_among_the_readers_newest_mentions(self):
        channel = self.chat()
        older = self.message(channel, mentions=[self.user])
        with mock.patch("origin.views.chat.channel_views.RECENT_MENTIONS_READ", 2):
            self.assertEqual(self.row(channel)["unreadMentionSeq"], older.seq)
            for _ in range(2):
                self.message(self.chat(), mentions=[self.user])
            self.assertIsNone(self.row(channel)["unreadMentionSeq"])

    def test_each_chat_has_its_own(self):
        named, quiet = self.chat(), self.chat()
        message = self.message(named, mentions=[self.user])
        self.message(quiet)
        rows = self.rows()
        self.assertEqual(rows[str(named.id)]["unreadMentionSeq"], message.seq)
        self.assertIsNone(rows[str(quiet.id)]["unreadMentionSeq"])


class MemberCountTests(RowBase):
    def detail_members(self, channel):
        res = self.client.get(f"/api/v3/channels/{channel.id}/")
        self.assertEqual(res.status_code, 200, res.content[:300])
        return res.json()["members"]

    def test_a_group_counts_the_members_it_lists(self):
        channel = self.chat(members=[self.user, self.user2, self.user3])
        self.assertEqual(self.row(channel)["memberCount"], 3)
        ChannelMember.objects.filter(channel=channel, user=self.user3).update(is_deleted=True)
        self.assertEqual(self.row(channel)["memberCount"], 2)
        User.objects.filter(pk=self.user2.pk).update(is_deleted=True)
        self.assertEqual(self.row(channel)["memberCount"], 1)
        self.assertEqual(len(self.detail_members(channel)), 1)

    def test_a_project_chat_counts_the_people_on_the_project(self):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name="P",
            code="ROW",
            owner=self.user,
            project_system_user=self.user2,
        )
        channel = Channel.objects.get(kind=ChannelKind.PM, project=project)
        ProjectMembers.objects.get_or_create(team=self.team, project=project, attendee=self.user)
        ChannelMember.objects.get_or_create(channel=channel, user=self.user)
        # A channel row without a place on the project is not a member.
        ChannelMember.objects.get_or_create(channel=channel, user=self.user3)
        count = self.row(channel)["memberCount"]
        self.assertEqual(count, len(self.detail_members(channel)))
        self.assertNotIn(str(self.user3.id), {m["userId"] for m in self.detail_members(channel)})

    def test_a_group_of_people_counts_and_a_direct_message_does_not(self):
        people = self.chat(ChannelKind.MDM, members=[self.user, self.user2, self.user3])
        direct = self.chat(ChannelKind.DM)
        rows = self.rows()
        self.assertEqual(rows[str(people.id)]["memberCount"], 3)
        self.assertIsNone(rows[str(direct.id)]["memberCount"])


class ListShapeTests(RowBase):
    FIELDS = ("lastReadSeq", "unreadMentionSeq", "memberCount")

    def test_only_the_list_carries_the_fields(self):
        channel = self.chat()
        self.message(channel, mentions=[self.user])
        detail = self.client.get(f"/api/v3/channels/{channel.id}/").json()["channel"]
        for field in self.FIELDS:
            self.assertNotIn(field, detail)

    def test_a_page_of_the_list_carries_them(self):
        channel = self.chat()
        message = self.message(channel, mentions=[self.user])
        row = self.rows(limit=1)[str(channel.id)]
        self.assertEqual(row["unreadMentionSeq"], message.seq)
        self.assertEqual(row["memberCount"], 2)

    def test_the_number_of_queries_does_not_grow_with_the_chats(self):
        def add(n):
            for _ in range(n):
                for kind in (ChannelKind.GM, ChannelKind.DM, ChannelKind.MDM):
                    channel = self.chat(kind)
                    read = self.message(channel)
                    self.message(channel, mentions=[self.user])
                    self.read(channel, read)

        def count(chats):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(len(self.rows()), chats)
            return len(ctx)

        add(1)
        self.rows()  # warm the per-process caches
        few = count(3)
        add(4)
        many = count(15)
        self.assertEqual(many, few)
        # Two of them are for these fields: the unread mentions and the member counts.
        self.assertEqual(many, 9)
