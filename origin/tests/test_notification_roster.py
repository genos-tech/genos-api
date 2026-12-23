"""Thread reply and reaction notifications go to the chat's roster (`chat_member_rows`), as the
mention check and the plain-message fan-out do.

  * a group chat: its live member rows;
  * a project chat: the people on the project (a channel-member row alone is not one);
  * plus the readers of the task: the people who hold a task are told of a reply under its card
    (MIP-3054), and the author of a task comment is told of a reaction on it (MIP-1609), when
    they can open the task.
"""

from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import (
    Activity,
    ActivityType,
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
)
from origin.models.common.notification_models import (
    EmailNotificationEvent,
    NotificationPreference,
)
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services.v3_activity import (
    create_reaction_activity,
    create_thread_reply_activity,
    thread_participant_ids,
)
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()


class RosterBase(BaseAPITestCase):
    """`self.user` acts, `self.current` is on the roster, `self.former` is on the team only."""

    def setUp(self):
        super().setUp()
        self.current = self.user2
        self.former = self.teammate("former")

    def teammate(self, name):
        person = User.objects.create_user(
            username=name, email=f"{name}@example.com", password="pw12345!"
        )
        TeamMembers.objects.create(team=self.team, attendee=person)
        return person

    def message(self, sender, *, root=None, **extra):
        last = Message.objects.filter(channel=self.channel).order_by("-seq").first()
        return Message.objects.create(
            channel=self.channel,
            sender=sender,
            seq=(last.seq if last else 0) + 1,
            body=[],
            body_text="x",
            parent=root,
            thread_root=root,
            is_thread_reply=root is not None,
            **extra,
        )

    def told_of_reply(self, root):
        rows = create_thread_reply_activity(
            reply=self.message(self.user, root=root), parent=root, actor=self.user
        )
        return {str(r.recipient_id) for r in rows}

    def told_of_reaction(self, message):
        rows = create_reaction_activity(message=message, emoji="👍", actor=self.user)
        return {str(r.recipient_id) for r in rows}

    def ids(self, *people):
        return {str(p.id) for p in people}


class GroupBase(RosterBase):
    def setUp(self):
        super().setUp()
        self.channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Room", owner=self.user
        )
        for person in (self.user, self.current):
            ChannelMember.objects.create(channel=self.channel, user=person)
        ChannelMember.objects.create(channel=self.channel, user=self.former, is_deleted=True)


class GroupChatTests(GroupBase):
    def test_a_reply_is_told_to_the_writers_on_the_roster(self):
        root = self.message(self.former)
        self.message(self.current, root=root)

        self.assertEqual(self.told_of_reply(root), self.ids(self.current))

    def test_a_member_who_did_not_write_in_the_thread_is_not_a_participant(self):
        ChannelMember.objects.create(channel=self.channel, user=self.teammate("silent"))
        root = self.message(self.current)

        self.assertEqual(self.told_of_reply(root), self.ids(self.current))

    def test_a_reaction_is_told_to_a_sender_on_the_roster(self):
        self.assertEqual(self.told_of_reaction(self.message(self.current)), self.ids(self.current))
        self.assertEqual(self.told_of_reaction(self.message(self.former)), set())

    def test_the_roster_adds_no_query_to_finding_the_participants(self):
        root = self.message(self.current)
        reply = self.message(self.user, root=root)

        with CaptureQueriesContext(connection) as ctx:
            thread_participant_ids(reply=reply, parent=root, actor=self.user)

        self.assertEqual(len(ctx), 1)


