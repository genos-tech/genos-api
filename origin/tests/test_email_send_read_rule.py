"""The notification email tick applies the activity read rule at send time (MIP-3559).

A row waits in the outbox before it is sent, so `email_notify_tick` asks again whether the person
can open what the row is about (`services/email_send_access`). Each test writes its rows through
the real producers, changes (or keeps) the person's access, and runs the tick.

`self.user` writes. From `Cards`: `self.member` and `self.user2` are on the team and not on the
project, `self.colleague` is on the project, `self.assignee` is not on the project and is the
assignee of `self.held`.
"""

from __future__ import annotations

from io import StringIO
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from origin.models.chat.unified_models import Channel, ChannelKind, ChannelMember, Message
from origin.models.common.inbox_models import InboxItems
from origin.models.common.notification_models import (
    EmailNotificationEvent,
    NotificationPreference,
)
from origin.models.common.team_models import TeamMembers
from origin.models.note.common_note_models import NotePermissionMaster
from origin.models.note.personal_note_models import PersonalNoteMaster
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskComments, TaskMaster
from origin.services import note_delete, task_card_move, v3_activity
from origin.services.channel_delete import HARD, delete_group_chat
from origin.services.email_enqueue import enqueue_email_for_inbox_item, enqueue_email_to_user
from origin.services.webpush_dispatch import schedule_push_for_activities
from origin.tests.test_nonmember_mention_card import (
    COMMENT,
    COMMENT_TEXT,
    MINIMAL_URL,
    Cards,
    comment_body,
)
from origin.views.utils.note_role import NOTE_TYPE_PERSONAL, ROLE_OWNER

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
REACTION = "/api/v2/task/comment/reaction/"
SURFACE = "/api/v3/activities/surface/"
ACTIVITIES = "/api/v3/activities/"
SURFACE_COMMENT = "/api/v3/activities/surface-comment/"

PENDING = EmailNotificationEvent.STATUS_PENDING
SENT = EmailNotificationEvent.STATUS_SENT
SKIPPED = EmailNotificationEvent.STATUS_SKIPPED


@override_settings(
    CACHES=LOCMEM,
    FRONTEND_BASE_URL="https://app.genos.test",
    API_PUBLIC_BASE_URL="https://api.genos.test",
    DEFAULT_FROM_EMAIL="Genos <noreply@genos.test>",
)
class SendBase(Cards):
    def setUp(self):
        super().setUp()
        cache.clear()

    # -- the tick ----------------------------------------------------------------------------

    def tick(self):
        with override_settings(EMAIL_NOTIFICATIONS_ENABLED=True):
            call_command(
                "email_notify_tick", "--away-minutes=0", "--cooldown-minutes=0", stdout=StringIO()
            )

    def statuses(self, person):
        return [r.status for r in EmailNotificationEvent.objects.filter(user=person)]

    def assert_sent(self, person, rows=1):
        self.assertEqual(self.statuses(person), [SENT] * rows)
        self.assertIn([person.email], [m.to for m in mail.outbox])

    def assert_skipped(self, person, rows=1):
        self.assertEqual(self.statuses(person), [SKIPPED] * rows)
        self.assertNotIn([person.email], [m.to for m in mail.outbox])

    def only_row(self, person):
        return EmailNotificationEvent.objects.get(user=person)

    # -- producers ---------------------------------------------------------------------------

    def post(self, sender, channel, *mentions, parent=None, text="the new figures", task=None):
        """A message through the real send route; the outbox rows it leaves."""
        self.authenticate(sender)
        data = {"body": comment_body(*mentions), "body_text": text}
        if parent is not None:
            data["parent_id"] = str(parent.id)
        if task is not None:
            data["metadata"] = {"taskId": task.task_id}

        res, _, emails = self.fan_out(
            lambda: self.client.post(
                f"/api/v3/channels/{channel.id}/messages/", data, format="json"
            )
        )
        self.assertEqual(res.status_code, 201, res.content)
        return emails

    def clear_outbox(self):
        EmailNotificationEvent.objects.all().delete()

    def wants(self, person, category):
        NotificationPreference.objects.update_or_create(
            user=person, defaults={"category_settings": {f"email:{category}": True}}
        )

    def chat(self, *people):
        channel = Channel.objects.create(
            team=self.team, kind=ChannelKind.GM, title="Room", owner=self.user
        )
        for person in (self.user, *people):
            ChannelMember.objects.create(channel=channel, user=person)
        return channel

    def leave_chat(self, person, channel):
        ChannelMember.objects.filter(channel=channel, user=person).update(is_deleted=True)

    def leave_project(self, person):
        ProjectMembers.objects.filter(project=self.project, attendee=person).delete()

    def leave_team(self, person):
        TeamMembers.objects.filter(team=self.team, attendee=person).delete()

    def card(self, task):
        """The task's card in the project chat."""
        return Message.objects.create(
            channel=self.channel,
            sender=self.user,
            seq=500 + task.task_id,
            body=[],
            body_text="card",
            task_id=task.task_id,
        )


