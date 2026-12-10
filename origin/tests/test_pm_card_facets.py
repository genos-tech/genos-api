"""`GET /api/v3/channels/{id}/card-facets/`: what the project chat's filter reads (MIP-3053).

Pinned here:
  * who may ask (a member of the project chat; 404 to anyone else, 400 for a chat that is not a
    project chat) and that it never names a task the chat's cards do not (another project's task,
    a task with no live card, a deleted task);
  * each way a person is involved in a task, one at a time, and that two people get their own
    `mine` over the same cards;
  * the fields of each task, and the status it reads as under a closed parent or milestone;
  * the number of queries does not grow with the number of cards.
"""

import uuid

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import (
    Activity,
    ActivityType,
    Channel,
    ChannelKind,
    ChannelMember,
    Message,
)
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services.milestone_service import ensure_backing_task
from origin.services.pm_card_facets import card_facets
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()


def _user(name):
    return User.objects.create_user(username=name, email=f"{name}@example.com", password="pw12345!")


class Base(BaseAPITestCase):
    """`self.user` (the viewer) and `self.other` are on the project; `self.outsider` is on the team
    only; `self.maker` creates the tasks and writes their cards."""

    def setUp(self):
        super().setUp()
        self.project = ProjectMaster.objects.create(
            team=self.team, project_name="Facets", owner=self.user, project_system_user=self.user
        )
        self.other = self.user2
        self.maker = _user("maker")
        self.outsider = _user("outsider")
        TeamMembers.objects.create(team=self.team, attendee=self.maker)
        TeamMembers.objects.create(team=self.team, attendee=self.outsider)
        for person in (self.user, self.other, self.maker):
            ProjectMembers.objects.create(team=self.team, project=self.project, attendee=person)
        self.channel = Channel.objects.get(project_id=self.project.project_id, kind=ChannelKind.PM)
        self._seq = 0
        self.authenticate(self.user)

    def task(self, title="T", *, project=None, card=True, **fields):
        fields.setdefault("status", "Open")
        task = TaskMaster.objects.create(
            team=self.team, project=project or self.project, title=title, **fields
        )
        if card:
            self.card(task)
        return task

    def card(self, task, channel=None):
        self._seq += 1
        return Message.objects.create(
            channel=channel or self.channel,
            sender=self.maker,
            seq=self._seq,
            body={"text": task.title},
            body_text=task.title,
            task_id=task.task_id,
        )

    def reply(self, card, sender, text="r"):
        self._seq += 1
        return Message.objects.create(
            channel=self.channel,
            sender=sender,
            seq=self._seq,
            body={"text": text},
            body_text=text,
            parent=card,
            thread_root=card,
            is_thread_reply=True,
        )

    def get(self, channel=None):
        channel = channel or self.channel
        return self.client.get(f"/api/v3/channels/{channel.id}/card-facets/")

    def facets(self):
        res = self.get()
        self.assertEqual(res.status_code, 200, res.content)
        return {f["taskId"]: f for f in res.json()["facets"]}


class AccessTests(Base):
    def test_a_member_gets_the_facets_of_the_cards(self):
        task = self.task()
        self.assertEqual(set(self.facets()), {task.task_id})

    def test_someone_not_on_the_project_gets_a_404(self):
        self.task()
        self.authenticate(self.outsider)
        self.assertEqual(self.get().status_code, 404)

    def test_an_unknown_chat_is_a_404(self):
        res = self.client.get(f"/api/v3/channels/{uuid.uuid4()}/card-facets/")
        self.assertEqual(res.status_code, 404)

    def test_a_chat_that_is_not_a_project_chat_is_a_400(self):
        gm = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="G", owner=self.user)
        ChannelMember.objects.create(channel=gm, user=self.user, role="owner")
        self.assertEqual(self.get(gm).status_code, 400)

    def test_the_service_gives_nothing_to_someone_who_does_not_read_the_project(self):
        # Behind the view's own 404: the facts and the chat's cards agree on who reads them.
        self.task()
        self.assertEqual(card_facets(self.channel, self.outsider), [])
        self.assertEqual(len(card_facets(self.channel, self.user)), 1)

    def test_a_chat_tied_to_no_project_has_no_facets(self):
        gm = Channel.objects.create(team=self.team, kind=ChannelKind.GM, title="G", owner=self.user)
        self.assertEqual(card_facets(gm, self.user), [])

    def test_it_needs_a_signed_in_caller(self):
        self.unauthenticate()
        self.assertIn(self.get().status_code, (401, 403))


