"""Repeating project tasks (MIP-4105): the dates, the run, what is copied, and who may do what."""

from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from origin.models.chat.unified_models import Activity, Message
from origin.models.common.inbox_models import InboxItems
from origin.models.common.team_models import TeamMembers
from origin.models.common.usage_models import ModelUsageCounter
from origin.models.common.user_models import CustomUser
from origin.models.project.prj_models import ProjectCustomField, ProjectMaster, ProjectMembers
from origin.models.task.repeat_models import TaskRepeat
from origin.models.task.task_models import TaskBodyAttachmentFact, TaskMaster
from origin.search_engine.quota import TASK_CREATE_KEY
from origin.services import member_removal, task_repeats, webpush_dispatch
from origin.services.milestone_service import create_milestone
from origin.services.task_files import stored_files_of_tasks
from origin.services.task_milestone_conversion import convert_task_to_milestone
from origin.services.task_reparent import move_task_to_project
from origin.tests.test_base import BaseAPITestCase
from origin.views.common.media_views import _may_read_media

State = TaskRepeat.State
Reason = TaskRepeat.PausedReason
TOKYO = "Asia/Tokyo"


def at(day: str, clock: str = "12:00", offset: int = 9) -> datetime:
    """A moment in Tokyo (or `offset` hours from UTC)."""
    zone = dt_timezone(timedelta(hours=offset))
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=zone)


def rule(frequency, *, zone=TOKYO, **fields) -> TaskRepeat:
    return TaskRepeat(frequency=frequency, time_zone=zone, **fields)


class DatesTests(SimpleTestCase):
    def dates(self, r, start, count):
        out, day = [], date.fromisoformat(start)
        for _ in range(count):
            day = task_repeats.date_after(r, day)
            out.append(str(day))
        return out

    def test_the_four_rhythms(self):
        self.assertEqual(
            self.dates(rule("daily"), "2026-12-30", 3), ["2026-12-31", "2027-01-01", "2027-01-02"]
        )
        self.assertEqual(
            self.dates(rule("weekdays"), "2026-12-24", 3),
            ["2026-12-25", "2026-12-28", "2026-12-29"],
        )
        self.assertEqual(
            self.dates(rule("weekly", weekdays=[0, 3]), "2026-12-24", 3),
            ["2026-12-28", "2026-12-31", "2027-01-04"],
        )
        self.assertEqual(
            self.dates(rule("monthly", month_day=25), "2026-12-25", 2), ["2027-01-25", "2027-02-25"]
        )

    def test_a_shorter_month_uses_its_last_day(self):
        self.assertEqual(
            self.dates(rule("monthly", month_day=31), "2026-12-31", 4),
            ["2027-01-31", "2027-02-28", "2027-03-31", "2027-04-30"],
        )
        self.assertEqual(self.dates(rule("monthly", month_day=30), "2028-01-30", 1), ["2028-02-29"])

    def test_made_soon_after_midnight_where_the_owner_is(self):
        r = rule("monthly", month_day=25, days_before=3)
        self.assertEqual(task_repeats.made_at(r, date(2027, 1, 25)), at("2027-01-22", "00:05"))

    def test_the_clocks_change(self):
        """The hour is the local one on both sides, and a midnight that does not exist is the first
        moment after it."""
        berlin = rule("daily", zone="Europe/Berlin")
        self.assertEqual(
            task_repeats.made_at(berlin, date(2027, 3, 28)), at("2027-03-28", "00:05", 1)
        )
        self.assertEqual(
            task_repeats.made_at(berlin, date(2027, 3, 29)), at("2027-03-29", "00:05", 2)
        )
        cairo = rule("daily", zone="Africa/Cairo")
        self.assertEqual(
            task_repeats.made_at(cairo, date(2026, 4, 24)), at("2026-04-24", "01:00", 3)
        )


