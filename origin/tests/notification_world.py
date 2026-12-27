"""The people, places and events of the list of notification cases (MIP-4125).

`origin/tests/fixtures/notification_cases.json` lists every notification of Genos: what happened,
who did it, and what shows where. This module makes each of those events happen: a small team is set
up, and `EVENTS[case id]` does what a person, an AI app or Genos does, through the endpoint or the
service that production uses. What leaves the server is caught at its last step: the call to
genos-sockets, the browser push, the phone push, and the email waiting to be sent.

`Mika` is the reader: every notification here is for them. `Aoi` is the other person.

The numbers and ids of what they touch are fixed, and what the server makes up itself (ids, times)
is replaced with fixed ones (`Neat`), so the recorded part of the list changes only when a
notification changes.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.db import connection, transaction
from django.test import override_settings
from django.utils import timezone

from origin.middleware.current_user import acting_as
from origin.models.chat.unified_models import (
    Channel,
    ChannelDirectPair,
    ChannelKind,
    ChannelMember,
    Message,
)
from origin.models.common.content_report_models import ContentReport, ContentReportText
from origin.models.common.inbox_models import InboxItems
from origin.models.common.notification_models import (
    EmailNotificationEvent,
    NotificationPreference,
    PushSubscription,
)
from origin.models.common.schedule_models import MemberSchedule
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.common.user_models import CustomUser
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext
from origin.services import (
    chat_messages,
    linked_app,
    message_via,
    realtime_push,
    webpush_dispatch,
)
from origin.services.milestone_service import ensure_backing_task
from origin.tests.huddle_support import HuddleMixin
from origin.tests.test_app_push import _AppBase, opened

SOCKETS = "http://sockets.internal:8889"
CHROME_MAC = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/143.0.0.0 Safari/537.36"
)
OLDER_PATH = "socket.io/message"
BEAT = "/api/v2/user/presence/heartbeat/"
CLAUDE = {"kind": "oauth", "app": "claude", "client_name": "Claude Code", "connection_id": "c1"}
PASSWORD = "pass-12345-word"


def fixed(number: int) -> uuid.UUID:
    return uuid.UUID(f"00000000-0000-4000-8000-{number:012d}")


MIKA, AOI, REN = fixed(1), fixed(2), fixed(3)
TEAM, OTHER_TEAM, OPEN_TEAM = fixed(11), fixed(12), fixed(13)
DM, GROUP, MANY = fixed(21), fixed(22), fixed(23)
PROJECT_CHAT = fixed(24)
MIKAS_MESSAGE = fixed(31)
PROJECT, MIKAS_PROJECT = 900201, 900202
TASK = 900101
NEW_TASK = 900111
MY_NOTE, TASK_NOTE, CHAT_NOTE = 900301, 900302, 900303
ITEM = 900501

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)")
_TAGGED = re.compile(r"^(inbox|message_reminder|todo_reminder|task_reminder):\d+$")
_ITEM_PAGE = re.compile(r"(/workspace/inbox/(?:activities|requests))/\d+")
_DATE = re.compile(r"\d{4}-\d\d-\d\d(?!T)")
_DAY = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)"
    r" \d{1,2}, \d{4}\b"
)
NOW = "2027-01-04T09:00:00Z"
# A row's own number, made by the database.
_NUMBERS = {
    "itemId",
    "item_id",
    "reminder_id",
    "reminderId",
    "schedule_id",
    "todo_group_id",
    "todo_item_id",
}


class Neat:
    """The same thing for every run: ids and times that the server made up become fixed ones."""

    def __init__(self):
        self.seen: dict[str, str] = {}

    def _id(self, found) -> str:
        value = found.group(0)
        if value.startswith("00000000-0000-4000-8000-"):
            return value
        return self.seen.setdefault(value, str(fixed(1001 + len(self.seen))))

    def __call__(self, value, key: str = ""):
        if isinstance(value, dict):
            return {k: self(v, k) for k, v in value.items()}
        if key == "mentions":
            # The server gives them in no order.
            value = sorted(value, key=lambda mention: str(mention["mentionedUserId"]))
        if isinstance(value, (list, tuple)):
            return [self(v, key) for v in value]
        if key == "ringId":
            return "ring"
        if key == "ageSeconds":
            return 0
        if isinstance(value, int) and not isinstance(value, bool) and key in _NUMBERS:
            return ITEM
        if isinstance(value, str):
            if key in _NUMBERS and value.isdigit():
                return str(ITEM)
            value = _UUID.sub(self._id, value)
            value = _TIME.sub(NOW, value)
            value = _TAGGED.sub(rf"\1:{ITEM}", value)
            value = _ITEM_PAGE.sub(rf"\1/{ITEM}", value)
            return _DAY.sub("January 4, 2027", _DATE.sub(NOW[:10], value))
        return value


def text(words: str) -> dict:
    return {"type": "text", "text": words, "styles": {}}


def mention(person: CustomUser) -> dict:
    return {
        "type": "mention",
        "props": {"userId": str(person.id), "userName": person.username},
    }


def paragraph(*parts) -> list[dict]:
    return [{"type": "paragraph", "props": {}, "content": list(parts), "children": []}]


@override_settings(
    SOCKETS_INTERNAL_URL=SOCKETS,
    SOCKETS_INTERNAL_SECRET="test-only-sockets-internal-secret",
    EMAIL_NOTIFICATIONS_ENABLED=True,
    WEBPUSH_MEDIA_BASE_URL="",
    TASK_REPEATS_ENABLED=True,
)
class NotificationWorld(HuddleMixin, _AppBase):
    """Mika, Aoi, their team and what they work on. One browser and one iPhone of Mika's can be
    told; `happen` runs an event and gives back what left the server for Mika."""

    def setUp(self):
        real_push_huddle = realtime_push.push_huddle
        super().setUp()
        self.push.side_effect = real_push_huddle
        self.mika = self.person(MIKA, "Mika")
        self.aoi = self.person(AOI, "Aoi")
        self.ren = self.person(REN, "Ren")
        self.team = self.new_team(TEAM, "Acme", self.mika, self.aoi, self.ren)
        self.dm = self.new_chat(DM, ChannelKind.DM, "", self.mika, self.aoi)
        ChannelDirectPair.objects.create(channel=self.dm, user_lo=MIKA, user_hi=AOI)
        self.group = self.new_chat(GROUP, ChannelKind.GM, "Design", self.mika, self.aoi, self.ren)
        self.many = self.new_chat(MANY, ChannelKind.MDM, "", self.mika, self.aoi, self.ren)
        self.project = self.new_project(PROJECT, "Website", "WEB", self.aoi)
        Channel.objects.filter(kind=ChannelKind.PM, project_id=PROJECT).delete()
        self.project_chat = self.new_chat(
            PROJECT_CHAT,
            ChannelKind.PM,
            "Website",
            self.aoi,
            self.mika,
            project=self.project,
            legacy_chat_id=PROJECT,
        )
        self.task = TaskMaster.objects.create(
            task_id=TASK,
            team=self.team,
            project=self.project,
            reporter=self.aoi,
            assignee=self.mika,
            title="Fix the login page",
            status="WIP",
            project_task_number=7,
        )
        self.card = Message.objects.create(
            id=fixed(32),
            channel=self.project_chat,
            sender=self.aoi,
            seq=1,
            body=paragraph(text("Fix the login page")),
            body_text="Fix the login page",
            task_id=TASK,
        )
        self.root = Message.objects.create(
            id=MIKAS_MESSAGE,
            channel=self.group,
            sender=self.mika,
            seq=1,
            body=paragraph(text("Which blue do we use?")),
            body_text="Which blue do we use?",
        )
        self.notes()
        self.new_ids_from()
        self.devices()
        self.catch()

    # -- who and where --

    def person(self, id, name) -> CustomUser:
        return CustomUser.objects.create_user(
            id=id,
            username=name,
            email=f"{name.lower()}@example.com",
            password=PASSWORD,
            is_email_verified=True,
            language="en",
        )

    def new_team(self, id, name, owner, *others) -> TeamMaster:
        team = TeamMaster.objects.create(
            team_id=id, team_name=name, team_email=f"{name.lower()}@example.com", owner=owner
        )
        for person in (owner, *others):
            TeamMembers.objects.create(team=team, attendee=person)
        return team

    def new_chat(self, id, kind, title, *people, **fields) -> Channel:
        chat = Channel.objects.create(
            id=id,
            team=self.team,
            kind=kind,
            title=title,
            owner=people[0],
            **{"is_private": True, **fields},
        )
        for person in people:
            ChannelMember.objects.create(channel=chat, user=person, role="member")
        return chat

    def new_project(self, id, name, code, owner) -> ProjectMaster:
        project = ProjectMaster.objects.create(
            project_id=id,
            team=self.team,
            project_name=name,
            code=code,
            owner=owner,
            project_system_user=owner,
        )
        for person in {owner, self.mika, self.aoi}:
            ProjectMembers.objects.create(team=self.team, project=project, attendee=person)
        return project

    def notes(self):
        PersonalNoteMaster.objects.create(
            note_id=MY_NOTE, team=self.team, owner=self.mika, title="Ideas for spring"
        )
        TaskNoteMaster.objects.create(
            note_id=TASK_NOTE,
            team=self.team,
            project=self.project,
            task=self.task,
            owner=self.mika,
            title="Login plan",
        )
        ChatNoteMaster.objects.create(
            note_id=CHAT_NOTE,
            team=self.team,
            owner=self.mika,
            chat_type=ChannelKind.GM,
            channel=self.group,
            is_thread=False,
            title="Colours",
            body=[],
        )
        for note_type, note_id in ((1, MY_NOTE), (2, TASK_NOTE), (3, CHAT_NOTE)):
            for person, role in ((self.mika, 1), (self.aoi, 2)):
                NotePermissionMaster.objects.create(
                    team=self.team, user=person, note_type=note_type, note_id=note_id, role_id=role
                )

    def new_ids_from(self):
        """Tasks made by an event get the same ids in every run."""
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_get_serial_sequence('origin_taskmaster', 'task_id')")
            self.sequence = cursor.fetchone()[0]
            cursor.execute(f"SELECT last_value FROM {self.sequence}")
            last = cursor.fetchone()[0]
        self.addCleanup(self._next_task_id, last)

    def _next_task_id(self, number):
        with connection.cursor() as cursor:
            cursor.execute("SELECT setval(%s, %s)", [self.sequence, number])

    def devices(self):
        self.browser = PushSubscription.objects.create(
            user=self.mika,
            endpoint="https://push.example.com/mika",
            p256dh="p",
            auth="a",
            user_agent=CHROME_MAC,
            device_id="browser-1",
        )
        client = self.sign_in("mika@example.com", PASSWORD)[0]
        self.register(client, calls=True)

    def as_(self, person):
        return self.as_user(person)

    # -- what leaves the server --

    def catch(self):
        self.web, self.phones, self.told = [], [], []
        for target, name, value in (
            (webpush_dispatch, "vapid_configured", lambda: True),
            (webpush_dispatch, "send_web_push", lambda **kw: self.web.append(kw)),
            (webpush_dispatch, "send_app_push", lambda **kw: self.phones.append(kw)),
            (webpush_dispatch, "app_badge_total", lambda *a, **k: 1),
            (webpush_dispatch, "unread_badge_total", lambda *a, **k: 1),
            (webpush_dispatch._executor, "submit", lambda fn, **kw: fn(**kw)),
            (webpush_dispatch._app_executor, "submit", lambda fn, **kw: fn(**kw)),
            (realtime_push.session, "post", self._sockets),
        ):
            patcher = mock.patch.object(target, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _sockets(self, url, data=b"", **_):
        self.told.append((url.removeprefix(SOCKETS), json.loads(data)))
        return SimpleNamespace(status_code=200, text="", json=dict)

    def relay(self, answer) -> None:
        """What genos-sockets sends for a write that came through it: the message to the chat, and
        each row of the feed to its person."""
        self.assertLess(answer.status_code, 300, answer.content)
        body = json.loads(answer.content)
        if "seq" in body and "channelId" in body:
            message = {k: v for k, v in body.items() if not k.startswith("_")}
            message.pop("nonMemberMentions", None)
            self.told.append((realtime_push.MESSAGE_PATH, {"event": "created", "message": message}))
        for row in body.get("_v3_activities") or body.get("activities") or []:
            self.told.append(
                (realtime_push.ACTIVITY_PATH, {"userId": row["recipientUserId"], "activity": row})
            )

    def relay_task_reaction(self, answer) -> None:
        """A reaction on a task comment is the one notification that genos-sockets still sends in
        its older shape, to everybody on the project (`task_comment_reaction_handlers`)."""
        self.assertEqual(answer.status_code, 201, answer.content)
        row = json.loads(answer.content)
        project, comment = int(row["projectId"]), int(row["comment_id"])
        who = {"userId": str(AOI), "userName": row["senderName"], "avatarImgPath": ""}
        reaction = {"emoji": row["reaction_emoji"], "sender": who, "tsSent": NOW}
        words = "".join(p.get("text", "") for p in row["commentBody"][0]["content"])
        self.told.append(
            (
                OLDER_PATH,
                {
                    "wsType": "activity",
                    "activityId": f"2-4-{project}-0-{row['task']}{comment}",
                    "activityType": 2,
                    "chatType": 4,
                    "chatId": project,
                    "chatName": row.get("projectName") or "",
                    "isThread": False,
                    "threadId": 0,
                    "messageId": comment,
                    "messageUniqueKey": f"{project}-{row['task']}",
                    "threadMessageUniqueKey": "",
                    "taskId": int(row["task"]),
                    "displayId": row.get("displayId"),
                    "projectId": project,
                    "projectName": row.get("projectName") or "",
                    "firstLineContent": words,
                    "latestReaction": reaction,
                    "senderId": row["commentSenderId"],
                    "senderName": row["senderName"],
                    "reactions": [{"id": int(row["reaction_id"]), **reaction}],
                    "tsSent": NOW,
                    "isRead": False,
                },
            )
        )

    def _live(self) -> list[dict]:
        """The live events that reach Mika's open page, by the names genos-sockets gives them."""
        events, mine = [], str(MIKA)
        for path, body in self.told:
            if body.get("userId") not in (None, mine):
                continue
            if path == realtime_push.ACTIVITY_PATH:
                events.append({"event": "activity.created", "data": body["activity"]})
            elif path in (realtime_push.MESSAGE_PATH, realtime_push.OWN_MESSAGE_PATH):
                if body["event"] == "created":
                    events.append({"event": "message.created", "data": body["message"]})
            elif path == realtime_push.HUDDLE_PATH:
                data = {k: v for k, v in body.items() if k != "event"}
                events.append({"event": body["event"], "data": data})
            elif path == OLDER_PATH:
                events.append({"event": "message", "data": body})
            elif path == realtime_push.HUDDLE_RING_PATH:
                events.append({"event": "huddle.ring", "data": {"huddleId": body["huddleId"]}})
        if any(event["event"].startswith("huddle.") for event in events):
            # The page reads this list to know who calls.
            answer = self.as_(self.mika).get("/api/v3/huddles/live/")
            events.insert(0, {"event": "huddles.read", "data": answer.json()})
        changed = [
            body.get("teamId") for path, body in self.told if path == realtime_push.INBOX_PATH
        ]
        for team_id in dict.fromkeys(changed):
            events.append(
                {
                    "event": "inbox.changed",
                    "data": {"teamId": team_id, "items": self._new_in_inbox(team_id)},
                }
            )
        return events

    def _new_in_inbox(self, team_id) -> list[dict]:
        """`inbox.changed` names the team, no item: the page reads that Inbox, and finds these."""
        if not TeamMembers.objects.filter(team_id=team_id, attendee=self.mika).exists():
            return []
        answer = self.as_(self.mika).get("/api/v2/inbox/", {"team_id": str(team_id)})
        return [r for r in answer.json()["data"]["items"] if r["itemId"] not in self.before]

    def happen(self, case_id: str) -> SimpleNamespace:
        """The event of this case, and what left the server for Mika because of it."""
        self.web.clear(), self.phones.clear(), self.told.clear()
        self.before = set(InboxItems.objects.values_list("item_id", flat=True))
        mails = set(EmailNotificationEvent.objects.values_list("pk", flat=True))
        self._next_task_id(NEW_TASK - 1)
        linked_app.app_runs(self.mika, "mac-1")
        with self.captureOnCommitCallbacks(execute=True):
            EVENTS[case_id](self)
        neat = Neat()
        live = neat(self._live())
        return SimpleNamespace(
            live=live,
            push=[neat(send["payload"]) for send in self.web],
            handed=[
                neat({k: v for k, v in body["card"].items() if k not in ("id", "apps")})
                for path, body in self.told
                if path == realtime_push.APP_CARD_PATH
            ],
            held=[{k: send[k] for k in ("ttl", "urgency") if k in send} for send in self.web],
            phone=[neat(self._opened(send)) for send in self.phones if self._shows(send)],
            email=[
                neat({"category": m.category, "title": m.title, "body": m.body, "url": m.url})
                for m in EmailNotificationEvent.objects.exclude(pk__in=mails)
                .filter(user=self.mika)
                .order_by("ts_created_at")
            ],
        )

    @staticmethod
    def _shows(send) -> bool:
        return "alert" in json.loads(send["payload"])["aps"]

    @staticmethod
    def _opened(send) -> dict:
        words = opened(send["payload"])
        for reply in ("reply", "commentReply"):
            if reply in words:
                words[reply] = {k: v for k, v in words[reply].items() if k not in ("pass", "id")}
        return words

    # -- where Mika is, and what they chose --

    @contextmanager
    def instead(self):
        """What happens in the block is undone after it."""
        cache.clear()
        with transaction.atomic():
            yield
            transaction.set_rollback(True)
        cache.clear()

    def works_in_genos(self, team_id=TEAM):
        """Genos is the active window of Mika's browser on a computer, with this team open."""
        answer = self.as_(self.mika).post(
            BEAT,
            {
                "device_id": "browser-1",
                "surface": "",
                "computer": True,
                "team_id": str(team_id),
                "all_teams": True,
            },
            format="json",
            HTTP_USER_AGENT=CHROME_MAC,
        )
        self.assertEqual(answer.status_code, 204)

    def works_in_another_team(self):
        self.new_team(OPEN_TEAM, "Book club", self.aoi, self.mika)
        self.works_in_genos(OPEN_TEAM)

    def chooses(self, **fields):
        NotificationPreference.objects.update_or_create(user=self.mika, defaults=fields)

    # -- what the others do --

    def says(self, person, chat, *parts, **more):
        words = " ".join(p["text"] if "text" in p else p["props"]["userName"] for p in parts)
        self.relay(
            self.as_(person).post(
                f"/api/v3/channels/{chat.id}/messages/",
                {"body": paragraph(*parts), "body_text": words, **more},
                format="json",
            )
        )

    def app_writes(self, tool, *, by=None, **args):
        """Claude, connected to Mika's (or `by`'s) account, uses one of its tools."""
        person = by or self.mika
        ctx = ToolContext(team_id=str(TEAM), user_id=str(person.id), surface="mcp")
        with acting_as(person, CLAUDE):
            return tool.run(args, ctx)

    def app_sends(self, chat, *parts):
        """Genos's own AI sends a message as Mika, who approved it (`chat_write.execute`)."""
        with acting_as(self.mika, message_via.ASSISTANT):
            sent = chat_messages.send_message(
                self.mika, chat.id, body=paragraph(*parts), body_text="Can you look at this?"
            )
        realtime_push.push_message(sent.message, realtime_push.CREATED)
        realtime_push.push_activities(sent.activities)

    def quietly(self, fn):
        """Something that has to be there before the event. What it sends does not count."""
        waiting = len(connection.run_on_commit)
        with self.captureOnCommitCallbacks(execute=True):
            made = fn()
        # Done: not once more with the event's own (`happen`).
        del connection.run_on_commit[waiting:]
        self.web.clear(), self.phones.clear(), self.told.clear()
        EmailNotificationEvent.objects.all().delete()
        return made

    def closes(self, actor):
        task = TaskMaster.objects.get(pk=TASK)
        task.status = "Closed"
        with acting_as(actor, None):
            task.save(update_fields=["status", "ts_updated_at"])

    def gives_task_to(self, person):
        TaskMaster.objects.filter(pk=TASK).update(assignee=person)

    def new_task(self) -> int:
        return TaskMaster.objects.create(
            task_id=TASK + 1,
            team=self.team,
            project=self.project,
            reporter=self.mika,
            assignee=self.mika,
            title="Write the text",
            status="Open",
            project_task_number=8,
        ).task_id

    def milestone(self):
        milestone = MilestoneMaster.objects.create(
            milestone_id=900401,
            team=self.team,
            project=self.project,
            title="Launch",
            reporter=self.aoi,
        )
        backing = ensure_backing_task(milestone)
        MilestoneAssignees.objects.create(team=self.team, milestone=milestone, user=self.mika)
        self.message_by(self.aoi, chat=self.project_chat, words="Launch", task_id=backing.task_id)
        return milestone

    def message_by(self, person, chat=None, words="The meeting is at three", **more) -> Message:
        chat = chat or self.group
        return Message.objects.create(
            id=fixed(33),
            channel=chat,
            sender=person,
            seq=90,
            body=paragraph(text(words)),
            body_text=words,
            **more,
        )

    def schedule(self, *, push=False, channel=None) -> MemberSchedule:
        return MemberSchedule.objects.create(
            id=fixed(42),
            user=self.mika,
            team=self.team,
            name="My day",
            job="my_day",
            frequency="daily",
            time_of_day="09:00",
            deliver_push=push,
            deliver_channel_id=channel.id if channel else None,
        )

    def request_of_mika(self) -> InboxItems:
        return InboxItems.objects.create(
            team=self.team,
            sender=self.mika,
            receiver=self.aoi,
            item_type=2,
            item_body=[],
            item_optionals={"project_id": PROJECT},
            request_status="pending",
        )

    def report(self, *, by, about, outcome) -> ContentReport:
        report = ContentReport.objects.create(
            team=self.team,
            reporter=by,
            reported_user=about,
            kind="message",
            item_key="x",
            reason="spam",
            audience="team",
            outcome=outcome,
        )
        copy = {"text": "Buy now", "sentAt": NOW}
        ContentReportText.objects.create(report=report, note="", item_copy=json.dumps(copy))
        return report

    def comments(self, person, *parts):
        self.relay(
            self.as_(person).post(
                "/api/v2/task/comment/",
                {
                    "task_id": TASK,
                    "sender_id": str(person.id),
                    "comment_body": paragraph(*parts),
                },
                format="json",
            )
        )

    def surface(self, person, surface_type, meta, *, comment=False, only_comment=False):
        """What genos-sockets asks for when a description or a note is saved with a mention, or a
        comment is left in one."""
        meta = {"firstLineContent": "Can you look at this?", "tsSent": NOW, **meta}
        body = {"surface_type": surface_type, "team_id": str(TEAM)}
        if only_comment:
            path = "surface-comment"
            body |= {"entity_key": "comment-participant:c1", "meta": meta}
        else:
            path = "surface"
            what = meta.get("noteId") or meta.get("taskId")
            kind = f"note:{meta['noteType']}" if "noteId" in meta else "task"
            body |= {
                "entity_key": "comment:c1" if comment else f"{kind}:{what}",
                "newly_mentioned_user_ids": [str(MIKA)],
                "meta": meta | ({"isComment": True} if comment else {}),
            }
        self.relay(self.as_(person).post(f"/api/v3/activities/{path}/", body, format="json"))


EVENTS: dict[str, Callable[[NotificationWorld], None]] = {}


def event(case_id: str):
    def add(fn):
        assert case_id not in EVENTS, case_id
        EVENTS[case_id] = fn
        return fn

    return add


def later(**delta):
    return timezone.now() + timedelta(**delta)