class WhichTasksTests(Base):
    def test_only_tasks_with_a_live_card_in_this_chat(self):
        shown = self.task("shown")
        self.task("no card", card=False)
        gone = self.task("deleted card")
        Message.objects.filter(task_id=gone.task_id).update(deleted_at=timezone.now())
        # A reply that merely carries a task id is not a card.
        reply_only = self.task("reply only", card=False)
        self.reply(Message.objects.get(task_id=shown.task_id, is_thread_reply=False), self.maker)
        Message.objects.filter(is_thread_reply=True).update(task_id=reply_only.task_id)

        self.assertEqual(set(self.facets()), {shown.task_id})

    def test_a_deleted_task_is_left_out(self):
        gone = self.task("gone", is_deleted=True)
        self.assertNotIn(gone.task_id, self.facets())

    def test_a_task_of_another_project_is_left_out_although_it_has_a_card_here(self):
        elsewhere = ProjectMaster.objects.create(
            team=self.team, project_name="Else", owner=self.user, project_system_user=self.user
        )
        stray = self.task("stray", project=elsewhere, card=False)
        self.card(stray)  # a card left in this chat by a move that did not carry it
        mine = self.task("mine")
        self.assertEqual(set(self.facets()), {mine.task_id})

    def test_a_chat_with_no_cards_is_an_empty_list(self):
        self.assertEqual(self.get().json(), {"facets": []})