@override_settings(TASK_REPEATS_ENABLED=True)
class _Repeats(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        CustomUser.objects.filter(pk__in=[self.user.pk, self.user2.pk]).update(timezone=TOKYO)
        self.user.refresh_from_db()
        self.user2.refresh_from_db()
        self.project = self.new_project("Office", "OFF", self.user)
        ProjectMembers.objects.create(team=self.team, project=self.project, attendee=self.user2)
        self.task = self.new_task(
            "Send the invoices", due_date=date(2026, 11, 25), assignee=self.user2
        )
        plan = mock.patch("origin.services.task_repeats.plan_allows", return_value=True)
        self.plan = plan.start()
        self.addCleanup(plan.stop)
        self.client.force_authenticate(user=self.user)
        self.url = f"/api/v2/task/{self.task.task_id}/repeat/"

    def new_project(self, name, code, owner):
        project = ProjectMaster.objects.create(
            team=self.team, project_name=name, code=code, owner=owner, project_system_user=owner
        )
        ProjectMembers.objects.get_or_create(team=self.team, project=project, attendee=owner)
        return project

    def new_task(self, title, **extra):
        values = {
            "team": self.team,
            "project": self.project,
            "reporter": self.user,
            "status": "Open",
        }
        return TaskMaster.objects.create(title=title, **{**values, **extra})

    def set(self, task=None, user=None, now=None, **data):
        data = data or {"frequency": "monthly", "monthDay": 25}
        return task_repeats.set_rule(
            (task or self.task).task_id, user or self.user, data, now=now or at("2026-11-20")
        )

    def run_at(self, day, clock="00:06", **kwargs):
        return task_repeats.run_due(now=at(day, clock), **kwargs)

    def of(self, r):
        """The dates of the repeat's tasks."""
        return [
            str(d) for d in r.tasks.order_by("repeat_date").values_list("repeat_date", flat=True)
        ]

    def newest(self, r):
        return r.tasks.order_by("-repeat_date").first()

    def notices(self, user=None):
        rows = InboxItems.objects.filter(
            receiver=user or self.user, item_optionals__kind="task_repeat"
        )
        return [row.item_optionals["reason"] for row in rows.order_by("item_id")]


class RunTests(_Repeats):
    def test_the_next_task_is_made_on_its_date_and_once(self):
        r = self.set()
        self.assertEqual(
            (r.next_date, r.time_zone, r.owner), (date(2026, 12, 25), TOKYO, self.user)
        )
        self.assertEqual(self.run_at("2026-12-24", "23:59").due, 0)
        self.assertEqual(self.run_at("2026-12-25").created, 1)
        self.assertEqual(self.run_at("2026-12-25").created, 0)
        self.assertEqual(self.of(r), ["2026-11-25", "2026-12-25"])
        made = self.newest(r)
        self.assertEqual(
            (made.due_date, made.status, made.reporter), (date(2026, 12, 25), "Open", self.user)
        )
        r.refresh_from_db()
        self.assertEqual(r.next_date, date(2027, 1, 25))
        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.due_date), ("Open", date(2026, 11, 25)))

    def test_days_before(self):
        r = self.set(frequency="monthly", monthDay=25, daysBefore=3)
        self.assertEqual(self.run_at("2026-12-21").due, 0)
        self.assertEqual(self.run_at("2026-12-22").created, 1)
        self.assertEqual(self.newest(r).due_date, date(2026, 12, 25))

    def test_a_second_run_with_the_old_rule_in_hand_makes_nothing(self):
        r = self.set()
        stale = TaskRepeat.objects.select_related("project__owner", "owner").get(pk=r.pk)
        self.run_at("2026-12-25")
        out = task_repeats.RepeatSummary()
        # As if both had looked before either had written.
        with mock.patch.object(TaskMaster.objects, "filter", wraps=TaskMaster.objects.filter):
            self.assertFalse(task_repeats._make(stale, date(2026, 12, 25), out))
        self.assertEqual((out.created, r.tasks.count()), (0, 2))

    def test_a_late_run_does_not_pause_what_another_just_made(self):
        r = self.set()
        stale = TaskRepeat.objects.select_related("project__owner", "owner").get(pk=r.pk)
        self.run_at("2026-12-25")
        out = task_repeats.RepeatSummary()
        with mock.patch.object(task_repeats, "MAX_OPEN_TASKS", 2):
            task_repeats._make(stale, date(2026, 12, 25), out)
        r.refresh_from_db()
        self.assertEqual((r.state, out.paused, self.notices()), (State.ACTIVE, 0, []))

    def test_an_error_in_the_plan_check_does_not_stop_the_due_ones(self):
        self.set()
        with (
            mock.patch.object(task_repeats, "_resume_for_plan", side_effect=RuntimeError),
            self.assertLogs("origin.services.task_repeats", "ERROR"),
        ):
            self.assertEqual(self.run_at("2026-12-25").created, 1)

    def test_an_error_in_the_repeats_does_not_stop_the_reports(self):
        with (
            mock.patch("origin.services.task_repeats.run_due", side_effect=RuntimeError),
            mock.patch(
                "origin.services.schedules.run_due", return_value=mock.MagicMock(max_late_seconds=0)
            ) as reports,
            self.assertLogs("origin.schedules", "ERROR"),
        ):
            call_command("schedule_tick", stdout=mock.MagicMock())
        reports.assert_called_once()

    def test_the_database_refuses_a_second_task_for_a_date(self):
        r = self.set()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.new_task("Again", repeat=r, repeat_date=date(2026, 11, 25))

    def test_a_failed_create_does_not_use_up_the_date(self):
        r = self.set()
        with (
            mock.patch(
                "origin.services.task_create.sync_task_collaborators", side_effect=RuntimeError
            ),
            self.assertLogs("origin.services.task_repeats", "ERROR"),
        ):
            self.assertEqual(self.run_at("2026-12-25").failed, 1)
        self.assertEqual(self.of(r), ["2026-11-25"])
        self.assertEqual(self.run_at("2026-12-25", "00:11").created, 1)

    def test_missed_dates_are_made_and_the_oldest_beyond_seven_are_not(self):
        r = self.set(frequency="daily", now=at("2026-11-25"))
        with mock.patch.object(task_repeats, "MAX_OPEN_TASKS", 99):
            out = self.run_at("2026-12-05")
        self.assertEqual((out.created, out.skipped), (7, 3))
        self.assertEqual(
            self.of(r)[1:],
            [f"2026-{d}" for d in ("11-29", "11-30", "12-01", "12-02", "12-03", "12-04", "12-05")],
        )

    def test_what_the_budget_leaves_is_made_on_the_next_tick(self):
        r = self.set()
        self.assertEqual(self.run_at("2026-12-25", budget_seconds=0).deferred, 1)
        self.assertEqual(self.run_at("2026-12-25").created, 1)
        self.assertEqual(r.tasks.count(), 2)

    def test_a_deleted_task_of_a_date_is_not_made_again(self):
        r = self.set()
        self.run_at("2026-12-25")
        TaskMaster.objects.filter(pk=self.newest(r).pk).update(is_deleted=True)
        TaskRepeat.objects.filter(pk=r.pk).update(
            next_date=date(2026, 12, 25), next_run_at=at("2026-12-25", "00:05")
        )
        self.assertEqual(self.run_at("2026-12-25").created, 0)
        r.refresh_from_db()
        self.assertEqual((r.tasks.count(), r.next_date), (2, date(2027, 1, 25)))

    def test_the_monthly_number_counts_it_and_never_stops_it(self):
        self.set()
        with mock.patch("origin.search_engine.quota.get_quota", return_value=0):
            self.assertEqual(self.run_at("2026-12-25").created, 1)
        used = ModelUsageCounter.objects.filter(user_id=self.user.id, model_name=TASK_CREATE_KEY)
        self.assertEqual(sum(used.values_list("count", flat=True)), 1)

    def test_an_inbox_line_and_no_push_no_email(self):
        self.set()
        with (
            mock.patch.object(webpush_dispatch, "_off_request") as push,
            mock.patch("origin.services.email_enqueue.enqueue_email_for_activities") as mail,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.run_at("2026-12-25")
        row = Activity.objects.get(recipient=self.user2)
        self.assertIs(row.meta["quiet"], True)  # The open app keeps quiet too (MIP-4152).
        card = Message.objects.get(task_id=row.meta.get("taskId") or row.message.task_id)
        self.assertIs(card.metadata["quiet"], True)  # For the others in the project.
        push.assert_not_called()
        mail.assert_not_called()

    def test_the_owner_who_is_the_assignee_has_the_line_too(self):
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=self.user)
        self.set()
        self.run_at("2026-12-25")
        self.assertEqual(Activity.objects.filter(recipient=self.user).count(), 1)

    def test_the_switch_off_runs_nothing(self):
        r = self.set()
        with override_settings(TASK_REPEATS_ENABLED=False):
            self.assertEqual(self.run_at("2026-12-25"), task_repeats.RepeatSummary())
        self.assertEqual(r.tasks.count(), 1)

    def test_the_tick_runs_repeats_before_the_reports(self):
        order = []
        with (
            mock.patch(
                "origin.services.task_repeats.run_due",
                side_effect=lambda **k: order.append("repeats") or task_repeats.RepeatSummary(),
            ),
            mock.patch(
                "origin.services.schedules.run_due",
                side_effect=lambda **k: (
                    order.append("reports") or mock.MagicMock(max_late_seconds=0)
                ),
            ),
        ):
            call_command("schedule_tick", stdout=mock.MagicMock())
        self.assertEqual(order, ["repeats", "reports"])