class ChatRowTests(SendBase):
    """Rows of a message in a chat: the chat's own rule."""

    def thread(self, channel, writer):
        self.post(writer, channel, text="a question")
        root = Message.objects.filter(channel=channel, sender=writer).latest("seq")
        self.clear_outbox()
        self.post(self.user, channel, parent=root)

    def test_a_thread_reply_to_a_member_is_sent(self):
        room = self.chat(self.member)
        self.thread(room, self.member)

        self.tick()

        self.assert_sent(self.member)

    def test_a_thread_reply_is_skipped_once_they_have_left_the_chat(self):
        room = self.chat(self.member)
        self.thread(room, self.member)
        self.leave_chat(self.member, room)

        self.tick()

        self.assert_skipped(self.member)

    def test_a_mention_is_skipped_once_they_have_left_the_chat(self):
        room = self.chat(self.member, self.user2)
        self.post(self.user, room, self.member, self.user2)
        self.leave_chat(self.member, room)

        self.tick()

        self.assert_skipped(self.member)
        self.assert_sent(self.user2)

    def test_a_mention_is_skipped_once_the_chat_is_gone(self):
        room = self.chat(self.member)
        self.post(self.user, room, self.member)
        Channel.objects.filter(id=room.id).update(is_deleted=True)

        self.tick()

        self.assert_skipped(self.member)

    def test_a_reaction_is_skipped_once_they_have_left_the_chat(self):
        room = self.chat(self.member, self.user2)
        self.post(self.member, room, text="mine")
        self.post(self.user2, room, text="theirs")
        self.clear_outbox()
        self.wants(self.member, "reactions")
        self.wants(self.user2, "reactions")
        self.authenticate(self.user)
        for message in Message.objects.filter(channel=room):
            res, _, _ = self.fan_out(
                lambda: self.client.post(
                    f"/api/v3/messages/{message.id}/reactions/", {"emoji": "👍"}, format="json"
                )
            )
            self.assertEqual(res.status_code, 201, res.content)
        self.leave_chat(self.member, room)

        self.tick()

        self.assert_skipped(self.member)
        self.assert_sent(self.user2)

    def test_a_reply_about_a_task_in_a_group_chat_follows_the_group_chat(self):
        room = self.chat(self.assignee)
        self.post(self.assignee, room, task=self.held, text="a question")
        root = Message.objects.get(channel=room)
        self.clear_outbox()
        self.post(self.user, room, parent=root)
        self.leave_chat(self.assignee, room)

        self.tick()

        self.assert_skipped(self.assignee)

    def test_a_mention_about_a_task_in_a_group_chat_follows_the_group_chat(self):
        room = self.chat(self.member)
        self.post(self.user, room, self.member, task=self.task)
        self.assertIn("/workspace/chat/gm/", self.only_row(self.member).url)
        self.leave_chat(self.member, room)

        self.tick()

        self.assert_skipped(self.member)

    def test_nothing_of_a_chat_that_was_deleted_for_good_is_sent(self):
        room = self.chat(self.member, self.user2)
        self.wants(self.user2, "chats")
        self.post(self.user, room, self.member)

        delete_group_chat(Channel.objects.get(id=room.id), mode=HARD)
        self.tick()

        self.assertEqual(mail.outbox, [])
        self.assertNotIn(PENDING, self.statuses(self.member) + self.statuses(self.user2))

    def test_a_project_chat_mention_follows_the_project(self):
        self.post(self.user, self.channel, self.colleague)
        self.leave_project(self.colleague)

        self.tick()

        self.assert_skipped(self.colleague)


