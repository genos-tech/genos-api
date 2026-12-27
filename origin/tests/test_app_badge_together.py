"""The phone app's icon number, counted once for everyone a notification goes to (MIP-4149).

It was counted person by person, 13 queries each. `app_badge_totals` counts them together, and one
person is a group of one, so every rule `test_app_badge` pins for one person holds here too. These
tests are about the group: on random workspaces each gets the number the lists the app reads give
them (the old count was held to those lists, and they count one person at a time by their own
code), and the queries do not grow with the people.
"""

from __future__ import annotations

import base64
import json
import random
import uuid
from datetime import timedelta
from unittest import mock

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
    ChannelDirectPair,
    ChannelKind,
    ChannelMember,
    ReadCursor,
)
from origin.models.common.app_session_models import AppSession
from origin.models.common.content_report_models import UserBlock
from origin.models.common.inbox_models import InboxItems
from origin.models.common.notification_models import AppPushDevice
from origin.models.common.team_models import ExternalGrant, TeamMembers
from origin.models.note.chat_note_models import ChatNoteMaster
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.note.task_note_models import TaskNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services import app_badge, webpush_dispatch
from origin.tests.test_app_badge import _Account
from origin.tests.test_unread_badge import JOIN_TEAM, LOCMEM, _plans

User = get_user_model()


class _Group(_Account):
    def setUp(self):
        super().setUp()
        cache.clear()

    def person(self, *channels, teams=None, phones=0):
        user = User.objects.create_user(
            username=f"p-{uuid.uuid4().hex[:8]}",
            email=f"{uuid.uuid4().hex}@m4149.test",
            password=None,
        )
        for team in teams or (self.team_a,):
            TeamMembers.objects.create(team=team, attendee=user)
        for channel in channels:
            ChannelMember.objects.create(channel=channel, user=user)
        for _ in range(phones):
            self.sign_in(user)
        return user

    def sign_in(self, user, team=None):
        now = timezone.now()
        session = AppSession.objects.create(
            user=user,
            client_id="iphone",
            token_version=user.token_version,
            password_stamp="",
            held_hash="x",
            ts_created_at=now,
            ts_renewed_at=now,
            expires_at=now + timedelta(days=30),
        )
        return AppPushDevice.objects.create(
            user=user,
            session=session,
            token=uuid.uuid4().hex * 2,
            environment="sandbox",
            topic="dev.genosai.app",
            key=base64.b64encode(bytes(range(32))).decode(),
            language="en",
            team_id=(team or self.team_a).team_id,
        )

    def together(self, people, team=None):
        """Their numbers, part by part, in one count, after checking that each alone gets the
        same."""
        team = str((team or self.team_a).team_id)
        cache.clear()
        counted = app_badge._terms_for({str(user.id) for user in people}, team)
        alone = [app_badge.app_badge_terms(user.id, team) for user in people]
        self.assertEqual([counted.get(str(user.id)) for user in people], alone)
        return alone