class CopyTests(_Repeats):
    def test_what_is_copied_and_what_is_not(self):
        field = ProjectCustomField.objects.create(
            project=self.project, team=self.team, field_name="Client", field_type="text"
        )
        when = ProjectCustomField.objects.create(
            project=self.project, team=self.team, field_name="Sent", field_type="date"
        )
        box = {
            "type": "checkListItem",
            "props": {"checked": True},
            "content": [],
            "children": [
                {"type": "checkListItem", "props": {"checked": True}, "content": [], "children": []}
            ],
        }
        TaskMaster.objects.filter(pk=self.task.pk).update(
            status="Closed",
            priority="High",
            effort_level="Low",
            content=[box],
            tags=[{"tagName": "money"}],
            start_date=date(2026, 11, 20),
            thread_id="t",
            chat_id="c",
            links=[
                {"url": "https://example.com/a", "title": "A"},
                {"url": "https://github.com/o/r/pull/7", "title": "PR"},
            ],
            custom_field_values={str(field.pk): "ACME", str(when.pk): "2026-11-25"},
        )
        self.task.collaborators.add(self.user2)
        self.new_task("A sub-task", parent_task_id=self.task.task_id)
        r = self.set()
        self.run_at("2026-12-25")
        new = self.newest(r)
        self.assertEqual(
            (new.title, new.assignee, new.priority, new.effort_level),
            ("Send the invoices", self.user2, "High", "Low"),
        )
        self.assertEqual(new.tags, [{"tagName": "money"}])
        self.assertEqual([link["title"] for link in new.links], ["A"])
        self.assertEqual(new.custom_field_values, {str(field.pk): "ACME"})
        self.assertEqual(list(new.collaborators.all()), [self.user2])
        self.assertFalse(new.content[0]["props"]["checked"])
        self.assertFalse(new.content[0]["children"][0]["props"]["checked"])
        self.assertEqual((new.start_date, new.thread_id, new.chat_id), (None, None, None))
        self.assertFalse(TaskMaster.objects.filter(parent_task_id=new.task_id).exists())
        self.task.refresh_from_db()
        self.assertTrue(self.task.content[0]["props"]["checked"])

    def test_from_the_newest_that_is_not_deleted(self):
        r = self.set()
        self.run_at("2026-12-25")
        TaskMaster.objects.filter(pk=self.newest(r).pk).update(title="Send the invoices, by post")
        self.run_at("2027-01-25")
        self.assertEqual(self.newest(r).title, "Send the invoices, by post")
        TaskMaster.objects.filter(repeat=r).exclude(pk=self.task.pk).update(is_deleted=True)
        self.run_at("2027-02-25")
        self.assertEqual(self.newest(r).title, "Send the invoices")

    def test_in_its_milestone_and_under_its_parent_until_they_close(self):
        m = create_milestone(self.project, reporter_id=str(self.user.id), title="Q4")
        m.refresh_from_db()
        parent = self.new_task("Books", milestone=m, parent_task_id=m.task_id)
        TaskMaster.objects.filter(pk=self.task.pk).update(
            milestone=m, parent_task_id=parent.task_id
        )
        r = self.set()

        def place():
            new = self.newest(r)
            return new.milestone_id, new.parent_task_id

        self.run_at("2026-12-25")
        self.assertEqual(place(), (m.milestone_id, parent.task_id))
        TaskMaster.objects.filter(pk=parent.pk).update(status="Closed")
        self.run_at("2027-01-25")
        self.assertEqual(place(), (m.milestone_id, m.task_id))
        m.status = "Closed"
        m.save()
        TaskMaster.objects.filter(pk=m.task_id).update(status="Closed")
        self.run_at("2027-02-25")
        self.assertEqual(place(), (None, None))

    def test_a_deleted_parent(self):
        parent = self.new_task("Books")
        TaskMaster.objects.filter(pk=self.task.pk).update(parent_task_id=parent.task_id)
        TaskMaster.objects.filter(pk=parent.pk).update(is_deleted=True)
        r = self.set()
        self.run_at("2026-12-25")
        self.assertIsNone(self.newest(r).parent_task_id)


