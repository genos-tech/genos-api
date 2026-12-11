"""Deleting a project removes the fired message-reminder cards that quote it (MIP-3068)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.utils import timezone

from origin.models.chat.unified_models import Channel, ChannelKind, Message
from origin.models.common.inbox_models import InboxItems
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.task_models import TaskMaster
from origin.services import message_reminders
from origin.services.project_delete import delete_project

from .test_base import BaseAPITestCase


class ProjectDeleteReminderCardTests(BaseAPITestCase):
    def make_project(self, name, code):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name=name,
            code=code,
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=project, attendee=self.user)
        return project

    def message(self, project, seq, *, task=None):
        channel = Channel.objects.get(project=project, kind=ChannelKind.PM)
        return Message.objects.create(
            channel=channel, sender=self.user, seq=seq, body=[], body_text="quoted text", task=task
        )

    def fired_card(self, message):
        reminder, _ = message_reminders.set_reminder(
            user=self.user, message=message, remind_at=timezone.now() + timedelta(hours=1)
        )
        with mock.patch.object(message_reminders, "schedule_push_for_reminder"):
            self.assertTrue(message_reminders.fire(reminder))
        return InboxItems.objects.get(item_optionals__message_id=str(message.id))

    def test_cards_on_the_projects_comments_and_chat_go_and_others_stay(self):
        gone = self.make_project("Gone", "GON")
        kept = self.make_project("Kept", "KEP")
        task = TaskMaster.objects.create(
            team=self.team,
            project=gone,
            reporter=self.user,
            title="Task",
            status="Open",
            project_task_number=1,
        )
        comment_card = self.fired_card(self.message(gone, 1001, task=task))
        chat_card = self.fired_card(self.message(gone, 1002))
        other_card = self.fired_card(self.message(kept, 1001))

        with self.captureOnCommitCallbacks():
            delete_project(gone)

        self.assertFalse(InboxItems.objects.filter(pk__in=[comment_card.pk, chat_card.pk]).exists())
        self.assertTrue(InboxItems.objects.filter(pk=other_card.pk).exists())