class InvolvementTests(Base):
    """One way of being involved at a time; the rest of the people stay uninvolved."""

    def mine(self, task):
        return self.facets()[task.task_id]["mine"]

    def test_a_task_that_involves_nobody_is_not_mine(self):
        task = self.task(assignee=self.other, reporter=self.maker)
        self.assertEqual(self.mine(task), [])

    def test_assignee(self):
        self.assertEqual(self.mine(self.task(assignee=self.user)), ["assignee"])

    def test_reporter(self):
        self.assertEqual(self.mine(self.task(reporter=self.user)), ["reporter"])

    def test_collaborator(self):
        task = self.task()
        task.collaborators.set([self.user])
        self.assertEqual(self.mine(task), ["collaborator"])

    def test_a_second_assignee_of_a_milestone_is_an_assignee(self):
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="M", reporter=self.maker
        )
        backing = ensure_backing_task(milestone)
        backing.assignee = self.other  # the backing task copies only the first assignee
        backing.save()
        for person in (self.other, self.user):
            MilestoneAssignees.objects.create(team=self.team, milestone=milestone, user=person)
        self.card(backing)
        self.assertEqual(self.mine(backing), ["assignee"])

    def test_a_deleted_milestones_assignee_is_not(self):
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="M", reporter=self.maker
        )
        backing = ensure_backing_task(milestone)
        MilestoneAssignees.objects.create(team=self.team, milestone=milestone, user=self.user)
        MilestoneMaster.objects.filter(pk=milestone.pk).update(is_deleted=True)
        self.card(backing)
        self.assertEqual(self.mine(backing), [])

    def test_a_task_comment_makes_me_a_commenter(self):
        task = self.task()
        TaskComments.objects.create(
            task=task, sender=self.user, comment_id=1, comment_body=[], is_deleted=False
        )
        self.assertEqual(self.mine(task), ["commenter"])

    def test_a_deleted_comment_does_not(self):
        task = self.task()
        TaskComments.objects.create(
            task=task, sender=self.user, comment_id=1, comment_body=[], is_deleted=True
        )
        self.assertEqual(self.mine(task), [])

    def test_somebody_elses_comment_does_not(self):
        task = self.task()
        TaskComments.objects.create(
            task=task, sender=self.other, comment_id=1, comment_body=[], is_deleted=False
        )
        self.assertEqual(self.mine(task), [])

    def test_a_reply_under_the_card_makes_me_a_commenter(self):
        task = self.task()
        self.reply(Message.objects.get(task_id=task.task_id, is_thread_reply=False), self.user)
        self.assertEqual(self.mine(task), ["commenter"])

    def test_somebody_elses_reply_does_not(self):
        task = self.task()
        self.reply(Message.objects.get(task_id=task.task_id, is_thread_reply=False), self.other)
        self.assertEqual(self.mine(task), [])

    def test_a_deleted_reply_does_not(self):
        task = self.task()
        r = self.reply(Message.objects.get(task_id=task.task_id, is_thread_reply=False), self.user)
        Message.objects.filter(pk=r.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.mine(task), [])

    def test_a_mention_in_a_reply_under_the_card(self):
        task = self.task()
        r = self.reply(Message.objects.get(task_id=task.task_id, is_thread_reply=False), self.other)
        Activity.objects.create(
            team=self.team,
            recipient=self.user,
            actor=self.other,
            activity_type=ActivityType.MENTION,
            channel=self.channel,
            message=r,
        )
        self.assertEqual(self.mine(task), ["mentioned"])

    def test_the_cards_own_mention_is_not_a_mention(self):
        # A task's card @-mentions its assignee; that is the assignee role, not "mentioned".
        task = self.task()
        card = Message.objects.get(task_id=task.task_id, is_thread_reply=False)
        Activity.objects.create(
            team=self.team,
            recipient=self.user,
            actor=self.maker,
            activity_type=ActivityType.MENTION,
            channel=self.channel,
            message=card,
        )
        self.assertEqual(self.mine(task), [])

    def test_a_mention_in_the_description_as_a_number_or_a_numeric_string(self):
        by_number = self.task("n")
        by_string = self.task("s")
        for task, value in ((by_number, by_number.task_id), (by_string, str(by_string.task_id))):
            Activity.objects.create(
                team=self.team,
                recipient=self.user,
                actor=self.other,
                activity_type=ActivityType.MENTION,
                surface_type=5,
                meta={"taskId": value},
            )
        facets = self.facets()
        self.assertEqual(facets[by_number.task_id]["mine"], ["mentioned"])
        self.assertEqual(facets[by_string.task_id]["mine"], ["mentioned"])

    def test_somebody_elses_mention_does_not(self):
        task = self.task()
        Activity.objects.create(
            team=self.team,
            recipient=self.other,
            actor=self.maker,
            activity_type=ActivityType.MENTION,
            surface_type=5,
            meta={"taskId": task.task_id},
        )
        self.assertEqual(self.mine(task), [])

    def test_a_mention_in_another_team_does_not_count(self):
        task = self.task()
        other_team = TeamMaster.objects.create(team_name="Other", owner=self.user)
        Activity.objects.create(
            team=other_team,
            recipient=self.user,
            actor=self.other,
            activity_type=ActivityType.MENTION,
            surface_type=5,
            meta={"taskId": task.task_id},
        )
        self.assertEqual(self.mine(task), [])

    def test_several_ways_are_listed_in_a_fixed_order(self):
        task = self.task(assignee=self.user, reporter=self.user)
        task.collaborators.set([self.user])
        self.reply(Message.objects.get(task_id=task.task_id, is_thread_reply=False), self.user)
        self.assertEqual(self.mine(task), ["assignee", "reporter", "collaborator", "commenter"])

    def test_two_people_get_their_own_mine_over_the_same_cards(self):
        task = self.task(assignee=self.user, reporter=self.other)
        self.assertEqual(self.facets()[task.task_id]["mine"], ["assignee"])
        self.authenticate(self.other)
        self.assertEqual(self.facets()[task.task_id]["mine"], ["reporter"])