class PausesItselfTests(_Repeats):
    def state(self, r):
        r.refresh_from_db()
        return r.state, r.paused_reason, r.next_date

    def test_ten_open_tasks(self):
        r = self.set(frequency="daily", now=at("2026-11-25"))
        for n in range(1, 13):
            self.run_at(str(date(2026, 11, 25) + timedelta(days=n)))
        self.assertEqual(r.tasks.count(), 10)
        self.assertEqual(self.state(r), (State.PAUSED, Reason.TOO_MANY_OPEN, None))
        self.assertEqual(self.notices(), ["too_many_open"])
        with self.assertRaises(task_repeats.RepeatRefused) as refused:
            task_repeats.resume(self.task.task_id, self.user)
        self.assertEqual(refused.exception.code, "too_many_open")
        r.tasks.update(status="Closed")
        task_repeats.resume(self.task.task_id, self.user, now=at("2026-12-20"))
        self.assertEqual(self.state(r), (State.ACTIVE, "", date(2026, 12, 20)))

    def test_all_its_tasks_deleted(self):
        r = self.set()
        r.tasks.update(is_deleted=True)
        self.assertEqual(self.run_at("2026-12-25").paused, 1)
        self.assertEqual(self.state(r)[1], Reason.NO_TASKS)
        self.assertEqual(self.notices(), ["no_tasks"])

    def test_the_plan_is_lost_and_comes_back(self):
        r = self.set()
        self.plan.return_value = False
        self.assertEqual(self.run_at("2026-12-25").paused, 1)
        self.assertEqual(self.state(r)[:2], (State.PAUSED, Reason.PLAN))
        self.assertEqual(self.run_at("2026-12-26").resumed, 0)
        self.plan.return_value = True
        self.assertEqual(self.run_at("2026-12-28").resumed, 1)
        self.assertEqual(self.state(r), (State.ACTIVE, "", date(2027, 1, 25)))
        self.assertEqual(self.notices(), ["plan"])

    def test_a_persons_own_pause_does_not_end_with_the_plan(self):
        r = self.set()
        self.plan.return_value = False
        self.run_at("2026-12-25")
        task_repeats.pause(self.task.task_id)
        self.plan.return_value = True
        self.assertEqual(self.run_at("2026-12-28").resumed, 0)
        self.assertEqual(self.state(r)[1], Reason.MANUAL)

    def test_an_archived_project_waits_and_nothing_is_made_up(self):
        r = self.set()
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        self.assertEqual(self.run_at("2026-12-25").created, 0)
        self.assertEqual(self.run_at("2027-01-25").created, 0)
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=None)
        self.assertEqual(self.run_at("2027-02-01").created, 0)
        self.assertEqual(self.run_at("2027-02-25").created, 1)
        self.assertEqual(self.of(r), ["2026-11-25", "2027-02-25"])


