"""The reporter of a task is told of its comments, like its assignee and collaborators (MIP-3054).

Three audiences left the reporter out. This file pins each of them, and the rules that must keep
holding once the reporter is in:

  * a task comment (`_participant_ids`): the assignee, the reporter and the collaborators, plus
    everyone who commented before;
  * a comment on the task body (`_task_stakeholders`, surface 5);
  * a reply under the task's card in the project chat (`thread_participant_ids`): until now only
    whoever had written in the thread, and the card's sender is whoever CREATED the task, which
    is not the reporter once the reporter has been changed;
  * on a milestone, every one of its assignees, not only the first (the backing task copies one);
  * a person who can no longer open the task is told nothing, whatever their role (MIP-1592);
  * someone @mentioned gets the mention and nothing more; the person who wrote it is told nothing.

`holders` below are the people the task's rows name: they are team members, not on the project, so
what lets them be told is the read rule itself (the assignee and the reporter can open the task).
"""

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import (
    Activity,
    ActivityType,
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
)
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.services import v3_activity
from origin.services.milestone_service import ensure_backing_task
from origin.services.task_collaborators import task_holder_ids
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()


def _user(name):
    return User.objects.create_user(username=name, email=f"{name}@example.com", password="pw12345!")


class Base(BaseAPITestCase):
    """self.user owns the project and writes the comments; `member` is on the project;
    `assignee` and `reporter` hold the task and are on the team only; `bystander` is on the team
    and holds nothing."""

    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Reporter",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.member = self.user2
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.member)
        self.assignee = _user("assignee")
        self.reporter = _user("reporter")
        self.bystander = _user("bystander")
        for person in (self.assignee, self.reporter, self.bystander):
            TeamMembers.objects.create(team=self.team, attendee=person)
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="T",
            status="Open",
            assignee=self.assignee,
            reporter=self.reporter,
        )
        self.channel = Channel.objects.get(project_id=self.project.project_id, kind=ChannelKind.PM)

    def card_for(self, task, sender=None, seq=1):
        """The task's card in the project chat; its sender is whoever created the task."""
        return Message.objects.create(
            channel=self.channel,
            sender=sender or self.user,
            seq=seq,
            body={"text": "task"},
            body_text="task",
            task_id=task.task_id,
        )

    def recipients(self, kind):
        rows = Activity.objects.filter(activity_type=kind).values_list("recipient_id", flat=True)
        return {str(r) for r in rows}

    def leave_team(self, person):
        TeamMembers.objects.filter(team=self.team, attendee=person).update(is_deleted=True)
        ProjectMembers.objects.filter(attendee=person).delete()


class TaskCommentTests(Base):
    def setUp(self):
        super().setUp()
        self.card_for(self.task)
        self.authenticate(self.user)

    def comment(self, task=None, *, sender=None, mention=()):
        task = task or self.task
        sender = sender or self.user
        content = [{"type": "text", "text": "hello"}]
        for uid in mention:
            content.append({"type": "mention", "props": {"userId": str(uid)}})
        return self.client.post(
            "/api/v2/task/comment/",
            {
                "task_id": task.task_id,
                "project_id": self.project.project_id,
                "sender_id": str(sender.id),
                "comment_body": [{"type": "paragraph", "content": content}],
            },
            format="json",
        )

    def test_the_reporter_is_told_of_a_comment_they_did_not_write(self):
        # The reporter is not the assignee, a collaborator or an earlier commenter.
        self.assertEqual(self.comment().status_code, 201)

        got = self.recipients(ActivityType.THREAD_REPLY)
        self.assertIn(str(self.reporter.id), got)
        self.assertIn(str(self.assignee.id), got)  # as before
        self.assertNotIn(str(self.bystander.id), got)  # holds nothing

    def test_a_reporter_who_is_also_mentioned_gets_the_mention_and_nothing_more(self):
        self.assertEqual(self.comment(mention=[self.reporter.id]).status_code, 201)

        self.assertIn(str(self.reporter.id), self.recipients(ActivityType.MENTION))
        self.assertNotIn(str(self.reporter.id), self.recipients(ActivityType.THREAD_REPLY))
        self.assertEqual(Activity.objects.filter(recipient_id=self.reporter.id).count(), 1)

    def test_the_reporter_is_not_told_of_their_own_comment(self):
        self.authenticate(self.reporter)

        self.assertEqual(self.comment(sender=self.reporter).status_code, 201)

        got = self.recipients(ActivityType.THREAD_REPLY)
        self.assertNotIn(str(self.reporter.id), got)
        self.assertIn(str(self.assignee.id), got)

    def test_a_reporter_who_left_the_team_is_told_nothing(self):
        self.leave_team(self.reporter)

        self.assertEqual(self.comment().status_code, 201)

        self.assertNotIn(str(self.reporter.id), self.recipients(ActivityType.THREAD_REPLY))
        self.assertIn(str(self.assignee.id), self.recipients(ActivityType.THREAD_REPLY))

    def test_a_reporter_who_is_also_the_assignee_is_told_once(self):
        self.task.reporter = self.assignee
        self.task.save()

        self.comment()

        rows = Activity.objects.filter(
            activity_type=ActivityType.THREAD_REPLY, recipient_id=self.assignee.id
        )
        self.assertEqual(rows.count(), 1)