class PlainMessageRowTests(SendBase):
    """A plain message's row names no message; the chat in its link decides."""

    def test_a_group_member_is_sent_it_and_a_former_one_is_not(self):
        room = self.chat(self.member, self.user2)
        self.wants(self.member, "chats")
        self.wants(self.user2, "chats")
        self.post(self.user, room)
        self.assertIsNone(self.only_row(self.member).activity_id)
        self.leave_chat(self.member, room)

        self.tick()

        self.assert_skipped(self.member)
        self.assert_sent(self.user2)

    def test_a_project_chat_follows_the_project(self):
        self.wants(self.colleague, "chats")
        self.post(self.user, self.channel)
        self.leave_project(self.colleague)

        self.tick()

        self.assert_skipped(self.colleague)


class CommentRowTests(SendBase):
    """Rows of a task comment: the task's rule too, for a person who cannot open the chat."""

    def test_a_participant_who_can_open_the_task_and_not_the_chat_is_sent_it(self):
        self.comment_mention(self.held, [])
        self.assertIn("/workspace/tasks/project/", self.only_row(self.assignee).url)

        self.tick()

        self.assert_sent(self.assignee)

    def test_it_is_skipped_once_they_cannot_open_the_task(self):
        self.comment_mention(self.held, [])
        self.leave_team(self.assignee)

        self.tick()

        self.assert_skipped(self.assignee)

    def test_a_full_mention_is_skipped_once_they_are_off_the_project(self):
        self.comment_mention(self.task, [self.colleague])
        self.leave_project(self.colleague)

        self.tick()

        self.assert_skipped(self.colleague)

    def test_a_teammate_outside_the_project_is_sent_the_minimal_card(self):
        self.comment_mention(self.task, [self.member])
        self.assertEqual(self.only_row(self.member).url, MINIMAL_URL)

        self.tick()

        self.assert_sent(self.member)
        self.assertIn(COMMENT_TEXT, mail.outbox[0].body)

    def test_the_minimal_card_is_skipped_once_they_are_off_the_team(self):
        self.comment_mention(self.task, [self.member])
        self.leave_team(self.member)

        self.tick()

        self.assert_skipped(self.member)

    def test_the_minimal_card_is_skipped_once_the_task_is_deleted(self):
        self.comment_mention(self.task, [self.member])
        TaskMaster.objects.filter(task_id=self.task.task_id).update(is_deleted=True)

        self.tick()

        self.assert_skipped(self.member)

    def react(self, author):
        self.authenticate(author)
        self.comment_mention_free(self.held)
        comment = TaskComments.objects.get(task=self.held, sender=author)
        self.clear_outbox()
        self.wants(author, "reactions")
        self.authenticate(self.user)
        res, _, _ = self.fan_out(
            lambda: self.client.post(
                REACTION,
                {
                    "task_id": str(self.held.task_id),
                    "comment_id": comment.comment_id,
                    "reaction_emoji": "👍",
                },
                format="json",
            )
        )
        self.assertEqual(res.status_code, 201, res.content)

    def comment_mention_free(self, task):
        res, _, _ = self.fan_out(
            lambda: self.client.post(
                COMMENT,
                {"task_id": str(task.task_id), "comment_body": comment_body()},
                format="json",
            )
        )
        self.assertEqual(res.status_code, 201, res.content)

    def test_a_reaction_on_their_comment_is_sent_while_they_can_open_the_task(self):
        self.react(self.assignee)

        self.tick()

        self.assert_sent(self.assignee)

    def test_a_reaction_on_their_comment_is_skipped_once_they_cannot(self):
        self.react(self.assignee)
        TaskMaster.objects.filter(task_id=self.held.task_id).update(assignee=self.user)

        self.tick()

        self.assert_skipped(self.assignee)


class ReplyUnderACardTests(SendBase):
    """A reply typed under a task's card is also told to the people who hold the task."""

    def test_a_holder_outside_the_project_is_sent_it(self):
        self.post(self.user, self.channel, parent=self.card(self.held))
        self.assertEqual(self.only_row(self.assignee).category, "thread_replies")

        self.tick()

        self.assert_sent(self.assignee)

    def test_a_holder_mentioned_in_the_reply_is_told_as_a_holder(self):
        self.post(self.user, self.channel, self.assignee, parent=self.card(self.held))

        self.tick()

        self.assert_sent(self.assignee)

    def test_it_is_skipped_once_they_cannot_open_the_task(self):
        self.post(self.user, self.channel, parent=self.card(self.held))
        self.leave_team(self.assignee)

        self.tick()

        self.assert_skipped(self.assignee)