class PeopleTests(_Repeats):
    def leave(self, user):
        TeamMembers.objects.filter(team=self.team, attendee=user).delete()
        ProjectMembers.objects.filter(project=self.project, attendee=user).delete()

    def test_the_owner_leaves_and_the_project_owner_has_it(self):
        r = self.set(user=self.user2)
        self.leave(self.user2)
        self.assertEqual(self.run_at("2026-12-25").created, 1)
        r.refresh_from_db()
        self.assertEqual((r.owner, self.newest(r).reporter), (self.user, self.user))

    def test_an_account_is_deleted(self):
        r = self.set(user=self.user2)
        task_repeats.hand_over_from(self.user2)
        r.refresh_from_db()
        self.assertEqual(r.owner, self.user)
        task_repeats.hand_over_from(self.user)
        r.refresh_from_db()
        self.assertIsNone(r.owner)

    def test_nobody_can_make_it(self):
        r = self.set()
        CustomUser.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.run_at("2026-12-25").paused, 1)
        r.refresh_from_db()
        self.assertEqual(r.paused_reason, Reason.NO_OWNER)
        self.assertEqual(self.notices(), [])

    def test_the_assignee_left(self):
        r = self.set()
        self.leave(self.user2)
        self.run_at("2026-12-25")
        self.assertIsNone(self.newest(r).assignee)
        self.assertEqual(self.notices(), ["no_assignee"])

    def test_the_assignee_is_removed_and_their_work_unassigned(self):
        self.set()
        self.leave(self.user2)
        member_removal.unassign_open_work(self.team.team_id, self.user2.id)
        self.assertEqual(self.notices(), ["no_assignee"])

    def test_the_one_who_left_was_the_owner_too(self):
        r = self.set(user=self.user2)
        self.leave(self.user2)
        member_removal.unassign_open_work(self.team.team_id, self.user2.id)
        r.refresh_from_db()
        self.assertEqual(
            (r.owner, self.notices(), self.notices(self.user2)), (self.user, ["no_assignee"], [])
        )