class MilestoneTests(Base):
    """A milestone's backing task copies only its first assignee."""

    def setUp(self):
        super().setUp()
        self.first = self.member
        self.second = _user("second")
        TeamMembers.objects.create(team=self.team, attendee=self.second)
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.second)
        self.milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="Launch", reporter=self.reporter
        )
        self.backing = ensure_backing_task(self.milestone)
        # `second` is the milestone's one assignee (MIP-4385); the task row still names
        # `first`, as a row written by an older release can. Both are who it is for.
        MilestoneAssignees.objects.create(
            team=self.team, milestone=self.milestone, user=self.second
        )
        self.backing.assignee = self.first
        self.backing.reporter = self.reporter
        self.backing.save()
        self.card_for(self.backing)

    def test_every_assignee_and_the_reporter_hold_the_milestone(self):
        self.assertEqual(
            task_holder_ids(self.backing.task_id),
            {str(self.first.id), str(self.second.id), str(self.reporter.id)},
        )

    def test_a_comment_reaches_every_assignee_and_the_reporter(self):
        self.authenticate(self.user)
        res = self.client.post(
            "/api/v2/task/comment/",
            {
                "task_id": self.backing.task_id,
                "project_id": self.project.project_id,
                "sender_id": str(self.user.id),
                "comment_body": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "hi"}]}
                ],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)

        got = self.recipients(ActivityType.THREAD_REPLY)
        self.assertEqual(got, {str(self.first.id), str(self.second.id), str(self.reporter.id)})

    def test_a_body_comment_reaches_every_assignee_and_the_reporter(self):
        rows = v3_activity.create_surface_comment_activities(
            team_id=self.team.team_id,
            actor=self.user,
            surface_type=v3_activity.SURFACE_TASK_BODY,
            entity_key="body-comment-m",
            meta={"taskId": self.backing.task_id},
        )
        self.assertEqual(
            {str(a.recipient_id) for a in rows},
            {str(self.first.id), str(self.second.id), str(self.reporter.id)},
        )

    def test_a_deleted_milestone_adds_no_assignees(self):
        MilestoneMaster.objects.filter(pk=self.milestone.pk).update(is_deleted=True)
        self.assertEqual(
            task_holder_ids(self.backing.task_id), {str(self.first.id), str(self.reporter.id)}
        )


class TaskBodyCommentTests(Base):
    def rows(self, actor=None):
        return v3_activity.create_surface_comment_activities(
            team_id=self.team.team_id,
            actor=actor or self.user,
            surface_type=v3_activity.SURFACE_TASK_BODY,
            entity_key="body-comment-1",
            meta={"taskId": self.task.task_id},
        )

    def test_the_reporter_is_told_of_a_body_comment(self):
        self.assertEqual(
            {str(a.recipient_id) for a in self.rows()},
            {str(self.assignee.id), str(self.reporter.id)},
        )

    def test_the_reporter_is_not_told_of_their_own_body_comment(self):
        self.assertEqual(
            {str(a.recipient_id) for a in self.rows(actor=self.reporter)},
            {str(self.assignee.id)},
        )

    def test_a_reporter_who_left_the_team_is_told_nothing(self):
        self.leave_team(self.reporter)
        self.assertEqual({str(a.recipient_id) for a in self.rows()}, {str(self.assignee.id)})


