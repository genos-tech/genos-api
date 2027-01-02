"""The assignee and the reporter are told when a task is closed (MIP-3057).

Until now a close rang nobody. This pins who is told and, as much, who is NOT:

  * the assignee and the reporter, never the person who closed it, and a person who is both once;
  * only people who can still open the task (the read rule: MIP-1592), so a reporter who left the
    team hears nothing about a task they cannot follow;
  * not the collaborators, a bystander or a project member who holds nothing;
  * a milestone's every assignee and its reporter;
  * a PR-merge close, which has no actor, tells both;
  * a task that is reopened and closed again is told again, while a retried emit is not;
  * ONLY a close: Rejected, a status change, a due date, a priority and a rename tell nobody.

The row is a channel-less task-body activity (`THREAD_REPLY`, surface 5, `meta.taskClosed`), the
way a comment on the task is told, so it needs no card in the project chat.
"""

from unittest import mock

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import override_settings

from origin.middleware.current_user import clear_current_user, set_current_user
from origin.models.chat.unified_models import Activity, ActivityType
from origin.models.common.notification_models import (
    EmailNotificationEvent,
    NotificationPreference,
)
from origin.models.common.team_models import TeamMembers
from origin.models.project.prj_models import ProjectMaster, ProjectMembers
from origin.models.task.milestone_models import MilestoneAssignees, MilestoneMaster
from origin.models.task.task_activity_models import TaskActivity, TaskActivityActionType
from origin.models.task.task_models import TaskMaster
from origin.search_engine.agent.tools import ToolContext
from origin.services import (
    email_enqueue,
    task_close_alert,
    unread_digest,
    v3_activity,
    webpush_dispatch,
    webpush_gating,
)
from origin.services.milestone_service import ensure_backing_task, sync_backing_task
from origin.services.task_collaborators import (
    assignee_and_reporter_ids,
    task_holder_ids,
)
from origin.tests.test_base import BaseAPITestCase

User = get_user_model()


def _user(name):
    return User.objects.create_user(username=name, email=f"{name}@example.com", password="pw12345!")


class Base(BaseAPITestCase):
    """`self.user` owns the project and is who closes tasks; `member` is on it and holds nothing;
    `assignee` and `reporter` hold the task and are on the team only (the task's own rows are what
    let them open it); `collaborator` is on the project and on the task; `bystander` holds nothing."""

    def setUp(self):
        super().setUp()
        self.addCleanup(clear_current_user)
        self.project = ProjectMaster.objects.create(
            team=self.team,
            project_name="Closer",
            code="CLS",
            owner=self.user,
            project_system_user=self.user,
        )
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user)
        self.member = self.user2
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.member)
        self.assignee = _user("assignee")
        self.reporter = _user("reporter")
        self.collaborator = _user("collaborator")
        self.bystander = _user("bystander")
        for person in (self.assignee, self.reporter, self.collaborator, self.bystander):
            TeamMembers.objects.create(team=self.team, attendee=person)
        ProjectMembers.objects.create(
            team=self.team, project=self.project, attendee=self.collaborator
        )
        self.task = TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="Fix the login redirect",
            status="Open",
            assignee=self.assignee,
            reporter=self.reporter,
        )
        self.task.collaborators.add(self.collaborator)

    # -- the write --

    def set_status(self, task, status, *, actor=None, **flags):
        """Save `status` on `task` as `actor` (None: nobody, as a webhook or a command)."""
        task = TaskMaster.objects.get(pk=task.pk)
        for name, value in flags.items():
            setattr(task, name, value)
        task.status = status
        if actor is not None:
            set_current_user(actor)
        try:
            task.save(update_fields=["status", "ts_updated_at"])
        finally:
            clear_current_user()
        return task

    def close(self, task=None, *, actor="closer", **flags):
        actor = self.user if actor == "closer" else actor
        return self.set_status(task or self.task, "Closed", actor=actor, **flags)

    # -- the read --

    def told(self, task=None):
        """The people a close row was written for, as strings."""
        rows = Activity.objects.filter(surface_type=5, meta__taskClosed=True)
        if task is not None:
            rows = rows.filter(meta__taskId=task.task_id)
        return {str(r) for r in rows.values_list("recipient_id", flat=True)}

    def rows(self, person):
        return list(
            Activity.objects.filter(surface_type=5, meta__taskClosed=True, recipient_id=person.id)
        )

    def ids(self, *people):
        return {str(p.id) for p in people}

    def leave_team(self, person):
        TeamMembers.objects.filter(team=self.team, attendee=person).update(is_deleted=True)
        ProjectMembers.objects.filter(attendee=person).delete()


