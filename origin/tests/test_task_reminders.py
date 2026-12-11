"""Reminders on a task or milestone (MIP-3058): the endpoints, delivery, and what drops them."""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMaster, TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_models import TaskMaster
from origin.models.task.task_reminder_models import TaskReminder
from origin.services import task_reminders
from origin.services.deleted_account_leftovers import _scopes
from origin.services.deleted_task_purge import erase_notification_traces
from origin.services.project_delete import delete_project
from origin.services.webpush_gating import should_push

User = get_user_model()


class _Base(TestCase):
    def setUp(self):
        self.user = self._user("owner")
        self.other = self._user("mate")
        self.team = TeamMaster.objects.create(
            team_name="T", team_email="t@test.com", owner=self.user
        )
        TeamMembers.objects.create(team=self.team, attendee=self.other)
        self.project = ProjectMaster.objects.create(
            team=self.team, owner=self.user, project_name="P", code="PRJ"
        )
        ProjectMembers.objects.create(project=self.project, attendee=self.other)
        self.task = TaskMaster.objects.create(
            team=self.team, project=self.project, title="Check the deploy", status="Open"
        )
        self.client = self._client(self.user)

    def _user(self, name):
        return User.objects.create_user(
            username=name, email=f"{name}@test.com", password="pw12345678"
        )

    def _client(self, user):
        client = APIClient()
        token = RefreshToken.for_user(user).access_token
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return client

    def _set(self, *, task=None, at=None, client=None):
        at = at or timezone.now() + timedelta(hours=2)
        return (client or self.client).post(
            reverse("task_reminder", args=[(task or self.task).task_id]),
            {"remindAt": at if isinstance(at, str) else at.isoformat()},
            format="json",
        )

    def _pending(self, user=None):
        return TaskReminder.objects.filter(
            user=user or self.user, fired_at__isnull=True, cancelled_at__isnull=True
        )

    def _due(self, *, task=None, user=None):
        return TaskReminder.objects.create(
            user=user or self.user,
            task=task or self.task,
            remind_at=timezone.now() - timedelta(seconds=5),
        )