class ProjectChatTests(RosterBase):
    """`self.holder` is the assignee of `self.task` and is not on the project."""

    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="P", owner=self.user, project_system_user=self.user
        )
        for person in (self.user, self.current):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=person)
        self.channel = Channel.objects.get(project_id=self.project.project_id, kind=ChannelKind.PM)
        self.holder = self.teammate("holder")
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="T",
            status="Open",
            assignee=self.holder,
            reporter=self.user,
        )

    def comment(self, sender, card):
        """A task comment as the project chat stores it."""
        return self.message(
            sender, root=card, task_id=self.task.task_id, metadata={"taskCommentId": 1}
        )

    def test_a_reply_is_told_to_the_writers_on_the_project(self):
        root = self.message(self.former)
        self.message(self.current, root=root)

        self.assertEqual(self.told_of_reply(root), self.ids(self.current))

    def test_a_channel_member_row_alone_is_not_the_roster(self):
        ChannelMember.objects.create(channel=self.channel, user=self.former)
        root = self.message(self.former)
        self.message(self.current, root=root)

        self.assertEqual(self.told_of_reply(root), self.ids(self.current))
        self.assertEqual(self.told_of_reaction(root), set())

    def test_a_reply_under_a_task_card_is_also_told_to_the_holders_of_the_task(self):
        card = self.message(self.user, task_id=self.task.task_id)
        self.message(self.former, root=card)
        self.message(self.current, root=card)

        self.assertEqual(self.told_of_reply(card), self.ids(self.current, self.holder))

    def test_a_holder_who_wrote_under_the_card_is_told_too(self):
        card = self.message(self.user, task_id=self.task.task_id)
        self.message(self.holder, root=card)

        self.assertEqual(self.told_of_reply(card), self.ids(self.holder))

    def test_a_reaction_is_told_to_a_sender_on_the_project(self):
        self.assertEqual(self.told_of_reaction(self.message(self.current)), self.ids(self.current))
        self.assertEqual(self.told_of_reaction(self.message(self.former)), set())

    def test_a_reaction_on_a_task_comment_is_told_to_an_author_who_can_open_the_task(self):
        card = self.message(self.user, task_id=self.task.task_id)

        for author, told in (
            (self.current, self.ids(self.current)),
            (self.holder, self.ids(self.holder)),
            (self.former, set()),
        ):
            with self.subTest(author=author.username):
                self.assertEqual(self.told_of_reaction(self.comment(author, card)), told)

    def test_a_reaction_on_a_reply_under_the_card_follows_the_chat(self):
        """Only the comment is the task's; what is typed under the card is the chat's, the line
        `activity_minimal_card.is_comment_row` draws too."""
        card = self.message(self.user, task_id=self.task.task_id)
        reply = self.message(self.holder, root=card, task_id=self.task.task_id)

        self.assertEqual(self.told_of_reaction(reply), set())


class EndpointTests(GroupBase):
    """The real send and reaction routes: the feed rows, the web push and the email outbox."""

    def setUp(self):
        super().setUp()
        for person in (self.current, self.former):
            # reactions are not emailed unless the member asks
            NotificationPreference.objects.create(
                user=person, category_settings={"email:reactions": True}
            )
        self.authenticate(self.user)

    def post(self, url, data):
        """(ids given an activity on the wire, ids pushed, ids emailed)"""
        pushed = set()

        def queue(**kw):
            pushed.add(str(kw["recipient_id"]))
            return True

        with (
            override_settings(EMAIL_NOTIFICATIONS_ENABLED=True),
            mock.patch("origin.services.webpush_dispatch.vapid_configured", return_value=True),
            mock.patch("origin.services.webpush_dispatch._queue_push", side_effect=queue),
            self.captureOnCommitCallbacks(execute=True),
        ):
            res = self.client.post(url, data, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        wire = {a["recipientUserId"] for a in res.json()["_v3_activities"]}
        emailed = {str(u) for u in EmailNotificationEvent.objects.values_list("user_id", flat=True)}
        return wire, pushed, emailed

    def recipients(self, kind):
        rows = Activity.objects.filter(activity_type=kind)
        return {str(u) for u in rows.values_list("recipient_id", flat=True)}

    def test_a_thread_reply(self):
        root = self.message(self.former)
        self.message(self.current, root=root)

        got = self.post(
            f"/api/v3/channels/{self.channel.id}/messages/",
            {"body": [{"type": "paragraph"}], "body_text": "news", "parent_id": str(root.id)},
        )

        roster = self.ids(self.current)
        self.assertEqual(got, (roster, roster, roster))
        self.assertEqual(self.recipients(ActivityType.THREAD_REPLY), roster)
        self.assertFalse(Activity.objects.filter(recipient=self.former).exists())

    def test_a_reaction(self):
        for sender, told in (
            (self.former, set()),
            (self.current, self.ids(self.current)),
        ):
            with self.subTest(sender=sender.username):
                message = self.message(sender)
                got = self.post(f"/api/v3/messages/{message.id}/reactions/", {"emoji": "👍"})
                self.assertEqual(got, (told, told, told))
                self.assertEqual(self.recipients(ActivityType.REACTION), told)
