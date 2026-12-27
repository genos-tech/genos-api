"""The number on the phone app's icon (MIP-3487): a push says what the open app says.

The app writes `useUnreadChats() + useInboxCount()` to its icon while it runs, and a push writes
`aps.badge` while it does not. One account here holds every kind of thing that can be unread. The
app's number is worked out from the routes the app reads, with genos-mobile's own rules re-written
from the wire shape, and the push's number is read out of what is sent to the phone.
"""

import base64
import json
from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from origin.models.chat.unified_models import (
    Activity,
    ActivityType,
    Channel,
    ChannelKind,
    ChannelMember,
    ReadCursor,
)
from origin.models.common.content_report_models import UserBlock
from origin.models.common.inbox_models import InboxItems
from origin.models.common.notification_models import AppPushDevice
from origin.models.project.prj_models import ProjectMaster
from origin.models.task.task_models import TaskMaster
from origin.services import app_badge, webpush_dispatch
from origin.tests.test_unread_badge import LOCMEM, _plans
from origin.tests.test_unread_badge_questions import _Questions

PHONE_KEY = base64.b64encode(bytes(range(32))).decode()

# genos-mobile `shared/inbox-server.ts`: `REQUESTS`, what the app counts until it is answered.
APP_REQUESTS = (1, 2, 3, 4, 5, 7, 8, 11)