class TaskBodyRowTests(SendBase):
    """Rows with no chat: the task's rule."""

    def test_a_full_mention_is_sent_while_they_can_open_the_task(self):
        self.body_mention(self.task, [self.colleague])
        self.body_mention(self.held, [self.assignee])

        self.tick()

        self.assert_sent(self.colleague)
        self.assert_sent(self.assignee)

    def test_a_full_mention_is_skipped_once_they_cannot(self):
        self.body_mention(self.task, [self.colleague])
        self.body_mention(self.held, [self.assignee])
        self.leave_project(self.colleague)
        self.leave_team(self.assignee)

        self.tick()

        self.assert_skipped(self.colleague)
        self.assert_skipped(self.assignee)

    def test_a_teammate_outside_the_project_is_sent_the_minimal_card(self):
        self.body_mention(self.task, [self.member])

        self.tick()

        self.assert_sent(self.member)

    def test_the_minimal_card_is_skipped_once_they_are_off_the_team(self):
        self.body_mention(self.task, [self.member])
        self.leave_team(self.member)

        self.tick()

        self.assert_skipped(self.member)

    def test_a_comment_on_the_body_is_skipped_once_they_cannot_open_the_task(self):
        def comment():
            return self.client.post(
                SURFACE_COMMENT,
                {
                    "surface_type": 5,
                    "team_id": self.team_id,
                    "entity_key": "comment-participant:1",
                    "meta": self.meta(self.held),
                },
                format="json",
            )

        # not emailed unless the member asks (`email_gating._EMAIL_DEFAULTS`)
        self.wants(self.assignee, "comments")
        res, _, emails = self.fan_out(comment)
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(len(emails[str(self.assignee.id)]), 1)
        TaskMaster.objects.filter(task_id=self.held.task_id).update(assignee=self.user)

        self.tick()

        self.assert_skipped(self.assignee)

    def unmention(self, task, person):
        """The mention of `person` is taken out of the task's body."""
        self.authenticate(self.user)
        res = self.client.post(
            SURFACE,
            {
                "surface_type": 5,
                "team_id": self.team_id,
                "entity_key": f"task:{task.task_id}",
                "removed_user_ids": [str(person.id)],
                "meta": self.meta(task),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.content)

    def test_a_mention_taken_back_is_not_sent(self):
        self.body_mention(self.task, [self.colleague, self.member])

        self.unmention(self.task, self.colleague)
        self.unmention(self.task, self.member)
        self.tick()

        self.assert_skipped(self.colleague)
        self.assert_skipped(self.member)


class NoteRowTests(SendBase):
    def note(self, *readers):
        note = PersonalNoteMaster.objects.create(
            team=self.team, owner=self.user, title="Plan", body=[]
        )
        for person in (self.user, *readers):
            NotePermissionMaster.objects.create(
                team=self.team,
                user=person,
                note_id=note.note_id,
                note_type=NOTE_TYPE_PERSONAL,
                role_id=ROLE_OWNER,
            )
        return note

    def mention(self, note, person):
        with override_settings(EMAIL_NOTIFICATIONS_ENABLED=True):
            with self.captureOnCommitCallbacks(execute=True):
                schedule_push_for_activities(
                    v3_activity.create_surface_mention_activities(
                        team_id=self.team.team_id,
                        actor=self.user,
                        surface_type=v3_activity.SURFACE_PERSONAL_NOTE,
                        entity_key=f"note:{note.note_id}",
                        newly_mentioned_user_ids=[str(person.id)],
                        meta={"noteId": note.note_id},
                    )
                )

    def test_a_reader_is_sent_it_and_a_former_one_is_not(self):
        note = self.note(self.member, self.user2)
        self.mention(note, self.member)
        self.mention(note, self.user2)
        NotePermissionMaster.objects.filter(user=self.member, note_id=note.note_id).delete()

        self.tick()

        self.assert_skipped(self.member)
        self.assert_sent(self.user2)

    def test_a_teammate_who_never_could_open_it_is_sent_the_minimal_card(self):
        self.mention(self.note(), self.member)

        self.tick()

        self.assert_sent(self.member)

    def test_nothing_of_a_deleted_note_is_sent(self):
        note = self.note(self.member)
        self.mention(note, self.member)
        self.mention(note, self.user2)

        note_delete.delete_note(team_id=self.team.team_id, family="personal", note_id=note.note_id)
        self.tick()

        self.assert_skipped(self.member)
        self.assert_skipped(self.user2)


class MovedTaskTests(SendBase):
    """A card moved to another project takes some rows with it and drops the rest, so their
    waiting emails are judged by the move."""

    def new_project(self):
        destination = ProjectMaster.objects.create(
            team=self.team,
            project_name="Mobile App",
            code="MOB",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=destination, attendee=self.user)
        return destination

    def move(self, task, destination=None):
        destination = destination or self.new_project()
        TaskMaster.objects.filter(task_id=task.task_id).update(project=destination)
        task_card_move.move_task_cards([task.task_id], project_id=destination.project_id)

    def test_a_person_who_cannot_open_the_moved_task_is_not_sent_its_comment(self):
        self.comment_mention(self.task, [self.colleague])

        self.move(self.task)
        self.tick()

        self.assert_skipped(self.colleague)

    def test_a_holder_of_the_moved_task_is_still_sent_it(self):
        self.comment_mention(self.held, [])

        self.move(self.held)
        self.tick()

        self.assert_sent(self.assignee)

    def test_a_minimal_card_is_still_sent(self):
        self.comment_mention(self.task, [self.member])

        self.move(self.task)
        self.tick()

        self.assert_sent(self.member)

    def test_a_dropped_second_card_takes_its_waiting_email_with_it(self):
        old_card = self.card(self.task)
        with override_settings(EMAIL_NOTIFICATIONS_ENABLED=True):
            with self.captureOnCommitCallbacks(execute=True):
                schedule_push_for_activities(
                    v3_activity.create_mention_activities(
                        message=old_card,
                        mentioned_user_ids=[str(self.colleague.id)],
                        actor=self.user,
                    )
                )
        self.assertEqual(self.statuses(self.colleague), [PENDING])
        destination = self.new_project()
        Message.objects.create(
            channel=Channel.objects.get(kind=ChannelKind.PM, legacy_chat_id=destination.project_id),
            sender=self.user,
            seq=900,
            body=[],
            body_text="card",
            task_id=self.task.task_id,
        )

        self.move(self.task, destination)
        self.tick()

        self.assert_skipped(self.colleague)

    def test_a_holder_who_loses_the_moved_task_before_the_tick_is_not_sent_it(self):
        self.comment_mention(self.held, [])

        self.move(self.held)
        TaskMaster.objects.filter(task_id=self.held.task_id).update(assignee=self.user)
        self.tick()

        self.assert_skipped(self.assignee)

    def test_the_same_for_a_reply_under_the_moved_card(self):
        self.post(self.user, self.channel, parent=self.card(self.held))
        self.assertEqual(self.statuses(self.assignee), [PENDING])

        self.move(self.held)
        TaskMaster.objects.filter(task_id=self.held.task_id).update(assignee=self.user)
        self.tick()

        self.assert_skipped(self.assignee)

    def test_a_holder_of_the_moved_task_still_has_the_row_in_the_feed(self):
        self.comment_mention(self.held, [])
        destination = self.new_project()

        self.move(self.held, destination)

        self.authenticate(self.assignee)
        res = self.client.get(ACTIVITIES, {"team_id": self.team_id})
        self.assertEqual(res.status_code, 200, res.content)
        (row,) = res.json()["activities"]
        self.assertEqual(
            row["meta"]["taskUrl"],
            f"/workspace/tasks/project/{destination.project_id}/task/{self.held.task_id}",
        )

    def test_a_minimal_card_of_a_moved_task_follows_the_team(self):
        self.comment_mention(self.task, [self.member])

        self.move(self.task)
        self.leave_team(self.member)
        self.tick()

        self.assert_skipped(self.member)

    def test_a_dropped_second_card_takes_a_holders_email_with_it_too(self):
        old_card = self.card(self.held)
        with override_settings(EMAIL_NOTIFICATIONS_ENABLED=True):
            with self.captureOnCommitCallbacks(execute=True):
                schedule_push_for_activities(
                    v3_activity.create_mention_activities(
                        message=old_card,
                        mentioned_user_ids=[str(self.assignee.id)],
                        actor=self.user,
                    )
                )
        self.assertEqual(self.statuses(self.assignee), [PENDING])
        destination = self.new_project()
        Message.objects.create(
            channel=Channel.objects.get(kind=ChannelKind.PM, legacy_chat_id=destination.project_id),
            sender=self.user,
            seq=900,
            body=[],
            body_text="card",
            task_id=self.held.task_id,
        )

        self.move(self.held, destination)
        self.tick()

        self.assert_skipped(self.assignee)


class OtherRowTests(SendBase):
    """Rows with no activity behind them, other than a plain message's, are sent as before."""

    def test_an_inbox_item_and_a_one_off_notice_are_sent(self):
        item = InboxItems.objects.create(
            team=self.team, sender=self.user, receiver=self.member, item_type=1, item_body={}
        )
        with override_settings(EMAIL_NOTIFICATIONS_ENABLED=True):
            enqueue_email_for_inbox_item(item)
            enqueue_email_to_user(
                recipient_id=self.member.id,
                category="inbox",
                title="You can now open the room",
                url="/workspace/chat/gm/00000000-0000-0000-0000-000000000000",
            )

        self.tick()

        self.assert_sent(self.member, rows=2)

    def test_a_notice_of_the_members_own_question_is_sent(self):
        self.wants(self.member, "agent_run_done")
        with override_settings(EMAIL_NOTIFICATIONS_ENABLED=True):
            enqueue_email_to_user(
                recipient_id=self.member.id,
                category="agent_run_done",
                title="Your AI answer is ready",
                url="/workspace",
            )

        self.tick()

        self.assert_sent(self.member)


class CheckCostTests(SendBase):
    def test_the_check_costs_the_same_however_many_rows_a_person_has(self):
        from origin.services.email_send_access import unopenable_row_ids

        room = self.chat(self.member)
        self.wants(self.member, "chats")

        def one_of_each():
            self.post(self.user, room)
            self.post(self.user, room, self.member)
            self.comment_mention(self.task, [self.member])
            self.body_mention(self.held, [self.member])
            self.authenticate(self.user)

        def cost():
            rows = list(
                EmailNotificationEvent.objects.filter(user=self.member).select_related(
                    "activity__channel", "activity__message__thread_root", "inbox_item"
                )
            )
            with CaptureQueriesContext(connection) as ctx:
                unopenable_row_ids(str(self.member.id), rows)
            return len(rows), len(ctx)

        one_of_each()
        few_rows, few = cost()
        # A surface mention has one activity per person and surface, so it does not repeat.
        for _ in range(4):
            one_of_each()
        many_rows, many = cost()

        self.assertGreater(many_rows, few_rows)
        self.assertEqual(many, few)


class MixedRowsTests(SendBase):
    """One person with a row they can still open and one they no longer can."""

    def two_rows(self):
        stays = self.chat(self.member)
        left = self.chat(self.member)
        self.post(self.user, stays, self.member)
        self.post(self.user, left, self.member)
        self.leave_chat(self.member, left)

    def test_only_the_row_they_can_open_is_sent(self):
        self.two_rows()

        self.tick()

        self.assertCountEqual(self.statuses(self.member), [SENT, SKIPPED])
        self.assertEqual([m.to for m in mail.outbox], [[self.member.email]])

    def test_a_failed_send_retries_only_the_row_they_can_open(self):
        self.two_rows()

        with mock.patch(
            "origin.management.commands.email_notify_tick.send_notification_batch",
            side_effect=RuntimeError("mail away"),
        ):
            self.tick()

        self.assertCountEqual(self.statuses(self.member), [PENDING, SKIPPED])


class CheckFailureTests(SendBase):
    def test_a_failed_check_holds_that_persons_rows_and_no_one_elses(self):
        from origin.services import email_send_access

        room = self.chat(self.member, self.user2)
        self.post(self.user, room, self.member, self.user2)
        real = email_send_access.unopenable_row_ids

        def flaky(user_id, rows):
            if str(user_id) == str(self.member.id):
                raise RuntimeError("database away")
            return real(user_id, rows)

        with mock.patch("origin.management.commands.email_notify_tick.unopenable_row_ids", flaky):
            self.tick()

        row = self.only_row(self.member)
        self.assertEqual((row.status, row.attempts), (PENDING, 1))
        self.assert_sent(self.user2)
