"""The number on the installed app's icon (MIP-929).

With the app closed the service worker writes `badge_count` from a Web
Push payload to the home-screen icon, so the server has to count what the
open app counts (`App.tsx`: `useAppBadge(unReadInboxItemCount +
unReadChatAndActivityCounts)`). Two of its three terms have simple rules and
are counted here (the agents' open questions, the app's
third count, are in `test_unread_badge_questions`):

  * unread REQUESTS in the inbox (not the Activities half: item_type 0, 6
    Genos digest, 9 reminders),
  * chats (DM, GM, PM, NOT MDM) with something new, ONE per chat.

The third, the Activity feed, is deliberately NOT counted: the app groups
its rows by topic with rules that live in the frontend, and the server does
not keep a second copy of them. The icon can therefore read lower than the
app while it is closed; the app writes its own number when it comes back.

All for the one team the app is showing, which for a push is the team the
push is about. Before this the server added up every unread inbox item of
every team and every unread message of every chat of every team, so an
unread pile of daily digests kept the icon at 121 while the app said 0.

Each test sets up ONE term, so the total is that term. `ChatParityTests`
checks the rule against what the endpoint the app reads actually returns,
with the app's own rule re-written from the wire shape.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import (
    Activity,
    ActivityType,
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
    ReadCursor,
)
from origin.models.common.inbox_models import ACTIVITY_INBOX_ITEM_TYPES, InboxItems
from origin.models.common.notification_models import PushSubscription
from origin.models.common.team_models import (
    ExternalGrant,
    ShareStatus,
    TeamConnection,
    TeamMaster,
    TeamMembers,
)
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.services import unread_badge, webpush_dispatch
from origin.services.message_reminders import ITEM_TYPE_MESSAGE_REMINDER
from origin.services.todo_reminders import ITEM_TYPE_REMINDER
from origin.services.unread_badge import unread_badge_total
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# item_type vocabulary (origin/models/common/inbox_models.py)
ACTIVITY_NOTICE, JOIN_TEAM, JOIN_PROJECT, JOIN_GM, NOTE_ACCESS = 0, 1, 2, 3, 4
OWNERSHIP_CLAIM, DIGEST, TEAM_CONNECTION, EXTERNAL_SHARE, MSG_REMINDER = 5, 6, 7, 8, 9
REQUEST_TYPES = (JOIN_TEAM, JOIN_PROJECT, JOIN_GM, NOTE_ACCESS, OWNERSHIP_CLAIM)
REQUEST_TYPES += (TEAM_CONNECTION, EXTERNAL_SHARE)


def _plans(days):
    """Every plan with a message history window of `days` (None: no window)."""
    quotas = settings.SEARCH_ENGINE["TIER_QUOTAS"]
    return override_settings(
        SEARCH_ENGINE={
            **settings.SEARCH_ENGINE,
            "TIER_QUOTAS": {
                tier: {**cfg, "message_retention_days": days} for tier, cfg in quotas.items()
            },
        }
    )


class _Fixture(BaseAPITestCase):
    """`self.user` is the person whose icon it is; `self.user2` is everyone else.

    Team A is `self.team`; team B is a second team both belong to.
    """

    def setUp(self):
        super().setUp()
        self.me = self.user
        self.other = self.user2
        self.team_a = self.team
        self.team_b = TeamMaster.objects.create(
            team_name="Team B", team_email="b@example.com", owner=self.user
        )
        TeamMembers.objects.create(team=self.team_b, attendee=self.user)
        TeamMembers.objects.create(team=self.team_b, attendee=self.user2)

    # -- the number under test ------------------------------------------
    def badge(self, team="a", user=None):
        team_id = {"a": self.team_a.team_id, "b": self.team_b.team_id, None: None}.get(team, team)
        return unread_badge_total((user or self.me).id, team_id=team_id)

    # -- inbox ------------------------------------------------------------
    def inbox(self, item_type, *, team=None, receiver=None, **kw):
        kw.setdefault("is_read", False)
        return InboxItems.objects.create(
            team=team or self.team_a,
            sender=self.other,
            receiver=receiver or self.me,
            item_type=item_type,
            item_body={"title": "t", "text": "x"},
            **kw,
        )

    # -- chats ------------------------------------------------------------
    def chat(self, kind=ChannelKind.GM, *, team=None, me_in=True, **kw):
        if kind == ChannelKind.PM:
            # A project chat is its project's people (MIP-1480): the channel rows only mirror them.
            project = ProjectMaster.objects.create(
                team=team or self.team_a,
                project_name=f"p-{uuid.uuid4().hex[:6]}",
                owner=self.other,
                project_system_user=self.other,
            )
            for who in (self.other, self.me) if me_in else (self.other,):
                ProjectMembers.objects.create(
                    team=team or self.team_a, project=project, attendee=who
                )
            return Channel.objects.get(project=project, kind=ChannelKind.PM)
        channel = Channel.objects.create(
            team=team or self.team_a, kind=kind, title=f"chat-{uuid.uuid4().hex[:6]}", **kw
        )
        ChannelMember.objects.create(channel=channel, user=self.other)
        if me_in:
            ChannelMember.objects.create(channel=channel, user=self.me)
        return channel

    def say(self, channel, seq, *, sender=None, thread_root=None, deleted=False, **kw):
        return Message.objects.create(
            channel=channel,
            sender=sender or self.other,
            seq=seq,
            body={"text": f"m{seq}"},
            body_text=f"m{seq}",
            thread_root=thread_root,
            parent=thread_root,
            is_thread_reply=thread_root is not None,
            deleted_at=timezone.now() if deleted else None,
            **kw,
        )

    def read_up_to(self, channel, message):
        ReadCursor.objects.update_or_create(
            user=self.me,
            channel=channel,
            thread_root=None,
            defaults={"last_read_message": message},
        )

    def share(self, channel):
        """`channel`, of team B, is shared with team A."""
        lo, hi = sorted((self.team_a, self.team_b), key=lambda team: team.team_id)
        connection = TeamConnection.objects.create(
            team_lo=lo, team_hi=hi, requested_by_team=lo, status=ShareStatus.ACTIVE
        )
        ExternalGrant.objects.create(
            connection=connection,
            owner_team=self.team_b,
            guest_team=self.team_a,
            object_type=ExternalGrant.ObjectType.CHANNEL,
            object_id=str(channel.id),
            status=ShareStatus.ACTIVE,
        )

    # -- activity (only to show it is NOT counted) -------------------------
    def activity(self, activity_type=ActivityType.MESSAGE, *, channel=None, message=None, **kw):
        return Activity.objects.create(
            team=self.team_a,
            recipient=kw.pop("recipient", self.me),
            actor=self.other,
            activity_type=activity_type,
            channel=channel,
            message=message,
            **kw,
        )

    def feed(self, channel, n, activity_type=ActivityType.MESSAGE, **kw):
        """`n` unread activities, each on its own new top-level message."""
        top = Message.objects.filter(channel=channel).count()
        return [
            self.activity(
                activity_type, channel=channel, message=self.say(channel, top + i + 1), **kw
            )
            for i in range(n)
        ]


# ----------------------------------------------------------------------
# Term 1: unread Requests
# ----------------------------------------------------------------------
class InboxTermTests(_Fixture):
    def test_the_activity_half_of_the_inbox_counts_while_unread(self):
        # MIP-1627: a digest, a reminder and a plain notice are on the Activities tab, and the
        # app marks them read once looked at, so they count until then (the sidebar badge adds
        # them; `useInboxManagement`).
        for item_type in (ACTIVITY_NOTICE, DIGEST, MSG_REMINDER):
            self.inbox(item_type)
        self.assertEqual(self.badge(), 3)

    def test_every_request_type_counts_once(self):
        for item_type in REQUEST_TYPES:
            self.inbox(item_type)
        self.assertEqual(self.badge(), len(REQUEST_TYPES))

    def test_requests_and_activities_add_up(self):
        for _ in range(5):
            self.inbox(DIGEST)
        self.inbox(JOIN_TEAM)
        self.assertEqual(self.badge(), 6)

    def test_reading_an_activity_takes_it_off_the_count(self):
        for item_type in (ACTIVITY_NOTICE, DIGEST, MSG_REMINDER):
            self.inbox(item_type)
        InboxItems.objects.filter(item_type=DIGEST).update(is_read=True)
        self.assertEqual(self.badge(), 2)

    def test_the_production_shape_is_what_the_release_backfill_exists_for(self):
        # Ken's account on 2026-11-02: 92 unread digests, 17 message reminders, 12 notices, no
        # requests. Counted as it stands the icon says 121, for a pile nobody could clear: the
        # release backfill (migration 0247) reads what exists, so the count starts at 0.
        InboxItems.objects.bulk_create(
            [
                InboxItems(
                    team=self.team_a,
                    sender=None if t == DIGEST else self.other,
                    receiver=self.me,
                    item_type=t,
                    item_body={"title": "t", "text": "x"},
                )
                for t, n in ((DIGEST, 92), (MSG_REMINDER, 17), (ACTIVITY_NOTICE, 12))
                for _ in range(n)
            ]
        )
        self.assertEqual(self.badge(), 121)
        InboxItems.objects.filter(item_type__in=ACTIVITY_INBOX_ITEM_TYPES).update(is_read=True)
        self.assertEqual(self.badge(), 0)
        self.assertEqual(self.badge(team=None), 0)

    def test_an_item_in_the_other_team_does_not_count(self):
        self.inbox(JOIN_TEAM, team=self.team_b)
        self.inbox(DIGEST, team=self.team_b)
        self.assertEqual(self.badge("a"), 0)
        self.assertEqual(self.badge("b"), 2)

    def test_a_request_counts_until_it_is_answered_however_often_it_was_looked_at(self):
        self.inbox(JOIN_TEAM, is_read=True)  # looked at, still waiting
        self.inbox(JOIN_PROJECT, request_status="approved")  # answered, never flagged read
        self.inbox(NOTE_ACCESS, request_status="rejected")
        self.assertEqual(self.badge(), 1)

    def test_an_activity_is_done_once_read_whatever_its_status_column_says(self):
        # The column defaults to "pending", also on rows that ask nothing.
        self.inbox(DIGEST, is_read=True, request_status="pending")
        self.inbox(ACTIVITY_NOTICE, request_status="")
        self.assertEqual(self.badge(), 1)

    def test_read_deleted_and_other_peoples_items_do_not_count(self):
        self.inbox(DIGEST, is_read=True)
        self.inbox(JOIN_TEAM, is_read=True, request_status="approved")
        for item_type in (JOIN_TEAM, DIGEST):
            self.inbox(item_type, is_deleted=True)
            self.inbox(item_type, receiver=self.other)
        self.assertEqual(self.badge(), 0)

    def test_the_activity_types_include_what_the_server_files_there(self):
        # The set the app, the backfill and "mark all as read" use for the Activities half must
        # keep covering what the server files there, or a new digest/reminder would be offered
        # approve/reject and left out of mark-all.
        self.assertTrue(
            {DIGEST, ITEM_TYPE_MESSAGE_REMINDER, ITEM_TYPE_REMINDER, 0}
            <= set(ACTIVITY_INBOX_ITEM_TYPES)
        )
        self.assertFalse(set(REQUEST_TYPES) & set(ACTIVITY_INBOX_ITEM_TYPES))


# ----------------------------------------------------------------------
# Term 2: chats with something new
# ----------------------------------------------------------------------
class ChatTermTests(_Fixture):
    def test_dm_gm_and_pm_count_but_mdm_does_not(self):
        for kind in (ChannelKind.DM, ChannelKind.GM, ChannelKind.PM, ChannelKind.MDM):
            self.say(self.chat(kind), 1)
        self.assertEqual(self.badge(), 3)

    def test_it_counts_chats_not_messages(self):
        busy = self.chat()
        for seq in range(1, 6):
            self.say(busy, seq)
        self.assertEqual(self.badge(), 1)
        self.say(self.chat(), 1)
        self.assertEqual(self.badge(), 2)

    def test_deleted_channels_memberships_and_strangers_do_not_count(self):
        self.say(self.chat(is_deleted=True), 1)

        gone = self.chat()
        self.say(gone, 1)
        ChannelMember.objects.filter(channel=gone, user=self.me).update(is_deleted=True)

        self.say(self.chat(me_in=False), 1)
        self.assertEqual(self.badge(), 0)

    def test_a_chat_in_the_other_team_does_not_count(self):
        self.say(self.chat(team=self.team_b), 1)
        self.assertEqual(self.badge("a"), 0)
        self.assertEqual(self.badge("b"), 1)

    def test_the_read_cursor_is_respected(self):
        channel = self.chat()
        m1, _m2, m3 = (self.say(channel, seq) for seq in (1, 2, 3))
        self.assertEqual(self.badge(), 1)  # never read anything
        self.read_up_to(channel, m1)
        self.assertEqual(self.badge(), 1)  # two still to read
        self.read_up_to(channel, m3)
        self.assertEqual(self.badge(), 0)
        self.say(channel, 4)
        self.assertEqual(self.badge(), 1)

    def test_my_own_latest_message_means_nothing_is_new(self):
        # The app reads a chat whose newest message is the viewer's own as
        # read, even when the cursor is behind (`channelToLegacyChat`).
        channel = self.chat()
        self.say(channel, 1)
        self.say(channel, 2, sender=self.me)
        self.assertEqual(self.badge(), 0)

    def test_someone_replying_after_my_message_is_new(self):
        channel = self.chat()
        self.say(channel, 1, sender=self.me)
        self.say(channel, 2)
        self.assertEqual(self.badge(), 1)

    def test_only_my_own_messages_after_the_cursor_is_not_new(self):
        channel = self.chat()
        m1 = self.say(channel, 1)
        self.read_up_to(channel, m1)
        self.say(channel, 2, sender=self.me)
        self.assertEqual(self.badge(), 0)

    def test_thread_replies_and_deleted_messages_are_not_new(self):
        channel = self.chat()
        root = self.say(channel, 1)
        self.read_up_to(channel, root)
        self.say(channel, 2, thread_root=root)
        self.say(channel, 3, deleted=True)
        self.assertEqual(self.badge(), 0)

    def test_a_message_whose_sender_is_gone_is_still_new(self):
        channel = self.chat()
        msg = self.say(channel, 1)
        Message.objects.filter(pk=msg.pk).update(sender=None)
        self.assertEqual(self.badge(), 1)

    def test_a_chat_shared_into_the_team_counts_there(self):
        # The chat list adds chats another team shared with this one
        # (`team_scope_q`); the badge has to use the same scope or a guest's
        # icon would miss exactly the chats the app lists for them.
        hosted = self.chat(team=self.team_b)
        self.say(hosted, 1)
        self.assertEqual(self.badge("a"), 0)
        self.share(hosted)
        self.assertEqual(self.badge("a"), 1)


class ChatParityTests(_Fixture):
    """The server count against the endpoint the app builds its own from."""

    def test_agrees_with_the_chat_list_the_app_receives(self):
        read = self.chat(ChannelKind.DM)
        self.read_up_to(read, self.say(read, 1))
        self.say(self.chat(ChannelKind.GM), 1)
        mine = self.chat(ChannelKind.GM)
        self.say(mine, 1)
        self.say(mine, 2, sender=self.me)
        self.say(self.chat(ChannelKind.MDM), 1)
        self.say(self.chat(ChannelKind.PM), 1)
        self.say(self.chat(ChannelKind.GM, team=self.team_b), 1)
        threaded = self.chat(ChannelKind.GM)
        root = self.say(threaded, 1)
        self.read_up_to(threaded, root)
        self.say(threaded, 2, thread_root=root)

        self.authenticate(self.me)
        for team in (self.team_a, self.team_b):
            resp = self.client.get("/api/v3/channels/", {"team_id": str(team.team_id)})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(
                self.badge(team.team_id), _app_chat_count(resp.data["channels"], str(self.me.id))
            )
        self.assertEqual(self.badge("a"), 2)  # the new GM and the PM
        self.assertEqual(self.badge("b"), 1)


def _app_chat_count(channels, my_id):
    """`countUnreadChats` + `channelToLegacyChat`, from the wire shape."""
    count = 0
    for ch in channels:
        if ch["kind"] not in (1, 2, 3):
            continue
        latest = ch["latestMessage"]
        self_sent = bool(latest) and (latest["sender"] or {}).get("userId") == my_id
        if ch["unreadCount"] > 0 and not self_sent:
            count += 1
    return count


# ----------------------------------------------------------------------
# The total
# ----------------------------------------------------------------------
class TotalTests(_Fixture):
    def test_the_icon_is_the_sum_of_the_two_terms(self):
        self.inbox(JOIN_TEAM)
        self.inbox(DIGEST)
        self.say(self.chat(), 1)
        self.say(self.chat(), 1)
        # one request + one digest + two chats with something new
        self.assertEqual(self.badge(), 1 + 1 + 2)

    def test_the_activity_feed_is_not_counted(self):
        # The app adds its Activity topics; the server leaves them out on
        # purpose (see the module docstring), so the icon reads LOWER than the
        # app until the app writes its own number.
        channel = self.chat(me_in=False)
        self.feed(channel, 3)
        self.activity(ActivityType.MENTION, channel=channel, message=self.say(channel, 99))
        self.assertEqual(self.badge(), 0)
        self.inbox(JOIN_TEAM)
        self.assertEqual(self.badge(), 1)

    def test_no_team_counts_every_team_of_the_user(self):
        # The fallback for a push that cannot name a team: an upper bound,
        # corrected the moment the app opens.
        self.inbox(JOIN_TEAM)
        self.inbox(JOIN_TEAM, team=self.team_b)
        self.say(self.chat(team=self.team_b), 1)
        self.assertEqual(self.badge("a"), 1)
        self.assertEqual(self.badge(None), 3)

    def test_an_unreadable_team_id_means_no_team_rather_than_an_error(self):
        self.inbox(JOIN_TEAM)
        self.inbox(JOIN_TEAM, team=self.team_b)
        self.assertEqual(unread_badge_total(self.me.id, team_id="not-a-uuid"), 2)
        self.assertEqual(unread_badge_total(self.me.id, team_id=""), 2)

    def test_a_failure_is_none_not_an_exception(self):
        with mock.patch.object(unread_badge, "_unread_inbox", side_effect=RuntimeError("db")):
            self.assertIsNone(self.badge())

    @_plans(None)
    def test_a_few_queries_whatever_the_size(self):
        def queries(team):
            with CaptureQueriesContext(connection) as ctx:
                self.badge(team)
            return len(ctx)

        self.inbox(JOIN_TEAM)
        self.say(self.chat(), 1)
        small = (queries("a"), queries(None))
        for _ in range(8):
            self.say(self.chat(), 2)
            self.inbox(JOIN_TEAM)
        big = (queries("a"), queries(None))
        self.assertEqual(small, big)  # no per-chat or per-row queries
        # requests 1 + chats 1 + the team's share lookup (shared chats and
        # shared projects come from one grants query) + with a team, whether they left it
        self.assertEqual(big, (4, 2))
        # With agent questions on: one read for them; with no team, one to find their teams.
        with override_settings(AGENT_QUESTIONS=True):
            self.assertEqual((queries("a"), queries(None)), (5, 3))


# ----------------------------------------------------------------------
# The reader's history window (MIP-3638)
# ----------------------------------------------------------------------
@override_settings(CACHES=LOCMEM)
class HistoryWindowTests(_Fixture):
    def setUp(self):
        super().setUp()
        cache.clear()

    def old(self, channel, seq, **kw):
        message = self.say(channel, seq, **kw)
        Message.objects.filter(pk=message.pk).update(ts_sent_at=timezone.now() - timedelta(days=60))
        return message

    def listed_unread(self):
        self.authenticate(self.me)
        res = self.client.get("/api/v3/channels/", {"team_id": str(self.team_a.team_id)})
        return [row["unreadCount"] for row in res.json()["channels"]]

    @_plans(30)
    def test_a_chat_unread_only_before_the_window_does_not_count(self):
        channel = self.chat()
        self.old(channel, 1)
        self.old(channel, 2)
        self.assertEqual(self.listed_unread(), [0])
        self.assertEqual(self.badge(), 0)

    @_plans(30)
    def test_a_chat_with_something_new_inside_the_window_counts_once(self):
        channel = self.chat()
        self.old(channel, 1)
        self.say(channel, 2)
        self.assertEqual(self.listed_unread(), [1])
        self.assertEqual(self.badge(), 1)

    @_plans(30)
    def test_your_own_last_word_inside_the_window_is_still_read(self):
        channel = self.chat()
        self.say(channel, 1)
        self.say(channel, 2, sender=self.me)
        self.assertEqual(self.badge(), 0)

    def test_with_a_window_the_queries_do_not_grow_with_the_chats(self):
        def queries():
            cache.clear()
            with CaptureQueriesContext(connection) as ctx:
                self.badge()
            return ctx

        with _plans(30):
            self.old(self.chat(), 1)
            small = queries()
            for _ in range(8):
                self.say(self.chat(), 2)
            big = queries()
        with _plans(None):
            without = queries()
        self.assertEqual(len(small), len(big))
        self.assertEqual(len(big) - len(without), 2)  # the reader's plan, as the chat list asks

    @_plans(None)
    def test_with_no_window_an_old_unread_chat_counts(self):
        self.old(self.chat(), 1)
        self.assertEqual(self.badge(), 1)


# ----------------------------------------------------------------------
# The push carries the team it is about
# ----------------------------------------------------------------------
@override_settings(CACHES=LOCMEM)
class PushCarriesTheTeamTests(_Fixture):
    def setUp(self):
        super().setUp()
        cache.clear()
        PushSubscription.objects.create(
            user=self.other,
            endpoint=f"https://example.com/{uuid.uuid4()}",
            p256dh="p256",
            auth="auth",
        )

    def _send(self, fn, *args, **kwargs):
        """Run a dispatcher with the transport mocked; returns the send mock."""
        with (
            mock.patch.object(webpush_dispatch, "vapid_configured", return_value=True),
            mock.patch.object(webpush_dispatch, "send_web_push") as send,
            mock.patch.object(
                webpush_dispatch._executor, "submit", side_effect=lambda f, **kw: f(**kw)
            ),
            mock.patch("origin.services.email_enqueue.enqueue_email_to_user"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            fn(*args, **kwargs)
        return send

    def _badge_of(self, send):
        send.assert_called_once()
        return send.call_args.kwargs["payload"].get("badge_count")

    def _requests_for_other(self):
        # Team A: 1 request. Team B: 2 requests. READ digests everywhere: an activity counts
        # only while unread (MIP-1627), so these are the noise the count must step over.
        self.inbox(JOIN_TEAM, receiver=self.other)
        for _ in range(2):
            self.inbox(JOIN_TEAM, receiver=self.other, team=self.team_b)
        for team in (self.team_a, self.team_b):
            for _ in range(4):
                self.inbox(DIGEST, receiver=self.other, team=team, is_read=True)

    def test_the_badge_follows_the_team_of_the_push(self):
        self._requests_for_other()
        for team_id, expected in (
            (self.team_a.team_id, 1),
            (self.team_b.team_id, 2),
            (None, 3),
        ):
            send = self._send(
                webpush_dispatch._queue_push,
                recipient_id=self.other.id,
                category="inbox",
                title="t",
                body="",
                url="/x",
                tag=f"t:{team_id}",
                team_id=team_id,
            )
            self.assertEqual(self._badge_of(send), expected, team_id)

    def test_an_activity_push_is_about_the_activity_team(self):
        self._requests_for_other()
        act = SimpleNamespace(
            id=uuid.uuid4(),
            activity_type=ActivityType.MENTION,
            recipient_id=self.other.id,
            team_id=self.team_b.team_id,
            actor=SimpleNamespace(username="Alice", profile_image_file_name=""),
            channel=SimpleNamespace(kind=ChannelKind.DM, id="chan-uuid"),
            message_id=uuid.uuid4(),
            message=SimpleNamespace(
                body_text="hi", metadata={}, thread_root_id=None, parent_id=None
            ),
            surface_type=None,
            meta={},
        )
        send = self._send(webpush_dispatch.dispatch_push_for_activities, [act])
        self.assertEqual(self._badge_of(send), 2)

    def test_an_inbox_item_push_is_about_the_item_team(self):
        self._requests_for_other()
        item = SimpleNamespace(
            item_id=1,
            item_type=JOIN_TEAM,
            receiver_id=self.other.id,
            team_id=self.team_b.team_id,
            sender=SimpleNamespace(username="Alice", profile_image_file_name=""),
        )
        send = self._send(webpush_dispatch.dispatch_push_for_inbox_item, item)
        self.assertEqual(self._badge_of(send), 2)

    def test_an_inbox_item_without_a_team_counts_every_team(self):
        self._requests_for_other()
        item = SimpleNamespace(
            item_id=1,
            item_type=JOIN_TEAM,
            receiver_id=self.other.id,
            team_id=None,
            sender=SimpleNamespace(username="Alice", profile_image_file_name=""),
        )
        send = self._send(webpush_dispatch.dispatch_push_for_inbox_item, item)
        self.assertEqual(self._badge_of(send), 3)

    def test_a_message_push_is_about_the_chat_team(self):
        self._requests_for_other()
        message = SimpleNamespace(
            channel=SimpleNamespace(
                kind=ChannelKind.DM, id="chan-uuid", title="", team_id=self.team_b.team_id
            ),
            sender=SimpleNamespace(username="Alice", profile_image_file_name=""),
            body_text="hello",
        )
        send = self._send(webpush_dispatch.dispatch_push_for_message, message, [self.other.id])
        self.assertEqual(self._badge_of(send), 2)

    def test_a_reminder_push_is_about_the_reminder_team(self):
        self._requests_for_other()
        send = self._send(
            webpush_dispatch.schedule_push_for_reminder,
            recipient_id=self.other.id,
            title="t",
            body="b",
            url="/x",
            tag="r:1",
            team_id=self.team_b.team_id,
        )
        self.assertEqual(self._badge_of(send), 2)

    def test_a_one_off_user_push_is_about_the_team_it_names(self):
        self._requests_for_other()
        send = self._send(
            webpush_dispatch.schedule_push_to_user,
            recipient_id=self.other.id,
            category="inbox",
            title="t",
            url="/x",
            team_id=self.team_a.team_id,
        )
        self.assertEqual(self._badge_of(send), 1)

    def test_callers_that_name_no_team_still_get_a_number(self):
        self._requests_for_other()
        send = self._send(
            webpush_dispatch.schedule_push_to_user,
            recipient_id=self.other.id,
            category="inbox",
            title="t",
            url="/x",
        )
        self.assertEqual(self._badge_of(send), 3)