class _Account(_Questions):
    def phone(self):
        return AppPushDevice(
            user=self.me,
            token="a" * 64,
            environment="sandbox",
            topic="dev.genosai.app",
            key=PHONE_KEY,
            language="en",
            team_id=self.team_a.team_id,
        )

    def pushed(self):
        """The `aps.badge` of a notification sent to the phone now."""
        sent = []
        with (
            mock.patch.object(
                webpush_dispatch, "send_app_push", side_effect=lambda **kw: sent.append(kw)
            ),
            mock.patch.object(
                webpush_dispatch._app_executor, "submit", side_effect=lambda fn, **kw: fn(**kw)
            ),
        ):
            webpush_dispatch._queue_app_pushes(
                [self.phone()],
                title="t",
                subtitle="",
                body="b",
                url="/",
                category="chats",
                tag="x",
            )
        return json.loads(sent[0]["payload"])["aps"].get("badge")

    # -- the app's own number, from the routes it reads ---------------------
    def app_terms(self, user=None):
        user = user or self.me
        self.authenticate(user)
        team = str(self.team_a.team_id)

        channels = self.client.get("/api/v3/channels/", {"team_id": team}).data["channels"]
        chats = 0
        for chat in channels:
            latest = chat["latestMessage"]
            own = bool(latest) and (latest["sender"] or {}).get("userId") == str(user.id)
            # genos-mobile `isUnread`: something new, or the person's own mark.
            marked = chat["markedUnread"] and bool(latest)
            chats += bool((chat["unreadCount"] > 0 and not own) or marked)

        items, params = 0, {"team_id": team, "limit": "200"}
        while True:
            body = self.client.get("/api/v2/inbox/", params).data
            for item in body["data"]["items"]:
                if (item["itemOptionals"] or {}).get("kind") == "core_trial_notice":
                    continue
                if item["itemType"] in APP_REQUESTS:
                    items += item["requestStatus"] not in ("approved", "rejected")
                else:
                    items += not item["isRead"]
            if not body["has_more"]:
                break
            params["cursor"] = body["next_cursor"]

        feed, params = 0, {"team_id": team, "read_state": "1"}
        while True:
            body = self.client.get("/api/v3/activities/", params).data
            feed += sum(
                row["activityType"] != ActivityType.MESSAGE and not row["isRead"]
                for row in body["activities"]
            )
            if not body["has_more"]:
                break
            params["cursor"] = body["next_cursor"]

        questions = self.client.get("/api/v2/task/questions/open/", {"team_id": team}).data
        return {
            "chats": chats,
            "items": items,
            "feed": feed,
            "questions": len(questions["questions"]),
        }

    # -- one of everything ---------------------------------------------------
    def old(self, row, days=31):
        Activity.objects.filter(pk=row.pk).update(
            ts_created_at=timezone.now() - timedelta(days=days)
        )

    def task_row(self, *, readable):
        if readable:
            task = self.task()
        else:
            project = ProjectMaster.objects.create(
                team=self.team_a,
                project_name="theirs",
                code="THEM",
                owner=self.other,
                project_system_user=self.other,
            )
            task = TaskMaster.objects.create(
                team=self.team_a,
                project=project,
                reporter=self.other,
                assignee=self.other,
                title="Not mine",
                status="WIP",
            )
        return self.activity(ActivityType.MENTION, surface_type=5, meta={"taskId": task.task_id})

    def chats_of_every_kind(self):
        for kind in (ChannelKind.DM, ChannelKind.GM, ChannelKind.PM, ChannelKind.MDM):
            chat = self.chat(kind)
            self.say(chat, 1)
            self.say(chat, 2)
        read = self.chat()
        self.read_up_to(read, self.say(read, 1))
        mine = self.chat()
        self.say(mine, 1)
        self.say(mine, 2, sender=self.me)
        marked = self.chat()
        self.say(marked, 1)
        self.say(marked, 2, sender=self.me)
        ReadCursor.objects.create(user=self.me, channel=marked, marked_unread_at=timezone.now())
        # Marked, with nothing in it: no mark to count.
        empty = self.chat()
        ReadCursor.objects.create(user=self.me, channel=empty, marked_unread_at=timezone.now())
        archived = self.chat()
        self.say(archived, 1)
        Channel.objects.filter(pk=archived.pk).update(archived_at=timezone.now())
        hidden = self.chat(ChannelKind.DM)
        self.say(hidden, 1)
        ChannelMember.objects.filter(channel=hidden, user=self.me).update(hidden_at=timezone.now())
        threaded = self.chat()
        root = self.say(threaded, 1)
        self.read_up_to(threaded, root)
        self.say(threaded, 2, thread_root=root)
        self.say(self.chat(team=self.team_b), 1)

    def inbox_of_every_kind(self):
        for item_type in (0, 6, 9, 10):
            self.inbox(item_type)
        self.inbox(6, is_read=True)
        self.inbox(0, item_optionals={"kind": "core_trial_notice"})
        self.inbox(0, is_deleted=True)
        self.inbox(0, team=self.team_b)
        for item_type in APP_REQUESTS:
            self.inbox(item_type, is_read=True, request_status="pending")
        self.inbox(1, request_status="approved")
        self.inbox(2, request_status="rejected")

    def feed_of_every_kind(self):
        chat = self.chat()
        for activity_type in (
            ActivityType.THREAD_REPLY,
            ActivityType.REACTION,
            ActivityType.MENTION,
            ActivityType.TASK_ASSIGN,
            ActivityType.AI_APP,
            ActivityType.MESSAGE,
        ):
            self.feed(chat, 1, activity_type)
        self.feed(chat, 1, ActivityType.MENTION, is_read=True)
        self.old(self.feed(chat, 1, ActivityType.MENTION)[0])
        self.task_row(readable=True)
        self.task_row(readable=False)
        # Of a chat I am not in (any more), and of the other team.
        self.feed(self.chat(me_in=False), 1, ActivityType.MENTION)
        away = self.chat(team=self.team_b)
        row = self.feed(away, 1, ActivityType.MENTION)[0]
        Activity.objects.filter(pk=row.pk).update(team=self.team_b)

    def everything(self):
        self.chats_of_every_kind()
        self.inbox_of_every_kind()
        self.feed_of_every_kind()
        self.question()
        self.question()
        self.question(self.task(status="Closed"))
        self.question(self.task(self.team_b))