class OtherChangesTests(_Repeats):
    def test_becoming_a_milestone_stops_it(self):
        r = self.set()
        convert_task_to_milestone(self.task.task_id)
        r.refresh_from_db()
        self.assertEqual((r.state, r.next_date), (State.STOPPED, None))

    def test_an_older_task_that_became_somebody_elses_does_not_stop_it(self):
        other = self.new_project("Finance", "FIN", self.user)
        r = self.set()
        self.run_at("2026-12-25")
        self.task.refresh_from_db()
        move_task_to_project(self.task, other.project_id)
        convert_task_to_milestone(self.task.task_id)
        r.refresh_from_db()
        self.assertEqual(r.state, State.ACTIVE)

    def test_a_moved_task_leaves_it_and_it_goes_on_where_it_was(self):
        other = self.new_project("Finance", "FIN", self.user)
        r = self.set()
        self.run_at("2026-12-25")
        moved = self.newest(r)
        move_task_to_project(moved, other.project_id)
        moved.refresh_from_db()
        self.assertEqual((moved.repeat_id, moved.repeat_date), (None, None))
        self.run_at("2027-01-25")
        self.assertEqual(self.newest(r).project, self.project)
        for task in r.tasks.all():
            move_task_to_project(task, other.project_id)
        self.assertEqual(self.run_at("2027-02-25").paused, 1)
        self.assertEqual(self.notices(), ["no_tasks"])


class PicturesTests(_Repeats):
    def setUp(self):
        super().setUp()
        self.name = f"tasks/{self.task.task_id}/shot.png"
        TaskBodyAttachmentFact.objects.create(
            task=self.task, uploader=self.user, body_attachment_url=self.name, size_bytes=9
        )
        self.r = self.set()
        self.run_at("2026-12-25")
        self.run_at("2027-01-25")

    def test_the_files_stay_while_a_copy_shows_them(self):
        first, second, third = self.r.tasks.order_by("repeat_date")
        self.assertEqual(stored_files_of_tasks([first.task_id]), ([], 1))
        rows = TaskBodyAttachmentFact.objects.filter(body_attachment_url=self.name)
        self.assertEqual(
            sorted(rows.values_list("task_id", "size_bytes")),
            sorted([(first.task_id, 9), (second.task_id, 0), (third.task_id, 0)]),
        )

    def test_who_can_open_the_copy_sees_them_and_nobody_else(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).delete()
        TaskMaster.objects.filter(pk=self.task.pk).update(assignee=None)
        self.assertTrue(_may_read_media(self.name, self.user2.id))
        self.r.tasks.update(assignee=None)
        self.assertFalse(_may_read_media(self.name, self.user2.id))
        # A row a person could make by hand names no repeat, so it opens nothing.
        own = self.new_task("Mine", assignee=self.user2)
        TaskBodyAttachmentFact.objects.create(
            task=own, uploader=self.user2, body_attachment_url=self.name
        )
        self.assertFalse(_may_read_media(self.name, self.user2.id))