class _World(_Group):
    """A workspace made by chance: every kind of chat, row and rule, for several people."""

    def build(self, seed):
        rng = random.Random(seed)
        some = lambda share: rng.random() < share  # noqa: E731
        people = [self.me] + [
            self.person(teams=(self.team_a, self.team_b) if some(0.5) else (self.team_a,))
            for _ in range(4)
        ]
        everyone = [*people, self.other]
        long_ago = timezone.now() - timedelta(days=200)

        projects = []
        for _ in range(3):
            project = ProjectMaster.objects.create(
                team=self.team_a,
                project_name=f"p-{uuid.uuid4().hex[:6]}",
                code=uuid.uuid4().hex[:4].upper(),
                owner=self.other,
                project_system_user=self.other,
                archived_at=timezone.now() if some(0.15) else None,
            )
            for user in [self.other, *(u for u in people if some(0.6))]:
                ProjectMembers.objects.create(team=self.team_a, project=project, attendee=user)
            projects.append(project)
        tasks = [
            self.task_of(
                rng.choice(projects),
                assignee=rng.choice(everyone),
                reporter=rng.choice(everyone),
                status="Closed" if some(0.2) else "WIP",
            )
            for _ in range(6)
        ]

        chats = []  # (channel, who is in it)
        for project in projects:
            channel = Channel.objects.get(project=project, kind=ChannelKind.PM)
            chats.append((channel, [u for u in people if some(0.8)]))
        for _ in range(12):
            kind = rng.choice((ChannelKind.DM, ChannelKind.GM, ChannelKind.MDM))
            team = self.team_b if some(0.25) else self.team_a
            channel = self.chat(kind, team=team, me_in=False)
            ChannelMember.objects.filter(channel=channel).delete()
            if kind == ChannelKind.DM:
                pair = [rng.choice(people), rng.choice(everyone)]
                lo, hi = sorted(user.id for user in pair)
                if ChannelDirectPair.objects.filter(user_lo=lo, user_hi=hi).exists():
                    channel.delete()
                    continue
                ChannelDirectPair.objects.create(channel=channel, user_lo=lo, user_hi=hi)
                members = list(dict.fromkeys(pair))
            else:
                members = [u for u in everyone if some(0.6)]
                if team == self.team_b and some(0.6):
                    self.share_again(channel)
            for user in members:
                ChannelMember.objects.create(
                    channel=channel,
                    user=user,
                    hidden_at=timezone.now() if some(0.1) else None,
                )
            if some(0.1):
                type(channel).objects.filter(pk=channel.pk).update(archived_at=timezone.now())
            chats.append((channel, members))

        messages = []
        for channel, members in chats:
            said = []
            for seq in range(1, rng.randint(1, 6)):
                root = rng.choice(said) if said and some(0.2) else None
                task = rng.choice(tasks) if channel.kind == ChannelKind.PM and some(0.4) else None
                message = self.say(
                    channel,
                    seq,
                    sender=rng.choice(everyone),
                    thread_root=root,
                    also_in_channel=root is not None and some(0.4),
                    deleted=some(0.1),
                    task=task,
                    metadata={"taskCommentId": seq} if task else {},
                )
                if some(0.2):
                    type(message).objects.filter(pk=message.pk).update(ts_sent_at=long_ago)
                said.append(message)
            messages += said
            for user in members:
                if said and some(0.5):
                    ReadCursor.objects.create(
                        user=user,
                        channel=channel,
                        last_read_message=rng.choice(said),
                        marked_unread_at=timezone.now() if some(0.2) else None,
                    )

        types = (
            ActivityType.THREAD_REPLY,
            ActivityType.REACTION,
            ActivityType.MENTION,
            ActivityType.TASK_ASSIGN,
            ActivityType.AI_APP,
            ActivityType.MESSAGE,
        )
        surfaces = self.notes_and_tasks(rng, projects, tasks, chats, everyone)
        rows = []
        for _ in range(90):
            what = {"recipient": rng.choice(people), "is_read": some(0.25)}
            if some(0.6) and messages:
                message = rng.choice(messages)
                what |= {"channel": message.channel, "message": message}
            else:
                surface, meta = rng.choice(surfaces)
                what |= {"surface_type": surface, "meta": meta}
            row = self.activity(rng.choice(types), **what)
            changes = {}
            if some(0.1):
                changes["ts_created_at"] = long_ago
            if some(0.15):
                changes["team"] = self.team_b
            if some(0.2):
                changes["actor"] = rng.choice(people)
            if changes:
                Activity.objects.filter(pk=row.pk).update(**changes)
            rows.append(row)

        for _ in range(40):
            item = self.inbox(
                rng.choice((0, 1, 2, 3, 6, 9, 10, 11)),
                receiver=rng.choice(people),
                team=self.team_b if some(0.2) else self.team_a,
                is_read=some(0.4),
                request_status=rng.choice(("pending", "approved", "rejected", "")),
                is_deleted=some(0.1),
                item_optionals={"kind": "core_trial_notice"} if some(0.1) else {},
            )
            if some(0.3):
                InboxItems.objects.filter(pk=item.pk).update(sender=rng.choice(people))
        for _ in range(8):
            question = self.question(rng.choice(tasks))
            type(question).objects.filter(pk=question.pk).update(decider=rng.choice(people))
        for _ in range(3):
            blocker, blocked = rng.sample(everyone, 2)
            UserBlock.objects.get_or_create(blocker=blocker, blocked=blocked)
        for user in people[1:]:
            if some(0.2):
                User.objects.filter(pk=user.pk).update(tier="pro")
            if some(0.2):
                TeamMembers.objects.filter(team=self.team_a, attendee=user).update(is_deleted=True)
        return people

    def share_again(self, channel):
        """`share`, for a second chat too: the two teams are connected once."""
        grant = ExternalGrant.objects.first()
        if grant is None:
            self.share(channel)
            return
        grant.pk = None
        grant._state.adding = True
        grant.object_id = str(channel.id)
        grant.save()

    def task_of(self, project, **kw):
        return TaskMaster.objects.create(team=self.team_a, project=project, title="t", **kw)

    def notes_and_tasks(self, rng, projects, tasks, chats, everyone):
        """`(surface type, meta)` of task bodies and notes, some of them no longer open to their
        reader."""
        surfaces = [(5, {"taskId": task.task_id}) for task in tasks] + [(5, {})]
        for _ in range(3):
            owner = rng.choice(everyone)
            personal = PersonalNoteMaster.objects.create(team=self.team_a, owner=owner, title="n")
            surfaces.append((6, {"noteId": personal.note_id}))
            of_task = TaskNoteMaster.objects.create(
                team=self.team_a, owner=owner, project=rng.choice(projects), title="n"
            )
            surfaces.append((7, {"noteId": of_task.note_id}))
            channel, _ = rng.choice(chats)
            of_chat = ChatNoteMaster.objects.create(
                team=self.team_a,
                owner=owner,
                channel=channel,
                chat_type=channel.kind,
                is_thread=False,
                title="n",
            )
            surfaces.append((8, {"noteId": of_chat.note_id}))
            for note_type, note in ((1, personal), (2, of_task), (3, of_chat)):
                NotePermissionMaster.objects.create(
                    team=self.team_a,
                    user=rng.choice(everyone),
                    note_type=note_type,
                    note_id=note.note_id,
                    role_id=3,
                )
        return surfaces