@override_settings(CACHES=LOCMEM, AGENT_QUESTIONS=True)
class AppBadgeTests(_Account):
    def counted(self, team=None):
        return app_badge.app_badge_terms(self.me.id, (team or self.team_a).team_id)

    def test_a_push_says_what_the_open_app_says(self):
        self.everything()
        terms = self.app_terms()
        # By hand: five chats with something new (DM, GM, PM, multi-person, the feed's own) and
        # one marked unread by hand, four pieces of news and eight requests, five feed rows and
        # a task's, two questions.
        self.assertEqual(terms, {"chats": 6, "items": 12, "feed": 6, "questions": 2})
        self.assertEqual(self.counted(), terms)
        self.assertEqual(self.pushed(), 26)

    def test_a_report_counts_until_it_is_answered_and_not_until_it_is_read(self):
        self.inbox(11, is_read=True, request_status="pending")
        self.assertEqual(self.counted()["items"], 1)
        InboxItems.objects.filter(team=self.team_a, item_type=11).update(
            request_status="approved", is_read=False
        )
        self.assertEqual(self.counted()["items"], 0)

    def test_what_is_read_leaves_the_number(self):
        chat = self.chat()
        rows = self.feed(chat, 3, ActivityType.REACTION)
        self.assertEqual(self.pushed(), 4)
        Activity.objects.filter(pk=rows[0].pk).update(is_read=True)
        self.assertEqual(self.pushed(), 3)
        self.read_up_to(chat, rows[2].message)
        self.assertEqual(self.pushed(), 2)

    def test_a_task_row_of_a_project_chat_i_am_not_in_counts_when_the_task_is_mine(self):
        project = ProjectMaster.objects.create(
            team=self.team_a,
            project_name="theirs",
            code="THEM",
            owner=self.other,
            project_system_user=self.other,
        )
        chat = Channel.objects.get(project=project, kind=ChannelKind.PM)
        for number, assignee in enumerate((self.me, self.other), start=1):
            task = TaskMaster.objects.create(
                team=self.team_a,
                project=project,
                reporter=self.other,
                assignee=assignee,
                title="t",
                status="WIP",
            )
            comment = self.say(chat, number, task=task, metadata={"taskCommentId": 1})
            self.activity(ActivityType.MENTION, channel=chat, message=comment)
        terms = self.app_terms()
        self.assertEqual(terms["feed"], 1)
        self.assertEqual(self.counted(), terms)

    @override_settings(REPORT_AND_BLOCK_ENABLED=True)
    def test_what_a_blocked_person_did_is_not_counted(self):
        self.everything()
        UserBlock.objects.create(blocker=self.me, blocked=self.other)
        terms = self.app_terms()
        self.assertLess(sum(terms.values()), 25)
        self.assertEqual(self.counted(), terms)

    def test_the_team_is_the_one_the_app_is_signed_in_to(self):
        self.everything()
        terms = self.app_terms()
        self.assertEqual(self.counted(), terms)
        self.assertNotEqual(self.counted(self.team_b), terms)

    def test_somebody_in_no_team_of_the_phone_gets_no_number(self):
        self.assertIsNone(app_badge.app_badge_total(self.me.id, None))

    def test_two_phones_are_counted_once(self):
        with (
            mock.patch.object(webpush_dispatch, "app_badge_total", return_value=3) as counted,
            mock.patch.object(webpush_dispatch, "_submit"),
        ):
            webpush_dispatch._queue_app_pushes(
                [self.phone(), self.phone()],
                title="t",
                subtitle="",
                body="b",
                url="/",
                category="chats",
                tag="x",
            )
        counted.assert_called_once()

    @_plans(None)  # the reader's plan is asked once and then cached
    def test_the_queries_do_not_grow_with_what_is_unread(self):
        def count():
            with self.assertNumQueries(13):
                return app_badge.app_badge_total(self.me.id, self.team_a.team_id)

        self.everything()
        small = count()
        for _ in range(5):
            self.say(self.chat(), 1)
            self.inbox(0)
            self.task_row(readable=True)
            self.question()
        self.feed(self.chat(), 50)
        self.assertGreater(count(), small)

    def test_a_feed_full_of_unread_rows_is_not_replaced_by_the_chat_count(self):
        # What Ken saw: 100 on the icon, then a notification, then 1.
        chat = self.chat()
        self.feed(chat, 99, ActivityType.REACTION)
        self.assertEqual(sum(self.app_terms().values()), 100)
        self.assertEqual(self.pushed(), 100)