class PmThreadReplyTests(Base):
    """A reply typed under the task's card in the project chat."""

    def setUp(self):
        super().setUp()
        # The task was created by self.user: that is the card's sender, not the reporter.
        self.card = self.card_for(self.task, sender=self.user)

    def reply(self, sender, seq=2, root=None):
        root = root or self.card
        return Message.objects.create(
            channel=self.channel,
            sender=sender,
            seq=seq,
            body={"text": "r"},
            body_text="r",
            parent=root,
            thread_root=root,
            is_thread_reply=True,
            task_id=root.task_id,
        )

    def told(self, reply, root=None):
        rows = v3_activity.create_thread_reply_activity(
            reply=reply, parent=root or self.card, actor=reply.sender
        )
        return {str(r.recipient_id) for r in rows}

    def test_the_reporter_is_told_of_a_reply_though_they_never_wrote_in_the_thread(self):
        got = self.told(self.reply(self.member))

        self.assertIn(str(self.reporter.id), got)
        self.assertIn(str(self.assignee.id), got)
        self.assertIn(str(self.user.id), got)  # the card's sender: a participant, as before
        self.assertNotIn(str(self.bystander.id), got)
        self.assertNotIn(str(self.member.id), got)  # the one who wrote it

    def test_the_reporter_is_not_told_of_their_own_reply(self):
        got = self.told(self.reply(self.reporter))

        self.assertNotIn(str(self.reporter.id), got)
        self.assertIn(str(self.assignee.id), got)

    def test_a_reporter_who_left_the_team_is_told_nothing(self):
        self.leave_team(self.reporter)

        self.assertNotIn(str(self.reporter.id), self.told(self.reply(self.member)))

    def test_the_collaborators_of_the_task_are_told_too(self):
        self.task.collaborators.set([self.bystander])
        # A collaborator who is not on the project cannot open the task: not told (MIP-1567).
        self.assertNotIn(str(self.bystander.id), self.told(self.reply(self.member)))
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.bystander)
        self.assertIn(str(self.bystander.id), self.told(self.reply(self.member, seq=3)))

    def test_a_reply_under_a_message_that_is_not_a_task_card_tells_only_the_thread(self):
        plain = Message.objects.create(
            channel=self.channel,
            sender=self.user,
            seq=5,
            body={"text": "plain"},
            body_text="plain",
        )
        got = self.told(self.reply(self.member, seq=6, root=plain), root=plain)

        self.assertEqual(got, {str(self.user.id)})

    def test_a_group_chat_thread_is_untouched(self):
        gm = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="G", owner=self.user)
        for person in (self.user, self.member):
            ChannelMember.objects.create(channel=gm, user=person)
        root = Message.objects.create(
            channel=gm, sender=self.user, seq=1, body={"text": "x"}, body_text="x"
        )
        reply = Message.objects.create(
            channel=gm,
            sender=self.member,
            seq=2,
            body={"text": "y"},
            body_text="y",
            parent=root,
            thread_root=root,
            is_thread_reply=True,
        )
        self.assertEqual(self.told(reply, root=root), {str(self.user.id)})


class HolderIdsTests(Base):
    def test_it_is_the_assignee_the_reporter_and_the_collaborators(self):
        self.task.collaborators.set([self.member])
        self.assertEqual(
            task_holder_ids(self.task.task_id),
            {str(self.assignee.id), str(self.reporter.id), str(self.member.id)},
        )

    def test_a_task_with_no_reporter_or_assignee_has_only_its_collaborators(self):
        bare = TaskMaster.objects.create(
            team=self.team, project=self.project, title="B", status="Open"
        )
        bare.collaborators.set([self.member])
        self.assertEqual(task_holder_ids(bare.task_id), {str(self.member.id)})

    def test_a_missing_task_has_none(self):
        self.assertEqual(task_holder_ids(None), set())
        self.assertEqual(task_holder_ids(10**9), set())

    def test_the_number_of_queries_does_not_grow_with_the_people(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                task_holder_ids(self.task.task_id)
            return len(ctx)

        self.task.collaborators.set([self.member])
        one = count()
        self.task.collaborators.set([self.member, *[_user(f"c{i}") for i in range(5)]])
        self.assertEqual(count(), one)