class TaskReminderViewTests(_Base):
    def test_set_replace_list_and_cancel(self):
        self.assertEqual(self._set().status_code, 201)
        res = self._set(at=timezone.now() + timedelta(days=1))
        self.assertEqual(res.data["reminder"]["taskId"], self.task.task_id)
        self.assertEqual(self._pending().count(), 1)
        self.assertEqual(TaskReminder.objects.count(), 2)

        listed = self.client.get(reverse("task_reminder_list")).data["reminders"]
        self.assertEqual([r["taskId"] for r in listed], [self.task.task_id])
        self.assertEqual(listed[0]["id"], res.data["reminder"]["id"])

        url = reverse("task_reminder", args=[self.task.task_id])
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self._pending().count(), 0)

    def test_each_person_has_their_own(self):
        self._set()
        mate = self._client(self.other)
        self.assertEqual(self._set(client=mate).status_code, 201)
        self.assertEqual(self._pending().count(), 1)
        self.assertEqual(self._pending(self.other).count(), 1)
        mate.delete(reverse("task_reminder", args=[self.task.task_id]))
        self.assertEqual(self._pending().count(), 1)

    def test_someone_who_cannot_open_the_task_gets_a_404(self):
        outsider = self._client(self._user("outsider"))
        self.assertEqual(self._set(client=outsider).status_code, 404)
        self.assertEqual(TaskReminder.objects.count(), 0)

    def test_a_milestone_is_for_project_members_only(self):
        mate = self._client(self.other)
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=self.other)
        ProjectMembers.objects.filter(project=self.project, attendee=self.other).delete()
        # The assignee of a task still reaches it; of a milestone, not.
        self.assertEqual(self._set(client=mate).status_code, 201)
        TaskMaster.objects.filter(pk=self.task.pk).update(is_milestone=True)
        self.assertEqual(self._set(client=mate).status_code, 404)

    def test_a_deleted_task_is_a_404(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(is_deleted=True)
        self.assertEqual(self._set().status_code, 404)

    def test_a_closed_task_can_be_reminded_about(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(status="Closed")
        self.assertEqual(self._set().status_code, 201)

    def test_unusable_times_are_refused(self):
        for at in (
            "tomorrow",
            "2026-13-40T09:00:00Z",
            "2027-01-01T09:00:00",
            timezone.now() - timedelta(hours=1),
            timezone.now() + timedelta(days=400),
        ):
            self.assertEqual(self._set(at=at).status_code, 400, at)
        self.assertEqual(TaskReminder.objects.count(), 0)


class TaskReminderFireTests(_Base):
    def _fire(self):
        with patch.object(task_reminders, "schedule_push_for_reminder") as push:
            counts = task_reminders.fire_due()
        return counts, push

    def test_a_due_reminder_files_one_card_and_one_push(self):
        reminder = self._due()
        counts, push = self._fire()
        self.assertEqual(counts["fired"], 1)
        item = InboxItems.objects.get()
        self.assertEqual((item.item_type, item.receiver_id), (9, self.user.id))
        self.assertEqual(item.request_status, "")
        href = f"/workspace/tasks/project/{self.project.project_id}/task/{self.task.task_id}"
        self.assertEqual(item.item_optionals["kind"], "task_reminder")
        self.assertEqual(item.item_optionals["href"], href)
        self.assertIn("Check the deploy", item.item_optionals["preview"])
        self.assertEqual(item.item_body["title"], "Reminder about your task")
        kwargs = push.call_args.kwargs
        self.assertEqual(kwargs["category"], "task_reminder")
        self.assertEqual(kwargs["tag"], f"task_reminder:{reminder.id}")
        self.assertEqual(kwargs["url"], href)
        # A second tick finds nothing.
        counts, push = self._fire()
        self.assertEqual((counts["due"], InboxItems.objects.count()), (0, 1))

    def test_a_milestone_links_to_the_milestone(self):
        backing = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="Q1 launch",
            status="Open",
            is_milestone=True,
        )
        milestone = MilestoneMaster.objects.create(
            team=self.team, project=self.project, title="Q1 launch", task=backing
        )
        self._due(task=backing)
        self._fire()
        optionals = InboxItems.objects.get().item_optionals
        self.assertTrue(optionals["is_milestone"])
        self.assertEqual(
            optionals["href"],
            f"/workspace/tasks/project/{self.project.project_id}"
            f"/milestone/{milestone.milestone_id}",
        )

    def test_it_still_fires_when_the_task_is_closed(self):
        self._due()
        TaskMaster.objects.filter(pk=self.task.pk).update(status="Closed")
        counts, _ = self._fire()
        self.assertEqual(counts["fired"], 1)

    def _assert_dropped(self):
        counts, push = self._fire()
        self.assertEqual((counts["fired"], counts["skipped"]), (0, 1))
        push.assert_not_called()
        self.assertEqual(InboxItems.objects.count(), 0)
        self.assertEqual(TaskReminder.objects.filter(cancelled_at__isnull=False).count(), 1)

    def test_dropped_when_the_task_is_deleted(self):
        self._due()
        TaskMaster.objects.filter(pk=self.task.pk).update(is_deleted=True)
        self._assert_dropped()

    def test_dropped_when_the_person_can_no_longer_open_it(self):
        self._due(user=self.other)
        ProjectMembers.objects.filter(project=self.project, attendee=self.other).delete()
        self._assert_dropped()

    def test_dropped_when_the_account_is_gone(self):
        self._due()
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self._assert_dropped()

    def test_the_shared_cron_command_fires_it(self):
        self._due()
        out = StringIO()
        with patch.object(task_reminders, "schedule_push_for_reminder"):
            call_command("message_reminder_tick", stdout=out)
        self.assertIn("task_reminder: 1 fired", out.getvalue())

    def test_a_failing_task_pass_does_not_fail_the_other_reminders(self):
        out = StringIO()
        with patch.object(task_reminders, "fire_due", side_effect=RuntimeError("boom")):
            with self.assertLogs("origin.reminders", level="ERROR"):
                try:
                    call_command("message_reminder_tick", stdout=out)
                except Exception:  # CronCommand fails a run that logged an error
                    pass
        self.assertIn("todo_reminder:", out.getvalue())


class TaskReminderSettingAndCleanupTests(_Base):
    def test_the_push_setting_defaults_on(self):
        self.assertTrue(should_push(self.user.id, "task_reminder"))

    def test_erasing_a_task_removes_its_cards(self):
        self._due()
        with patch.object(task_reminders, "schedule_push_for_reminder"):
            task_reminders.fire_due()
        self.assertEqual(erase_notification_traces([], [], task_ids=[self.task.task_id + 1]), 0)
        erase_notification_traces([], [], task_ids=[self.task.task_id])
        self.assertEqual(InboxItems.objects.count(), 0)

    def test_deleting_the_project_removes_its_cards(self):
        self._due()
        with patch.object(task_reminders, "schedule_push_for_reminder"):
            task_reminders.fire_due()
        with self.captureOnCommitCallbacks(execute=False):
            delete_project(self.project)
        self.assertEqual(InboxItems.objects.count(), 0)

    def test_account_deletion_covers_the_rows(self):
        names = [name for name, _ in _scopes({"_id": self.user.id})]
        self.assertIn("task_reminders", names)