class FieldsTests(Base):
    def test_the_fields_of_a_task(self):
        task = self.task(
            "Fields",
            status="WIP",
            priority="High",
            effort_level="Low",
            tags=[
                {"tagName": "bugfix", "tagColor": "#8e23ff"},
                {"tagName": "ui", "tagColor": "#00ffff"},
            ],
            assignee=self.other,
            due_date="2026-12-31",
        )
        got = self.facets()[task.task_id]
        self.assertEqual(
            {k: v for k, v in got.items() if k != "mine"},
            {
                "taskId": task.task_id,
                "isMilestone": False,
                "status": "WIP",
                "customStatusId": None,
                "effectiveStatus": "WIP",
                "priority": "High",
                "effortLevel": "Low",
                "tags": ["bugfix", "ui"],
                "milestoneId": None,
                "sprintId": None,
                "assigneeIds": [str(self.other.id)],
                "dueDate": "2026-12-31",
            },
        )

    def test_tags_are_names_whatever_else_the_tag_rows_carry(self):
        task = self.task(
            tags=[{"tagName": "a"}, {"tagColor": "#fff"}, {"tagName": ""}, "stray", None]
        )
        self.assertEqual(self.facets()[task.task_id]["tags"], ["a"])

    def test_a_task_with_nothing_set_has_empty_values(self):
        task = self.task()
        got = self.facets()[task.task_id]
        self.assertEqual(got["tags"], [])
        self.assertEqual(got["assigneeIds"], [])
        self.assertIsNone(got["dueDate"])
        self.assertIsNone(got["priority"])

    def test_a_milestone_lists_every_assignee_not_only_the_first(self):
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="M", reporter=self.maker
        )
        backing = ensure_backing_task(milestone)
        backing.assignee = self.other  # the backing task copies only the first assignee
        backing.save()
        for person in (self.other, self.user, self.maker):
            MilestoneAssignees.objects.create(team=self.team, milestone=milestone, user=person)
        self.card(backing)
        self.assertEqual(
            self.facets()[backing.task_id]["assigneeIds"],
            [str(self.other.id), str(self.user.id), str(self.maker.id)],
        )

    def test_a_deleted_milestones_assignees_are_not_listed(self):
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="M", reporter=self.maker
        )
        backing = ensure_backing_task(milestone)
        MilestoneAssignees.objects.create(team=self.team, milestone=milestone, user=self.user)
        MilestoneMaster.objects.filter(pk=milestone.pk).update(is_deleted=True)
        self.card(backing)
        # Only the backing task's own assignee (the reporter, by default) is left.
        self.assertEqual(self.facets()[backing.task_id]["assigneeIds"], [str(self.maker.id)])

    def test_a_milestone_is_marked(self):
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="M", reporter=self.maker
        )
        backing = ensure_backing_task(milestone)
        self.card(backing)
        self.assertTrue(self.facets()[backing.task_id]["isMilestone"])


class EffectiveStatusTests(Base):
    def test_a_task_under_a_closed_parent_reads_closed_and_keeps_its_own_status(self):
        parent = self.task("parent", status="Closed")
        child = self.task("child", status="Open", parent_task_id=parent.task_id)
        got = self.facets()[child.task_id]
        self.assertEqual(got["status"], "Open")
        self.assertEqual(got["effectiveStatus"], "Closed")

    def test_a_task_under_a_closed_milestone_reads_closed(self):
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="M", reporter=self.maker, status="Closed"
        )
        backing = ensure_backing_task(milestone)
        backing.status = "Closed"
        backing.save()
        child = self.task(
            "child", status="WIP", milestone=milestone, parent_task_id=backing.task_id
        )
        self.assertEqual(self.facets()[child.task_id]["effectiveStatus"], "Closed")

    def test_a_task_of_an_open_parent_reads_its_own_status(self):
        parent = self.task("parent", status="Open")
        child = self.task("child", status="WIP", parent_task_id=parent.task_id)
        self.assertEqual(self.facets()[child.task_id]["effectiveStatus"], "WIP")

    def test_a_closed_task_under_a_rejected_parent_stays_closed(self):
        parent = self.task("parent", status="Rejected")
        child = self.task("child", status="Closed", parent_task_id=parent.task_id)
        self.assertEqual(self.facets()[child.task_id]["effectiveStatus"], "Closed")

    def test_a_parent_without_a_card_still_decides(self):
        parent = self.task("parent", status="Closed", card=False)
        child = self.task("child", status="Open", parent_task_id=parent.task_id)
        self.assertEqual(self.facets()[child.task_id]["effectiveStatus"], "Closed")


class QueryCountTests(Base):
    def count(self):
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.get().status_code, 200)
        return len(ctx)

    def populate(self, n, start=0):
        for i in range(n):
            task = self.task(f"t{start + i}", assignee=self.user, reporter=self.other)
            task.collaborators.set([self.user])
            self.reply(Message.objects.get(task_id=task.task_id, is_thread_reply=False), self.user)

    def test_the_number_of_queries_does_not_grow_with_the_cards(self):
        self.populate(2)
        few = self.count()
        self.populate(25, start=2)
        self.assertEqual(self.count(), few)