class ApiTests(_Repeats):
    MONTHLY = {"frequency": "monthly", "monthDay": 25, "daysBefore": 3}

    def put(self, **data):
        return self.client.put(self.url, data or self.MONTHLY, format="json")

    def row(self, **params):
        res = self.client.get(
            "/api/v2/task/getProjectTasks/",
            {"team_id": str(self.team.team_id), "project_id": self.project.project_id, **params},
        )
        rows = {r["id"]: r for r in res.json()["data"]["tasks"]}
        return rows.get(str(self.task.task_id))

    def test_set_read_pause_resume_stop(self):
        self.assertEqual(self.client.get(self.url).json(), {"repeat": None, "planAllows": True})
        body = self.put().json()["repeat"]
        self.assertEqual(
            {
                k: body[k]
                for k in (
                    "frequency",
                    "weekdays",
                    "monthDay",
                    "daysBefore",
                    "state",
                    "date",
                    "timeZone",
                    "pausedReason",
                    "earlierOpen",
                )
            },
            {
                "frequency": "monthly",
                "weekdays": [],
                "monthDay": 25,
                "daysBefore": 3,
                "state": "active",
                "date": "2026-11-25",
                "timeZone": TOKYO,
                "pausedReason": None,
                "earlierOpen": {"count": 0, "taskId": None},
            },
        )
        self.assertEqual(body["owner"]["userId"], str(self.user.id))
        self.assertIsNotNone(body["nextDate"])
        paused = self.client.patch(self.url, {"paused": True}, format="json").json()["repeat"]
        self.assertEqual(
            (paused["state"], paused["pausedReason"], paused["nextDate"]),
            ("paused", "manual", None),
        )
        changed = self.put(frequency="weekly", weekdays=[4, 0, 4]).json()["repeat"]
        self.assertEqual(
            (changed["state"], changed["weekdays"], changed["id"]), ("paused", [0, 4], body["id"])
        )
        self.assertEqual(
            self.client.patch(self.url, {"paused": False}, format="json").json()["repeat"]["state"],
            "active",
        )
        self.assertEqual(self.client.delete(self.url).json()["repeat"], None)
        self.assertEqual(self.client.delete(self.url).status_code, 200)
        self.assertEqual(
            self.client.patch(self.url, {"paused": True}, format="json").status_code, 404
        )
        self.assertNotEqual(self.put().json()["repeat"]["id"], body["id"])

    def test_what_is_no_rule(self):
        for data in (
            {"frequency": "yearly"},
            {"frequency": "weekly"},
            {"frequency": "weekly", "weekdays": [7]},
            {"frequency": "weekly", "weekdays": [True]},
            {"frequency": "weekly", "weekdays": "1"},
            {"frequency": "monthly"},
            {"frequency": "monthly", "monthDay": 32},
            {"frequency": "monthly", "monthDay": "25"},
            {"frequency": "monthly", "monthDay": 5, "daysBefore": 2},
            {"frequency": "daily", "daysBefore": 1},
            {"frequency": ["daily"]},
        ):
            self.assertEqual(self.put(**data).status_code, 400, data)
        self.assertEqual(self.client.put(self.url, [1], format="json").status_code, 400)
        self.assertEqual(
            self.client.patch(self.url, {"paused": "yes"}, format="json").status_code, 400
        )
        self.assertFalse(TaskRepeat.objects.exists())

    def test_who_may(self):
        self.client.force_authenticate(user=self.user2)
        self.assertEqual(self.put().status_code, 200)
        stranger = CustomUser.objects.create_user(username="s", email="s@example.com", password="x")
        self.client.force_authenticate(user=stranger)
        for call in (
            self.client.get,
            self.client.delete,
            lambda url: self.put(),
            lambda url: self.client.patch(url, {"paused": True}, format="json"),
        ):
            self.assertEqual(call(self.url).status_code, 404)
        self.assertEqual(TaskRepeat.objects.get().state, State.ACTIVE)

    def test_an_assignee_who_is_not_on_the_project_cannot_set_it(self):
        ProjectMembers.objects.filter(project=self.project, attendee=self.user2).delete()
        self.client.force_authenticate(user=self.user2)
        self.assertEqual(
            (self.put().status_code, self.put().json()["code"]), (403, "not_on_project")
        )

    def test_an_archived_project(self):
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        self.assertEqual(self.put().status_code, 409)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_the_plan(self):
        self.put()
        self.plan.return_value = False
        self.assertEqual(
            (self.put().status_code, self.put().json()["code"]), (403, "plan_required")
        )
        self.assertFalse(self.client.get(self.url).json()["planAllows"])
        self.assertEqual(
            self.client.patch(self.url, {"paused": True}, format="json").status_code, 200
        )
        self.assertEqual(
            self.client.patch(self.url, {"paused": False}, format="json").status_code, 403
        )
        self.assertEqual(self.client.delete(self.url).status_code, 200)

    def test_twenty_active_in_a_project(self):
        values = {
            "project": self.project,
            "owner": self.user,
            "frequency": "daily",
            "time_zone": TOKYO,
        }
        TaskRepeat.objects.bulk_create([TaskRepeat(**values) for _ in range(20)])
        self.assertEqual(
            (self.put().status_code, self.put().json()["code"]), (409, "too_many_repeats")
        )
        TaskRepeat.objects.filter(pk=TaskRepeat.objects.first().pk).update(state=State.PAUSED)
        self.assertEqual(self.put().status_code, 200)
        self.assertEqual(self.put().status_code, 200)

    def test_a_milestone_cannot_repeat(self):
        convert_task_to_milestone(self.task.task_id)
        self.assertEqual(self.put().json()["code"], "cannot_repeat")

    def test_the_lists_and_the_detail_name_it(self):
        self.set()
        self.run_at("2026-12-25")
        new = TaskMaster.objects.get(repeat_date=date(2026, 12, 25))
        mine = {
            "id": new.repeat_id,
            "frequency": "monthly",
            "weekdays": [],
            "monthDay": 25,
            "daysBefore": 0,
            "state": "active",
            "date": "2026-11-25",
        }
        team = {"team_id": str(self.team.team_id)}
        self.assertEqual(self.row()["repeat"], mine)
        page = self.client.get("/api/v2/task/getTeamTasksPage/", team).json()["tasks"]
        self.assertEqual({r["id"]: r["repeat"] for r in page}[str(self.task.task_id)], mine)
        full = self.client.get(
            "/api/v2/task/getTask/",
            {**team, "project_id": self.project.project_id, "task_id": new.task_id},
        ).json()[0]
        self.assertEqual(full["repeat"]["earlierOpen"], {"count": 1, "taskId": self.task.task_id})
        self.client.force_authenticate(user=self.user2)
        assigned = self.client.get("/api/v2/task/getMyAssignedTasks/", team).json()
        self.assertEqual({r["id"]: r["repeat"] for r in assigned}[self.task.task_id], mine)

    def test_a_list_that_holds_its_rows_hears_of_a_change(self):
        TaskMaster.objects.update(ts_updated_at=at("2026-11-01"), last_progress_at=None)
        since = (timezone.now() + timedelta(minutes=30)).isoformat()
        self.assertIsNone(self.row(since=since))
        before = TaskMaster.objects.get(pk=self.task.pk).ts_updated_at
        self.put()
        TaskRepeat.objects.update(ts_changed_at=timezone.now() + timedelta(hours=1))
        self.assertEqual(self.row(since=since)["repeat"]["state"], "active")
        self.client.delete(self.url)
        TaskRepeat.objects.update(ts_changed_at=timezone.now() + timedelta(hours=1))
        self.assertIsNone(self.row(since=since)["repeat"])
        self.assertEqual(TaskMaster.objects.get(pk=self.task.pk).ts_updated_at, before)

    def test_one_query_for_the_repeats_of_a_list(self):
        def cost():
            cache.clear()
            with CaptureQueriesContext(connection) as seen:
                self.row()
            return len(seen)

        none = cost()
        for n in range(5):
            self.set(task=self.new_task(f"T{n}"))
        self.assertLessEqual(cost(), none + 1)

    @override_settings(TASK_REPEATS_ENABLED=False)
    def test_the_switch_off_is_as_before(self):
        r = task_repeats.set_rule(self.task.task_id, self.user, self.MONTHLY)
        for call in (
            self.client.get,
            self.client.delete,
            lambda url: self.put(),
            lambda url: self.client.patch(url, {"paused": True}, format="json"),
        ):
            self.assertEqual(call(self.url).status_code, 404)
        self.assertNotIn("repeat", self.row())
        full = self.client.get(
            "/api/v2/task/getTask/",
            {
                "team_id": str(self.team.team_id),
                "project_id": self.project.project_id,
                "task_id": self.task.task_id,
            },
        ).json()[0]
        self.assertNotIn("repeat", full)
        self.assertNotIn("task_repeats", self.client.get("/api/v2/runtime-config/").json())
        r.refresh_from_db()
        self.assertEqual(r.state, State.ACTIVE)

    def test_the_config_names_it(self):
        self.assertTrue(self.client.get("/api/v2/runtime-config/").json()["task_repeats"])

    def test_a_task_write_neither_sets_nor_shows_it(self):
        r = self.set()
        other = self.new_task("Other")
        res = self.client.put(
            "/api/v2/task/",
            {
                "task_id": other.task_id,
                "title": "Other 2",
                "repeat": r.pk,
                "repeat_date": "2026-01-01",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        other.refresh_from_db()
        self.assertEqual((other.title, other.repeat_id, other.repeat_date), ("Other 2", None, None))
        self.assertNotIn("repeat", res.json().get("task", {}))