@override_settings(CACHES=LOCMEM, AGENT_QUESTIONS=True, REPORT_AND_BLOCK_ENABLED=True)
class EachGetsTheNumberTheirAppWouldShow(_World):
    def check(self, seed):
        people = self.build(seed)
        on_team = [
            u
            for u in people
            if u == self.me
            or TeamMembers.objects.filter(team=self.team_a, attendee=u, is_deleted=False).exists()
        ]
        counted = self.together(people)
        for user, terms in zip(people, counted):
            if user in on_team:
                self.assertEqual(terms, self.app_terms(user), f"seed {seed}")
        # Not a world where there is nothing to count.
        self.assertTrue(all(sum(t[part] for t in counted if t) for part in counted[0]))

    def test_with_no_history_window(self):
        with _plans(None):
            self.check(1)

    def test_with_a_history_window(self):
        with _plans(90):
            self.check(2)


@override_settings(CACHES=LOCMEM, AGENT_QUESTIONS=True, REPORT_AND_BLOCK_ENABLED=True)
class TheQueriesDoNotGrow(_Group):
    def add(self, room, project_chat, n):
        people = [self.person(room) for _ in range(n)]
        for user in people:
            # A mention in a note of their own, of each kind that is theirs to open.
            personal = PersonalNoteMaster.objects.create(team=self.team_a, owner=user, title="n")
            of_task = TaskNoteMaster.objects.create(team=self.team_a, owner=user, title="n")
            of_chat = ChatNoteMaster.objects.create(
                team=self.team_a,
                owner=user,
                channel=room,
                chat_type=room.kind,
                is_thread=False,
                title="n",
            )
            for surface, note in ((6, personal), (7, of_task), (8, of_chat)):
                self.activity(
                    ActivityType.MENTION,
                    recipient=user,
                    surface_type=surface,
                    meta={"noteId": note.note_id},
                )
            self.inbox(JOIN_TEAM, receiver=user)
            question = self.question(self.task())
            type(question).objects.filter(pk=question.pk).update(decider=user)
            question.task.assignee = user
            question.task.save(update_fields=["assignee"])
            self.activity(
                ActivityType.MENTION,
                recipient=user,
                surface_type=5,
                meta={"taskId": question.task_id},
            )
            # A comment in a project chat they are not in, on their own task.
            comment = self.say(
                project_chat,
                question.task_id,
                task=question.task,
                metadata={"taskCommentId": 1},
            )
            self.activity(
                ActivityType.MENTION, recipient=user, channel=project_chat, message=comment
            )
        UserBlock.objects.create(blocker=people[0], blocked=self.me)
        return people

    def queries(self, people):
        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            app_badge.app_badge_totals((user.id, self.team_a.team_id) for user in people)
        return len(ctx)

    def test_with_the_people(self):
        room, project_chat = self.chat(), self.chat(ChannelKind.PM, me_in=False)
        self.say(room, 1)
        few = self.add(room, project_chat, 2)
        many = few + self.add(room, project_chat, 10)
        for days in (None, 30):
            with self.subTest(days=days), _plans(days):
                self.assertEqual(self.queries(few), self.queries(many))
        terms = self.together(many)[3]
        self.assertEqual((terms["chats"], terms["items"], terms["questions"]), (1, 1, 1))
        self.assertGreater(terms["feed"], 0)