class WhoIsToldTests(Base):
    def test_the_assignee_and_the_reporter_are_told_and_the_closer_is_not(self):
        self.close()

        self.assertEqual(self.told(), self.ids(self.assignee, self.reporter))

    def test_the_row_is_a_task_body_row_that_says_closed(self):
        self.close()

        (row,) = self.rows(self.assignee)
        self.assertEqual(row.activity_type, ActivityType.THREAD_REPLY)
        self.assertIsNone(row.channel_id)
        self.assertIsNone(row.message_id)
        self.assertEqual(row.surface_type, 5)
        self.assertEqual(row.actor_id, self.user.id)
        self.assertEqual(row.team_id, self.team.team_id)
        self.assertEqual(
            row.meta,
            {
                "taskClosed": True,
                "taskId": self.task.task_id,
                "projectId": self.project.project_id,
                "displayId": "CLS-1",
                "firstLineContent": "Fix the login redirect",
            },
        )

    def test_the_row_is_unread_and_is_not_a_mention(self):
        self.close()

        (row,) = self.rows(self.reporter)
        self.assertFalse(row.is_read)
        self.assertFalse(Activity.objects.filter(activity_type=ActivityType.MENTION).exists())

    def test_a_person_who_is_both_assignee_and_reporter_is_told_once(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(reporter=self.assignee)

        self.close()

        self.assertEqual(self.told(), self.ids(self.assignee))
        self.assertEqual(len(self.rows(self.assignee)), 1)

    def test_closing_your_own_task_tells_only_the_other_party(self):
        self.close(actor=self.assignee)
        self.assertEqual(self.told(), self.ids(self.reporter))

        Activity.objects.all().delete()
        self.set_status(self.task, "Open", actor=self.user)
        self.close(actor=self.reporter)
        self.assertEqual(self.told(), self.ids(self.assignee))

    def test_closing_a_task_you_both_hold_tells_nobody(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(reporter=self.assignee)

        self.close(actor=self.assignee)

        self.assertEqual(self.told(), set())

    def test_collaborators_a_member_and_a_bystander_are_not_told(self):
        self.close()

        told = self.told()
        for person in (self.collaborator, self.member, self.bystander, self.user):
            self.assertNotIn(str(person.id), told)

    def test_the_audience_is_the_assignee_and_the_reporter_not_the_collaborators(self):
        self.assertEqual(
            assignee_and_reporter_ids(self.task.task_id), self.ids(self.assignee, self.reporter)
        )
        # The comment audience still includes them: it is the same helper, widened.
        self.assertEqual(
            task_holder_ids(self.task.task_id),
            self.ids(self.assignee, self.reporter, self.collaborator),
        )

    def test_a_collaborator_who_is_also_the_assignee_is_still_told(self):
        self.task.collaborators.add(self.assignee)

        self.close()

        self.assertEqual(self.told(), self.ids(self.assignee, self.reporter))

    def test_a_task_with_no_assignee_tells_the_reporter(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=None)

        self.close()

        self.assertEqual(self.told(), self.ids(self.reporter))

    def test_a_task_with_no_reporter_tells_the_assignee(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(reporter=None)

        self.close()

        self.assertEqual(self.told(), self.ids(self.assignee))


class ReadRuleTests(Base):
    """Someone who can no longer open the task is not told about it (MIP-1592)."""

    def test_a_reporter_who_left_the_team_is_not_told(self):
        self.leave_team(self.reporter)

        self.close()

        self.assertEqual(self.told(), self.ids(self.assignee))

    def test_an_assignee_who_left_the_team_is_not_told(self):
        self.leave_team(self.assignee)

        self.close()

        self.assertEqual(self.told(), self.ids(self.reporter))

    def test_a_deleted_team_membership_is_not_told_even_if_the_read_rule_would_pass(self):
        """The row's FK must hold: a person who is not an active member gets no row."""
        TeamMembers.objects.filter(team=self.team, attendee=self.reporter).update(is_deleted=True)

        with mock.patch.object(
            task_close_alert,
            "closed_audience",
            return_value=self.ids(self.assignee, self.reporter),
        ):
            self.close()

        self.assertEqual(self.told(), self.ids(self.assignee))

    def test_a_reporter_who_is_only_on_the_team_can_still_open_their_task_and_is_told(self):
        self.assertFalse(
            ProjectMembers.objects.filter(project=self.project, attendee=self.reporter).exists()
        )

        self.close()

        self.assertIn(str(self.reporter.id), self.told())


class PrMergeAndSystemCloseTests(Base):
    def test_a_pr_merge_close_has_no_actor_and_tells_both(self):
        self.close(
            actor=None,
            _pr_merge_close={"prUrl": "https://github.com/genos-tech/genos-api/pull/1"},
        )

        self.assertEqual(self.told(), self.ids(self.assignee, self.reporter))
        (row,) = self.rows(self.assignee)
        self.assertIsNone(row.actor_id)
        self.assertTrue(row.meta["closedByPrMerge"])

    def test_a_close_with_no_actor_and_no_pr_tells_both_and_does_not_claim_a_merge(self):
        self.close(actor=None)

        self.assertEqual(self.told(), self.ids(self.assignee, self.reporter))
        (row,) = self.rows(self.reporter)
        self.assertNotIn("closedByPrMerge", row.meta)

    def test_a_person_who_is_both_and_a_pr_merge_close_is_told_once(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(reporter=self.assignee)

        self.close(actor=None, _pr_merge_close={"prUrl": "https://example.test/pr/1"})

        self.assertEqual(len(self.rows(self.assignee)), 1)


class OnlyACloseTests(Base):
    def test_rejected_tells_nobody(self):
        self.set_status(self.task, "Rejected", actor=self.user)

        self.assertEqual(self.told(), set())
        self.assertFalse(Activity.objects.exists())

    def test_other_status_changes_tell_nobody(self):
        for status in ("WIP", "Blocked", "Pending", "Open"):
            self.set_status(self.task, status, actor=self.user)

        self.assertFalse(Activity.objects.exists())

    def test_a_due_date_priority_rename_and_reassignment_tell_nobody(self):
        task = TaskMaster.objects.get(pk=self.task.pk)
        set_current_user(self.user)
        try:
            task.due_date = "2026-12-31"
            task.priority = "High"
            task.title = "Renamed"
            task.assignee = self.member
            task.save()
        finally:
            clear_current_user()

        self.assertFalse(Activity.objects.filter(surface_type=5).exists())

    def test_a_task_created_already_closed_tells_nobody(self):
        TaskMaster.objects.create(
            team=self.team,
            project=self.project,
            title="Done already",
            status="Closed",
            assignee=self.assignee,
            reporter=self.reporter,
        )

        self.assertFalse(Activity.objects.exists())

    def test_closing_a_task_that_is_already_closed_tells_nobody_again(self):
        self.close()
        Activity.objects.all().delete()

        self.close()

        self.assertFalse(Activity.objects.exists())

    def test_a_deleted_task_tells_nobody(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(is_deleted=True)

        self.close()

        self.assertFalse(Activity.objects.exists())

    def test_the_init_task_tells_nobody(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(is_init_task=True)

        self.close()

        self.assertFalse(Activity.objects.exists())


class OncePerCloseTests(Base):
    def test_a_task_reopened_and_closed_again_is_told_again(self):
        self.close()
        self.set_status(self.task, "Open", actor=self.user)
        self.close()

        self.assertEqual(len(self.rows(self.assignee)), 2)
        self.assertEqual(len(self.rows(self.reporter)), 2)

    def test_a_retried_emit_for_the_same_close_makes_no_second_row_and_no_second_push(self):
        self.close()
        status_row = TaskActivity.objects.filter(
            task=self.task, action_type=TaskActivityActionType.STATUS, new_value="Closed"
        ).get()

        with (
            mock.patch.object(webpush_dispatch, "schedule_push_for_activities") as push,
            mock.patch.object(task_close_alert.realtime_push, "push_activities") as live,
        ):
            again = task_close_alert.notify_task_closed(
                self.task, closing_activity_id=status_row.pk, actor_id=self.user.id
            )

        self.assertEqual(again, [])
        self.assertEqual(len(self.rows(self.assignee)), 1)
        push.assert_called_once_with([])
        live.assert_called_once_with([])


class MilestoneTests(Base):
    """A milestone's backing task copies only its first assignee; the milestone has them all."""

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
        MilestoneAssignees.objects.create(team=self.team, milestone=self.milestone, user=self.first)
        self.backing.assignee = self.first
        self.backing.reporter = self.reporter
        self.backing.save()

    def close_milestone(self, actor):
        milestone = MilestoneMaster.objects.get(pk=self.milestone.pk)
        milestone.status = "Closed"
        milestone.save()
        set_current_user(actor)
        try:
            sync_backing_task(milestone)
        finally:
            clear_current_user()

    def test_closing_a_milestone_tells_its_assignee_and_the_reporter(self):
        self.close_milestone(self.user)

        self.assertEqual(self.told(self.backing), self.ids(self.first, self.reporter))

    def test_the_milestone_assignee_who_closed_it_is_not_told(self):
        self.close_milestone(self.first)

        self.assertEqual(self.told(self.backing), self.ids(self.reporter))

    def test_a_deleted_milestone_adds_no_assignees(self):
        # A task row an older release left out of step with the milestone's assignee.
        MilestoneAssignees.objects.filter(milestone=self.milestone).update(user=self.second)
        MilestoneMaster.objects.filter(pk=self.milestone.pk).update(is_deleted=True)

        self.assertEqual(
            assignee_and_reporter_ids(self.backing.task_id), self.ids(self.first, self.reporter)
        )


class DeliveryTests(Base):
    def test_the_push_and_the_open_app_are_sent_the_new_rows(self):
        with (
            mock.patch.object(webpush_dispatch, "schedule_push_for_activities") as push,
            mock.patch.object(task_close_alert.realtime_push, "push_activities") as live,
        ):
            self.close()

        (sent,) = push.call_args.args
        self.assertEqual(
            {str(a.recipient_id) for a in sent}, self.ids(self.assignee, self.reporter)
        )
        live.assert_called_once_with(sent)

    def test_nothing_is_sent_when_nobody_is_told(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(reporter=self.assignee)

        with (
            mock.patch.object(webpush_dispatch, "schedule_push_for_activities") as push,
            mock.patch.object(task_close_alert.realtime_push, "push_activities") as live,
        ):
            self.close(actor=self.assignee)

        self.assertFalse(Activity.objects.exists())
        push.assert_not_called()
        live.assert_not_called()

    def test_a_rolled_back_close_tells_nobody(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            try:
                with transaction.atomic():
                    self.close()
                    self.assertTrue(self.told())
                    raise RuntimeError("the save failed later")
            except RuntimeError:
                pass

        self.assertEqual(self.told(), set())
        self.assertEqual(callbacks, [])

    def test_a_committed_close_pushes_after_the_commit_not_before(self):
        with (
            mock.patch.object(webpush_dispatch, "_off_request") as off_request,
            mock.patch("origin.services.email_enqueue.enqueue_email_for_activities"),
            mock.patch.object(task_close_alert.realtime_push, "push_activities"),
        ):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                self.close()
            off_request.assert_not_called()
            for callback in callbacks:
                callback()

        off_request.assert_called()

    def test_a_failure_in_the_notice_costs_the_notice_never_the_close(self):
        with mock.patch.object(
            task_close_alert.v3_activity,
            "create_task_closed_activities",
            side_effect=RuntimeError("boom"),
        ):
            task = self.close()

        task.refresh_from_db()
        self.assertEqual(task.status, "Closed")
        self.assertTrue(TaskActivity.objects.filter(task=self.task, new_value="Closed").exists())
        self.assertFalse(Activity.objects.exists())

    def test_a_database_error_in_the_notice_does_not_poison_the_closes_transaction(self):
        """The notice runs in the close's own transaction. A real database error there (a
        duplicate key, which aborts a Postgres transaction) is contained by its savepoint: the
        close, and everything after it in the same transaction, still works."""

        def duplicate_key(**_kwargs):
            row = Activity.objects.create(
                team_id=self.team.team_id,
                recipient_id=self.assignee.id,
                activity_type=ActivityType.THREAD_REPLY,
                surface_type=5,
                meta={},
            )
            Activity(
                id=row.id,
                team_id=self.team.team_id,
                recipient_id=self.assignee.id,
                activity_type=ActivityType.THREAD_REPLY,
                surface_type=5,
                meta={},
            ).save(force_insert=True)

        with mock.patch.object(
            task_close_alert.v3_activity, "create_task_closed_activities", duplicate_key
        ):
            with transaction.atomic():
                self.close()
                # A poisoned transaction raises on the next query.
                self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).status, "Closed")
                self.assertTrue(
                    TaskActivity.objects.filter(task=self.task, new_value="Closed").exists()
                )

        # The savepoint took the half-written notice with it.
        self.assertFalse(Activity.objects.exists())


class PushWordingTests(Base):
    def spec(self, person):
        (row,) = self.rows(person)
        return webpush_dispatch._push_spec(row)

    def test_it_says_who_closed_the_task_and_which(self):
        self.close()

        spec = self.spec(self.reporter)

        self.assertEqual(spec["title"], f"{self.user.username} closed a task")
        self.assertEqual(spec["body"], "CLS-1 Fix the login redirect")
        self.assertEqual(
            spec["url"],
            f"/workspace/tasks/project/{self.project.project_id}/task/{self.task.task_id}",
        )

    def test_it_has_a_category_of_its_own(self):
        self.close()

        self.assertEqual(self.spec(self.assignee)["category"], "task_closed")

    def test_a_merged_pull_request_close_is_genos(self):
        self.close(actor=None, _pr_merge_close={"prUrl": "https://example.test/pr/1"})

        self.assertEqual(self.spec(self.assignee)["title"], "Genos closed a task")

    def test_a_close_with_no_actor_does_not_say_someone(self):
        self.close(actor=None)

        self.assertEqual(self.spec(self.assignee)["title"], "Genos closed a task")

    def test_it_sends_no_email(self):
        """Its category has no email default (so, like "X commented" on a task, it is in the app
        and on the phone, and not in the inbox)."""
        self.close()

        with override_settings(EMAIL_NOTIFICATIONS_ENABLED=True):
            email_enqueue.enqueue_email_for_activities(
                list(Activity.objects.filter(meta__taskClosed=True))
            )

        self.assertFalse(EmailNotificationEvent.objects.exists())

    def test_it_never_reads_as_a_mention_or_a_comment(self):
        self.close()
        spec = self.spec(self.assignee)

        self.assertNotIn("mention", spec["title"])
        self.assertNotIn("commented", spec["title"])
        self.assertNotIn("mention", spec["category"])


class SwitchTests(Base):
    """The "Task closed" switch (MIP-3072): its own, under the Task comments group."""

    def send(self, **prefs):
        """Close the task with the assignee's preferences, and say which categories were queued
        for them."""
        NotificationPreference.objects.create(user=self.assignee, **prefs)
        self.close()
        rows = list(Activity.objects.filter(meta__taskClosed=True, recipient_id=self.assignee.id))
        return rows, [
            webpush_gating.should_push(self.assignee.id, webpush_dispatch._push_spec(r)["category"])
            for r in rows
        ]

    def test_it_is_on_until_switched_off(self):
        _, sent = self.send()

        self.assertEqual(sent, [True])

    def test_switched_off_it_is_not_pushed_and_the_feed_row_stays(self):
        rows, sent = self.send(category_settings={"task_closed": False})

        self.assertEqual(len(rows), 1)
        self.assertEqual(sent, [False])
        self.assertTrue(webpush_gating.should_push(self.assignee.id, "comments"))

    def test_the_inline_comment_switch_no_longer_governs_it(self):
        _, sent = self.send(category_settings={"comments": False})

        self.assertEqual(sent, [True])

    def test_the_task_comments_group_still_switches_it_off(self):
        _, sent = self.send(enable_task_comments=False)

        self.assertEqual(sent, [False])


class FeedAndDigestTests(Base):
    def test_each_party_sees_it_in_their_own_activity_feed_and_nobody_else_does(self):
        self.close()

        for person, expected in (
            (self.assignee, 1),
            (self.reporter, 1),
            (self.member, 0),
            (self.collaborator, 0),
        ):
            self.client.force_authenticate(person)
            res = self.client.get("/api/v3/activities/", {"team_id": str(self.team.team_id)})
            self.assertEqual(res.status_code, 200, res.content)
            closed = [
                a
                for a in (res.json().get("activities") or res.json().get("results") or [])
                if (a.get("meta") or {}).get("taskClosed")
            ]
            self.assertEqual(len(closed), expected, person.username)

    def test_the_unread_digest_calls_it_closed_not_a_mention_or_a_comment(self):
        self.close()
        ctx = ToolContext(team_id=str(self.team.team_id), user_id=str(self.reporter.id))

        result = unread_digest.build_unread(ctx)

        self.assertEqual(result["stats"]["by_reason"], {"closed": 1})
        (item,) = [i for i in result["items"] if i.get("type") == "task"]
        (event,) = item["events"]
        self.assertEqual(event["reason"], "closed")
        self.assertNotIn("in", event)  # it is neither "in a comment" nor "in the body"


class WhatEachPartGuardsTests(Base):
    """Each part keeps its own rule, whatever the part before it did."""

    def test_the_audience_alone_keeps_the_read_rule(self):
        self.leave_team(self.reporter)

        self.assertEqual(
            task_close_alert.closed_audience(self.task.task_id), self.ids(self.assignee)
        )

    def test_the_audience_alone_leaves_out_the_collaborators(self):
        self.assertEqual(
            task_close_alert.closed_audience(self.task.task_id),
            self.ids(self.assignee, self.reporter),
        )

    def test_the_producer_alone_never_writes_a_row_for_the_closer(self):
        rows = v3_activity.create_task_closed_activities(
            task=self.task,
            actor=self.assignee,
            closing_activity_id=1,
            recipient_ids=[self.assignee.id, self.reporter.id],
        )

        self.assertEqual({str(r.recipient_id) for r in rows}, self.ids(self.reporter))

    def test_the_service_alone_tells_nobody_for_a_task_that_is_not_closed(self):
        self.assertEqual(self.task.status, "Open")

        told = task_close_alert.notify_task_closed(self.task, closing_activity_id=1)

        self.assertEqual(told, [])
        self.assertFalse(Activity.objects.exists())

    def test_the_service_alone_tells_nobody_for_a_deleted_or_an_init_task(self):
        for field in ("is_deleted", "is_init_task"):
            TaskMaster.objects.filter(pk=self.task.pk).update(status="Closed", **{field: True})

            told = task_close_alert.notify_task_closed(self.task, closing_activity_id=1)

            self.assertEqual(told, [], field)
            TaskMaster.objects.filter(pk=self.task.pk).update(**{field: False})
        self.assertFalse(Activity.objects.exists())

    def test_the_service_alone_tells_nobody_for_a_task_in_no_project(self):
        """Such a task has no project page to open and no display id to name it."""
        TaskMaster.objects.filter(pk=self.task.pk).update(status="Closed", project=None)

        told = task_close_alert.notify_task_closed(self.task, closing_activity_id=1)

        self.assertEqual(told, [])
        self.assertFalse(Activity.objects.exists())

    def test_the_service_alone_tells_both_for_a_closed_task(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(status="Closed")

        told = task_close_alert.notify_task_closed(self.task, closing_activity_id=1)

        self.assertEqual(
            {str(a.recipient_id) for a in told}, self.ids(self.assignee, self.reporter)
        )