@override_settings(CACHES=LOCMEM)
class OneNotificationToMany(_Group):
    def setUp(self):
        super().setUp()
        self.room = self.chat()

    def send(self, fn, *args):
        """`{device pk: aps.badge}` of the phones told, and the calls that counted."""
        sent = []
        with (
            mock.patch.object(webpush_dispatch, "apns_configured", return_value=True),
            mock.patch.object(webpush_dispatch, "vapid_configured", return_value=True),
            mock.patch.object(
                webpush_dispatch, "send_app_push", side_effect=lambda **kw: sent.append(kw)
            ),
            mock.patch.object(
                webpush_dispatch._app_executor, "submit", side_effect=lambda f, **kw: f(**kw)
            ),
            mock.patch.object(app_badge, "_terms_for", side_effect=app_badge._terms_for) as counted,
        ):
            fn(*args)
        return {s["device_pk"]: json.loads(s["payload"])["aps"].get("badge") for s in sent}, counted

    def phone_of(self, user):
        return AppPushDevice.objects.get(user=user).pk

    def test_a_message(self):
        one, two = self.person(self.room, phones=1), self.person(self.room, phones=2)
        nowhere = self.person(self.room)
        self.inbox(JOIN_TEAM, receiver=two)
        message = self.say(self.room, 1)

        told, counted = self.send(
            webpush_dispatch.dispatch_push_for_message, message, [one.id, two.id, nowhere.id]
        )

        self.assertEqual(len(told), 3)
        self.assertEqual(told[self.phone_of(one)], 1)
        self.assertEqual(
            {told[d.pk] for d in AppPushDevice.objects.filter(user=two)},
            {2},
        )
        # Once, and not for the person with no phone.
        counted.assert_called_once()
        self.assertEqual(counted.call_args.args[0], {str(one.id), str(two.id)})

    def test_activities(self):
        one, two = self.person(self.room, phones=1), self.person(self.room, phones=1)
        self.inbox(JOIN_TEAM, receiver=one)
        message = self.say(self.room, 1)
        rows = [
            self.activity(ActivityType.MENTION, channel=self.room, message=message, recipient=user)
            for user in (one, two)
        ]

        told, counted = self.send(webpush_dispatch.dispatch_push_for_activities, rows)

        # The chat and the mention, and one's request.
        self.assertEqual(told, {self.phone_of(one): 3, self.phone_of(two): 2})
        counted.assert_called_once()

    def test_nothing_is_counted_when_nobody_has_a_phone(self):
        people = [self.person(self.room) for _ in range(3)]
        message = self.say(self.room, 1)

        _, counted = self.send(
            webpush_dispatch.dispatch_push_for_message, message, [user.id for user in people]
        )

        counted.assert_not_called()

    def test_phones_that_cannot_be_read_together_are_counted_one_by_one(self):
        people = [self.person(self.room, phones=1) for _ in range(2)]
        message = self.say(self.room, 1)

        with mock.patch.object(
            app_badge.app_push_devices, "reachable_of", side_effect=RuntimeError("timeout")
        ):
            told, _ = self.send(
                webpush_dispatch.dispatch_push_for_message, message, [user.id for user in people]
            )

        self.assertEqual(sorted(told.values()), [1, 1])

    def test_a_count_that_fails_costs_nobody_their_notification(self):
        people = [self.person(self.room, phones=1) for _ in range(2)]
        message = self.say(self.room, 1)

        with mock.patch.object(app_badge, "open_question_counts", side_effect=RuntimeError("x")):
            told, _ = self.send(
                webpush_dispatch.dispatch_push_for_message, message, [user.id for user in people]
            )

        self.assertEqual(list(told.values()), [None, None])
