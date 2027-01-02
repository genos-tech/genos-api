"""The buttons of a tidy report (MIP-4100): what each changes, what Undo puts back, and what is
left alone because it moved on, is not the person's to change, or is behind the switch.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.core import signing
from django.test.utils import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from origin.models.project.prj_models import ProjectMaster, ProjectMembers, ProjectStatus
from origin.models.task.milestone_models import MilestoneMaster
from origin.models.task.task_activity_models import TaskActivity
from origin.models.task.task_delivery_models import TaskDelivery
from origin.models.task.task_models import TaskComments, TaskDependency, TaskMaster
from origin.services import importance, project_tidy, schedule_delivery, tidy_fix
from origin.services.schedule_jobs import SHARED_KEY
from origin.tests.test_tidy_check import TidyBase


class FixBase(TidyBase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def seen(self, task) -> str:
        return project_tidy.stamp(project_tidy.read_row(task.task_id))

    def post(self, url, body):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, body, format="json")

    def fix(self, task, code, **body):
        body.setdefault("seen", self.seen(task))
        return self.post(f"/api/v2/task/{task.task_id}/tidy-fix/", {"code": code, **body})

    def same_url(self, drop, keep):
        return f"/api/v2/task/{drop.task_id}/same-as/{keep.task_id}/"

    def mark(self, drop, keep):
        body = {"seen": self.seen(drop), "other_seen": self.seen(keep)}
        return self.post(self.same_url(drop, keep), body)

    def preview(self, drop, keep):
        return self.client.get(
            self.same_url(drop, keep), {"seen": self.seen(drop), "other_seen": self.seen(keep)}
        )

    def undo(self, res):
        return self.post("/api/v2/task/tidy-undo/", {"undo": res.data["undo"]})

    def now_is(self, task):
        task.refresh_from_db()
        return task

    def status_of(self, task):
        return self.now_is(task).status

    def blocks(self, blocker, blocked):
        return TaskDependency.objects.create(
            blocker_task=blocker, blocked_task=blocked, team=self.team, created_by=self.user
        )

    def edges(self):
        return set(TaskDependency.objects.values_list("blocker_task_id", "blocked_task_id"))

    def comments(self, task):
        return list(TaskComments.objects.filter(task=task, is_deleted=False))

    def other_project(self, *members, code="SEC"):
        project = ProjectMaster.objects.create(
            team=self.team,
            project_name=f"Shop {code}",
            code=code,
            owner=self.user2,
            project_system_user=self.user2,
        )
        for user in members:
            ProjectMembers.objects.create(team=self.team, project=project, attendee=user)
        return project

    def rows_of(self, report):
        return {i["task_id"]: i for i in self.rows(report)}


class TestTheLinesButtons(FixBase):
    def test_each_line_carries_the_one_press_that_fixes_it(self):
        today = self.local_today()
        stuck = self.make_task("Stuck", status="Blocked")
        silent = self.make_task("Silent", status="WIP", assignee=self.user2)
        self.touch(silent, days=20)
        waiting = self.make_task("Waiting quietly", status="Pending")
        self.touch(waiting, days=40)
        dated = self.make_task("Backwards", start_date=today + timedelta(9), due_date=today)
        old = self.make_task("Fix the login page on Safari")
        twin = self.make_task("Login page fix for Safari")

        lines = self.rows_of(self.run_tidy(project_id=self.pid))

        self.assertEqual(
            lines[stuck.task_id]["fix"],
            {"code": "nothing_blocks", "seen": self.seen(stuck), "to": "Open"},
        )
        self.assertEqual(lines[silent.task_id]["fix"]["to"], "Open")
        self.assertEqual(lines[silent.task_id]["fix"]["owner"], self.user2.username)
        # Its own code: an older app, which draws one button from `code` and `to`, shows none.
        self.assertEqual(
            lines[waiting.task_id]["fix"],
            {"code": "still_needed", "seen": self.seen(waiting), "to": "Rejected"},
        )
        start, due = lines[dated.task_id]["fix"]["moves"]
        self.assertEqual(
            (start["who"], start["field"], start["to"]),
            ("start", "start_date", today.isoformat()),
        )
        self.assertEqual(
            (due["who"], due["field"], due["to"]),
            ("due", "due_date", (today + timedelta(9)).isoformat()),
        )
        self.assertEqual(
            lines[twin.task_id]["fix"],
            {"code": "same", "seen": self.seen(twin), "other_seen": self.seen(old)},
        )

    def test_a_loose_task_is_offered_the_place_its_title_belongs_to(self):
        _stone, billing = self.milestone("Invoice export")
        for title in ("Alpha", "Beta", "Gamma"):
            self.make_task(title, parent_task_id=billing.task_id)
        loose = self.make_task("Invoice export header row")
        nowhere = self.make_task("Water the plants")

        lines = self.rows_of(self.run_tidy(project_id=self.pid))

        self.assertEqual(lines[loose.task_id]["fix"]["parent"]["task_id"], billing.task_id)
        # Nothing to offer: the person picks the place.
        self.assertEqual(
            lines[nowhere.task_id]["fix"], {"code": "no_place", "seen": self.seen(nowhere)}
        )

    def test_the_stored_report_keeps_the_button_and_drops_one_it_does_not_know(self):
        stuck = self.make_task("Stuck", status="Blocked")
        report = self.run_tidy(project_id=self.pid)
        body = schedule_delivery.clean_report(report, "tidy_check")
        self.assertEqual(body["sections"][0]["items"][0]["fix"]["seen"], self.seen(stuck))
        for bad in ({"code": "delete_all", "seen": "a" * 16}, {"code": "quiet", "seen": "x"}, 3):
            self.assertIsNone(schedule_delivery.clean_fix(bad))

    def test_a_report_posted_in_a_chat_has_no_buttons(self):
        self.make_task("Stuck", status="Blocked")
        report = self.run_job("tidy_check", project_id=self.pid, **{SHARED_KEY: True})
        self.assertEqual([i for i in self.rows(report) if "fix" in i], [])


class TestStatusButtons(FixBase):
    def test_set_open_when_nothing_blocks_and_undo_brings_the_own_status_back(self):
        own = ProjectStatus.objects.create(project=self.project, name="On hold", category="Blocked")
        task = self.make_task("Stuck", status="Blocked", custom_status=own)

        res = self.fix(task, "nothing_blocks", to="Open")

        self.assertEqual((res.status_code, res.data["status"]), (200, "Open"))
        self.assertEqual((self.status_of(task), task.custom_status_id), ("Open", None))
        change = TaskActivity.objects.get(task=task, action_type="status_changed")
        self.assertEqual((change.actor_id, change.new_value), (self.user.id, "Open"))

        # The app has no transaction around the request, so commit hooks (the progress time among
        # them) run before Undo reads what the task looks like. A test's transaction would run
        # them after the answer.
        with patch("django.db.transaction.on_commit", lambda func, *_a, **_k: func()):
            undone = self.client.post(
                "/api/v2/task/tidy-undo/", {"undo": res.data["undo"]}, format="json"
            )
        self.assertEqual(undone.status_code, 200)
        self.assertEqual((self.status_of(task), task.custom_status_id), ("Blocked", own.status_id))
        # The button can be pressed again with what Undo answered.
        seen = undone.data["seen"][str(task.task_id)]
        self.assertEqual(self.fix(task, "nothing_blocks", to="Open", seen=seen).status_code, 200)

    def test_the_other_status_lines(self):
        parent = self.make_task("Released", status="Rejected")
        under = self.make_task("Write the notes", parent_task_id=parent.task_id)
        blocker = self.make_task("Order the parts")
        waits = self.make_task("Build it")
        self.blocks(blocker, waits)
        TaskMaster.objects.filter(pk=waits.pk).update(status="Open")
        done = self.make_task("Done below")
        self.make_task("Step", status="Closed", parent_task_id=done.task_id)

        for task, code, to in (
            (under, "under_finished", "Closed"),
            (waits, "still_waits", "Blocked"),
            (done, "all_done", "Closed"),
        ):
            with self.subTest(code=code):
                res = self.fix(task, code, to=to)
                self.assertEqual((res.status_code, self.status_of(task)), (200, to))
                self.assertEqual(self.undo(res).status_code, 200)
                self.assertEqual(self.status_of(task), "Open")

    def test_a_milestone_is_closed_on_the_milestone_and_its_row(self):
        stone, backing = self.milestone("Launch")
        step = self.make_task("Step", status="Closed", milestone=stone)
        self.assertEqual(step.milestone_id, stone.milestone_id)

        res = self.fix(backing, "all_done", to="Closed")

        self.assertEqual(res.status_code, 200)
        stone.refresh_from_db()
        self.assertEqual((stone.status, self.status_of(backing)), ("Closed", "Closed"))
        self.assertEqual(self.undo(res).status_code, 200)
        stone.refresh_from_db()
        self.assertEqual((stone.status, self.status_of(backing)), ("Open", "Open"))

    def test_a_task_that_changed_since_the_report_is_not_touched(self):
        task = self.make_task("Stuck", status="Blocked")
        seen = self.seen(task)
        TaskMaster.objects.filter(pk=task.pk).update(title="Stuck on the vendor")

        res = self.fix(task, "nothing_blocks", to="Open", seen=seen)

        self.assertEqual((res.status_code, res.data["code"]), (409, "changed"))
        self.assertEqual(self.status_of(task), "Blocked")

    def test_a_line_that_is_no_longer_true_is_not_acted_on(self):
        task = self.make_task("Stuck", status="Blocked")
        seen = self.seen(task)
        # A blocker added since: the task's own row did not move.
        self.blocks(self.make_task("New reason"), task)

        res = self.fix(task, "nothing_blocks", to="Open", seen=seen)

        self.assertEqual((res.status_code, res.data["code"]), (409, "changed"))
        self.assertEqual(self.status_of(task), "Blocked")
        # Nor is a button made to set any status it likes.
        for code, to in (("nothing_blocks", "Closed"), ("quiet", "Open"), ("made_up", "Open")):
            self.assertEqual(self.fix(task, code, to=to).status_code, 409)

    def test_undo_is_refused_once_the_task_moved_on(self):
        task = self.make_task("Stuck", status="Blocked")
        res = self.fix(task, "nothing_blocks", to="Open")
        TaskMaster.objects.filter(pk=task.pk).update(status="WIP")

        undone = self.undo(res)

        self.assertEqual((undone.status_code, undone.data["code"]), (409, "changed"))
        self.assertEqual(self.status_of(task), "WIP")

    def test_who_may_press_and_undo(self):
        task = self.make_task("Stuck", status="Blocked")
        res = self.fix(task, "nothing_blocks", to="Open")
        self.client.force_authenticate(self.user2)
        self.assertEqual(self.undo(res).status_code, 404)
        self.client.force_authenticate(self.user)
        forged = signing.dumps({"u": str(self.user.id), "k": "status", "t": task.task_id})
        self.assertEqual(self.post("/api/v2/task/tidy-undo/", {"undo": forged}).status_code, 404)

        hidden = self.make_task(
            "Hidden",
            project=self.other_project(),
            status="Blocked",
            reporter=self.user2,
            assignee=self.user2,
        )
        self.assertEqual(self.fix(hidden, "nothing_blocks", to="Open").status_code, 404)
        self.assertEqual(self.status_of(hidden), "Blocked")

    def test_an_archived_project_is_left_alone(self):
        task = self.make_task("Stuck", status="Blocked")
        ProjectMaster.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        res = self.fix(task, "nothing_blocks", to="Open")
        self.assertEqual((res.status_code, res.data["code"]), (409, "archived"))

    @override_settings(TIDY_REPORT_ENABLED=False)
    def test_with_the_switch_off_no_route_is_there(self):
        task = self.make_task("Stuck", status="Blocked")
        other = self.make_task("Other")
        self.assertEqual(self.fix(task, "nothing_blocks", to="Open").status_code, 404)
        self.assertEqual(self.mark(other, task).status_code, 404)
        self.assertEqual(self.preview(other, task).status_code, 404)
        self.assertEqual(self.post("/api/v2/task/tidy-undo/", {"undo": "x"}).status_code, 404)
        self.assertEqual(self.status_of(task), "Blocked")


class TestPutUnder(FixBase):
    def test_undo_does_not_file_under_a_milestone_that_left_the_project(self):
        stone, _backing = self.milestone("Invoice export")
        _old, parent = self.milestone("Done work", status="Closed")
        task = self.make_task("Under finished", parent_task_id=parent.task_id)
        res = self.fix(task, "under_finished", parent_id=0)
        self.assertEqual(res.status_code, 200, res.data)
        # As a press on a task that was in a milestone with no parent leaves it.
        token = tidy_fix._token(
            str(self.user.id),
            k="move",
            t=task.task_id,
            to=0,
            n=tidy_fix._last_change(task.task_id, tidy_fix._PARENT),
            was=[None, stone.milestone_id],
        )
        MilestoneMaster.objects.filter(pk=stone.pk).update(project=self.other_project())

        back = self.post("/api/v2/task/tidy-undo/", {"undo": token})

        self.assertEqual((back.status_code, back.data["code"]), (409, "changed"))
        self.assertIsNone(self.now_is(task).milestone_id)

    def test_put_under_a_milestone_and_undo(self):
        stone, backing = self.milestone("Invoice export")
        loose = self.make_task("Invoice export header row")

        res = self.fix(loose, "no_place", parent_id=backing.task_id)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            (self.now_is(loose).parent_task_id, loose.milestone_id),
            (backing.task_id, stone.milestone_id),
        )
        self.assertEqual(self.undo(res).status_code, 200)
        self.assertEqual((self.now_is(loose).parent_task_id, loose.milestone_id), (None, None))

    def test_not_under_a_finished_task_a_task_of_another_project_or_itself(self):
        loose = self.make_task("Loose")
        finished = self.make_task("Done", status="Closed")
        elsewhere = self.make_task("Elsewhere", project=self.other_project(self.user))
        for parent in (finished, elsewhere, loose):
            with self.subTest(parent=parent.title):
                res = self.fix(loose, "no_place", parent_id=parent.task_id)
                self.assertEqual(res.status_code, 409)
        self.assertIsNone(self.now_is(loose).parent_task_id)
        self.assertEqual(self.fix(loose, "no_place", parent_id="1").status_code, 400)

    def test_never_under_a_task_it_waits_for(self):
        flow = self.make_task("Invoice export")
        self.make_task("Pick the columns", parent_task_id=flow.task_id)
        loose = self.make_task("Invoice export announcement", status="Blocked")
        self.blocks(flow, loose)

        check = project_tidy.check(
            [self.pid], str(self.team.team_id), today=self.local_today(), now=self.now
        )
        places = {f.task.task_id: f.other for f in check.findings if f.rule == "no_place"}
        self.assertIsNone(places.get(loose.task_id))
        self.assertEqual(self.fix(loose, "no_place", parent_id=flow.task_id).status_code, 409)
        self.assertIsNone(self.now_is(loose).parent_task_id)


class TestWhatUndoLeavesAlone(FixBase):
    """A later change by hand wins over Undo, also when it ends in the value the press set."""

    def test_a_status_picked_again_by_hand_is_not_overwritten(self):
        task = self.make_task("Waiting for nothing", status="Blocked")
        res = self.fix(task, "nothing_blocks", to="Open")
        own = ProjectStatus.objects.create(project=self.project, name="Next up", category="Open")
        with self.captureOnCommitCallbacks(execute=True):
            task = self.now_is(task)
            task.custom_status = own
            task.save()

        self.assertEqual(self.undo(res).status_code, 409)
        self.assertEqual(self.now_is(task).custom_status_id, own.status_id)

    def test_an_old_undo_does_not_reopen_what_was_rejected_by_hand_since(self):
        keep = self.make_task("Export the invoice list as CSV")
        drop = self.make_task("CSV export for the invoice list")
        res = self.mark(drop, keep)
        self.assertEqual(self.undo(res).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            drop = self.now_is(drop)
            drop.status = "Rejected"
            drop.save()

        self.assertEqual(self.undo(res).status_code, 409)
        self.assertEqual(self.status_of(drop), "Rejected")


class TestMarkKeepsOthersRight(FixBase):
    def setUp(self):
        super().setUp()
        self.keep = self.make_task("Export the invoice list as CSV")
        self.drop = self.make_task("CSV export for the invoice list")

    def test_undo_gives_back_a_status_the_new_links_had_changed(self):
        waiter = self.make_task("Send to the accountant")
        cause = self.make_task("Fix the date format")
        self.blocks(self.drop, waiter)
        self.blocks(cause, self.drop)
        for task in (self.keep, waiter):
            task = self.now_is(task)
            task.status = "WIP"
            task.save()

        res = self.mark(self.drop, self.keep)
        self.assertEqual((self.status_of(self.keep), self.status_of(waiter)), ("Blocked",) * 2)

        self.assertEqual(self.undo(res).status_code, 200)
        self.assertEqual((self.status_of(self.keep), self.status_of(waiter)), ("WIP", "WIP"))

    def test_a_task_in_an_archived_project_gets_no_new_link(self):
        elsewhere = self.other_project(self.user)
        waiter = self.make_task("Ship it", project=elsewhere)
        self.blocks(self.drop, waiter)
        ProjectMaster.objects.filter(pk=elsewhere.pk).update(archived_at=timezone.now())
        before = self.edges()

        self.assertEqual(self.preview(self.drop, self.keep).data["why"], "hidden_waiting")
        self.assertEqual(self.mark(self.drop, self.keep).data["mode"], "link_only")
        self.assertEqual(self.edges(), before)

    def test_across_projects_the_preview_counts_what_stops_waiting(self):
        waiter = self.make_task("Send to the accountant")
        self.blocks(self.drop, waiter)
        away = self.other_project(self.user)
        keep = self.make_task("Invoice CSV", project=away)

        data = self.preview(self.drop, keep).data
        self.assertEqual((data["mode"], data["freed"]), ("mark", 1))

    def test_no_sub_task_is_left_waiting_for_its_own_parent(self):
        step = self.make_task("Quote the fields", parent_task_id=self.drop.task_id)
        self.blocks(self.keep, step)

        self.assertEqual(self.preview(self.drop, self.keep).data["why"], "would_loop")
        self.assertEqual(self.mark(self.drop, self.keep).data["mode"], "link_only")
        self.assertEqual(self.now_is(step).parent_task_id, self.drop.task_id)

    def test_the_kept_task_never_starts_to_wait_for_its_own_parent(self):
        parent = self.make_task("Billing")
        keep = self.make_task("Invoice CSV", parent_task_id=parent.task_id)
        self.blocks(parent, self.drop)

        self.assertEqual(self.mark(self.drop, keep).status_code, 200)
        self.assertNotIn((parent.task_id, keep.task_id), self.edges())

    def test_a_branch_the_kept_task_has_already_is_left_as_it_is(self):
        def link(task, **over):
            return TaskDelivery.objects.create(
                task=task,
                team=self.team,
                repo_owner="acme",
                repo_name="app",
                branch="csv",
                state="branch",
                source="manual",
                **over,
            )

        mine = link(self.keep)
        link(self.drop, pr_number=7, pr_url="https://github.com/acme/app/pull/7")

        self.assertEqual(self.preview(self.drop, self.keep).data["pull_requests"], 0)
        self.assertEqual(self.undo(self.mark(self.drop, self.keep)).status_code, 200)
        mine.refresh_from_db()
        self.assertIsNone(mine.pr_url)


class TestMarkAsTheSame(FixBase):
    def setUp(self):
        super().setUp()
        self.keep = self.make_task("Export the invoice list as CSV")
        self.drop = self.make_task("CSV export for the invoice list", assignee=self.user2)

    def test_everything_open_moves_to_the_kept_task_and_undo_puts_it_back(self):
        step = self.make_task("Quote the fields", parent_task_id=self.drop.task_id)
        done = self.make_task("Sketch", status="Closed", parent_task_id=self.drop.task_id)
        waiter = self.make_task("Send to the accountant")
        cause = self.make_task("Fix the date format")
        self.blocks(self.drop, waiter)
        self.blocks(cause, self.drop)
        TaskDelivery.objects.create(
            task=self.drop,
            team=self.team,
            repo_owner="acme",
            repo_name="app",
            branch="csv",
            pr_url="https://github.com/acme/app/pull/3",
            pr_number=3,
            state="open",
            source="webhook",
        )
        before = self.edges()
        # What blocks the dropped task made it Blocked; Undo has to bring that back.
        own_status = self.status_of(self.drop)
        self.assertEqual(own_status, "Blocked")

        seen = self.preview(self.drop, self.keep).data
        self.assertEqual(
            (seen["mode"], seen["sub_tasks"], seen["waiting"], seen["blockers"]),
            ("mark", 1, 1, 1),
        )
        self.assertEqual((seen["pull_requests"], seen["keep"]["owner"]), (1, ""))
        self.assertEqual(seen["drop"]["owner"], self.user2.username)
        self.assertEqual(self.edges(), before)

        res = self.mark(self.drop, self.keep)

        self.assertEqual((res.status_code, res.data["mode"]), (200, "mark"))
        self.assertEqual(self.status_of(self.drop), "Rejected")
        self.assertEqual(self.now_is(step).parent_task_id, self.keep.task_id)
        self.assertEqual(self.now_is(done).parent_task_id, self.drop.task_id)
        self.assertEqual(
            self.edges() - before,
            {(self.keep.task_id, waiter.task_id), (cause.task_id, self.keep.task_id)},
        )
        self.assertEqual(self.status_of(waiter), "Blocked")
        self.assertTrue(TaskDelivery.objects.filter(task=self.keep, source="manual").exists())
        for task, other in ((self.keep, self.drop), (self.drop, self.keep)):
            (comment,) = self.comments(task)
            self.assertEqual(comment.sender_id, self.user.id)
            self.assertIn(f"'taskId': '{other.task_id}'", str(comment.comment_body))

        self.assertEqual(self.undo(res).status_code, 200)

        self.assertEqual(self.status_of(self.drop), own_status)
        self.assertEqual(self.status_of(waiter), "Blocked")
        self.assertEqual(self.now_is(step).parent_task_id, self.drop.task_id)
        self.assertEqual(self.edges(), before)
        self.assertFalse(TaskDelivery.objects.filter(task=self.keep).exists())
        self.assertEqual(self.comments(self.keep) + self.comments(self.drop), [])

    def test_no_loop_is_made(self):
        middle = self.make_task("Middle")
        # The kept task waits, through `middle`, for a task that waits for the dropped one.
        waiter = self.make_task("Waiter")
        self.blocks(self.drop, waiter)
        self.blocks(waiter, middle)
        self.blocks(middle, self.keep)
        before = self.edges()

        self.assertEqual(self.mark(self.drop, self.keep).status_code, 200)

        self.assertEqual(self.edges(), before)

    def test_one_under_the_other_a_milestone_or_a_changed_task_is_left_alone(self):
        step = self.make_task("Step", parent_task_id=self.keep.task_id)
        _stone, backing = self.milestone("Export")
        for drop, keep in ((step, self.keep), (self.keep, step), (backing, self.keep)):
            with self.subTest(drop=drop.title):
                self.assertEqual(self.mark(drop, keep).status_code, 409)
        body = {"seen": self.seen(self.drop), "other_seen": self.seen(self.keep)}
        TaskMaster.objects.filter(pk=self.keep.pk).update(status="WIP")
        res = self.post(self.same_url(self.drop, self.keep), body)
        self.assertEqual((res.status_code, res.data["code"]), (409, "changed"))
        self.assertEqual((self.status_of(self.drop), self.comments(self.drop)), ("Open", []))

    def test_across_projects_link_and_reject_only(self):
        far = self.make_task("Export CSV", project=self.other_project(self.user))
        self.blocks(far, self.make_task("Waiter", project=far.project))
        before = self.edges()

        res = self.mark(far, self.keep)

        self.assertEqual((res.status_code, res.data["mode"]), (200, "mark"))
        self.assertEqual((self.status_of(far), self.edges()), ("Rejected", before))
        self.assertEqual(len(self.comments(far)) + len(self.comments(self.keep)), 2)

    def test_link_only_where_moving_would_break_something(self):
        elsewhere = self.other_project(self.user)
        far = self.make_task("Export CSV", project=elsewhere)
        self.make_task("Its step", project=elsewhere, parent_task_id=far.task_id)
        closed = self.make_task("Old export", status="Closed")
        self.make_task("Open step", parent_task_id=self.drop.task_id)
        hidden_waiter = self.make_task(
            "Not mine",
            project=self.other_project(code="HID"),
            reporter=self.user2,
            assignee=self.user2,
        )
        stuck = self.make_task("Export twice")
        self.blocks(stuck, hidden_waiter)
        for drop, keep, why in (
            (far, self.keep, "other_project"),
            (self.drop, closed, "kept_finished"),
            (stuck, self.keep, "hidden_waiting"),
        ):
            with self.subTest(why=why):
                self.assertEqual(self.preview(drop, keep).data["why"], why)
                before = self.edges()
                res = self.mark(drop, keep)
                self.assertEqual((res.status_code, res.data["mode"]), (200, "link_only"))
                self.assertEqual((self.status_of(drop), self.edges()), ("Open", before))
                self.assertEqual(len(self.comments(drop)), 1)
                self.assertEqual(self.undo(res).status_code, 200)
                self.assertEqual(self.comments(drop), [])


class TestNoLineIsLeftWithoutTwoAnswers(FixBase):
    def test_every_line_of_a_report_can_be_answered(self):
        today = self.local_today()
        done = self.make_task("Released the spring version", status="Rejected")
        self.make_task("Announce it", parent_task_id=done.task_id)
        stone, _ = self.milestone("Beta", due_date=today + timedelta(3))
        self.make_task("Too late", milestone=stone, due_date=today + timedelta(9))
        self.milestone("Move the shop to the new servers")
        self.milestone("Move the shop to new servers")
        self.touch(self.make_task("Forgotten idea"), days=90)
        self.touch(self.make_task("Half done", status="WIP"), days=90)
        self.make_task("Stuck", status="Blocked")
        self.make_task("Water the plants")

        for item in self.rows(self.run_tidy(project_id=self.pid)):
            with self.subTest(title=item["title"]):
                cleaned = schedule_delivery.clean_fix(item["fix"])
                self.assertEqual(cleaned, item["fix"])


class TestUnderAFinishedParent(FixBase):
    def setUp(self):
        super().setUp()
        self.parent = self.make_task("Released the spring version", status="Rejected")
        self.child = self.make_task("Announce it", parent_task_id=self.parent.task_id)

    def test_close_never_copies_the_parents_status(self):
        fix = self.rows_of(self.run_tidy(project_id=self.pid))[self.child.task_id]["fix"]
        self.assertEqual((fix["code"], fix["to"]), ("under_finished", "Closed"))
        res = self.fix(self.child, "under_finished", to="Rejected")
        self.assertEqual((res.status_code, self.status_of(self.child)), (409, "Open"))

    def test_open_steps_of_the_task_are_counted_so_the_app_asks_first(self):
        self.make_task("Write the post", parent_task_id=self.child.task_id)
        lines = self.rows_of(self.run_tidy(project_id=self.pid))
        self.assertEqual(lines[self.child.task_id]["fix"]["below"], 1)

    def test_move_it_under_a_milestone_a_task_or_nothing_and_undo(self):
        stone, backing = self.milestone("Summer version")
        other = self.make_task("Autumn work")
        for place, milestone_id in (
            (backing.task_id, stone.milestone_id),
            (other.task_id, None),
            (0, None),
        ):
            with self.subTest(place=place):
                res = self.fix(self.child, "under_finished", parent_id=place)
                self.assertEqual(res.status_code, 200)
                self.now_is(self.child)
                self.assertEqual(
                    (self.child.parent_task_id, self.child.milestone_id, self.child.status),
                    (place or None, milestone_id, "Open"),
                )
                self.assertEqual(self.undo(res).status_code, 200)
                self.assertEqual(self.now_is(self.child).parent_task_id, self.parent.task_id)

    def test_a_place_that_would_not_do_is_refused(self):
        closed = self.make_task("Also done", status="Closed")
        elsewhere = self.make_task("Elsewhere", project=self.other_project(self.user))
        for place in (closed, elsewhere, self.child, self.parent):
            with self.subTest(place=place.title):
                res = self.fix(self.child, "under_finished", parent_id=place.task_id)
                self.assertEqual(res.status_code, 409)
        self.assertEqual(self.now_is(self.child).parent_task_id, self.parent.task_id)
        self.assertEqual(self.fix(self.child, "under_finished", parent_id=-1).status_code, 400)

    def test_the_places_offered_are_the_ones_the_press_takes(self):
        stone, backing = self.milestone("Summer version")
        _old, old_backing = self.milestone("Winter version", status="Closed")
        other = self.make_task("Autumn work")
        step = self.make_task("Write the post", parent_task_id=self.child.task_id)
        left_behind = self.make_task("Under the old one", parent_task_id=old_backing.task_id)
        blocker = self.make_task("Order the banner")
        self.blocks(blocker, self.child)
        self.make_task("Hidden", project=self.other_project(code="HID"))

        res = self.client.get(f"/api/v2/task/{self.child.task_id}/tidy-places/")

        self.assertEqual(res.status_code, 200)
        offered = [(p["task_id"], p["milestone"]) for p in res.data["places"]]
        # Milestones first, then the tasks last worked on (the base's own task is older).
        self.assertEqual(offered[:2], [(backing.task_id, True), (other.task_id, False)])
        self.assertEqual(len(offered), 3)
        self.assertFalse(res.data["more"])
        for never in (step, left_behind, blocker):
            self.assertNotIn(never.task_id, [i for i, _ in offered])
        found = self.client.get(
            f"/api/v2/task/{self.child.task_id}/tidy-places/", {"q": other.display_id}
        )
        self.assertEqual([p["task_id"] for p in found.data["places"]], [other.task_id])

    def test_places_are_not_listed_to_someone_who_cannot_edit_the_task(self):
        hidden = self.make_task(
            "Hidden",
            project=self.other_project(),
            reporter=self.user2,
            assignee=self.user2,
        )
        res = self.client.get(f"/api/v2/task/{hidden.task_id}/tidy-places/")
        self.assertEqual(res.status_code, 404)


class TestWontDo(FixBase):
    def test_a_quiet_task_is_rejected_and_undo_brings_it_back(self):
        task = self.make_task("Forgotten idea", status="Pending")
        res = self.fix(task, "still_needed", to="Rejected")
        self.assertEqual((res.status_code, self.status_of(task)), (200, "Rejected"))
        self.assertEqual(self.undo(res).status_code, 200)
        self.assertEqual(self.status_of(task), "Pending")

    def test_only_an_open_or_pending_task(self):
        task = self.make_task("Working on it", status="WIP")
        res = self.fix(task, "still_needed", to="Rejected")
        self.assertEqual((res.status_code, self.status_of(task)), (409, "WIP"))

    def test_keep_is_the_reports_own_answer_and_the_line_stays_away(self):
        task = self.make_task("Forgotten idea")
        self.touch(task, days=90)
        self.assertIn(task.task_id, self.rows_of(self.run_tidy(project_id=self.pid)))
        url = f"/api/v2/user/memory/marks/{task.task_id}/?team_id={self.team.team_id}"
        res = self.client.put(url, {"mark": "not_important", "source": "report"}, format="json")
        self.assertLess(res.status_code, 300)
        self.assertNotIn(task.task_id, self.rows_of(self.run_tidy(project_id=self.pid)))


class TestKeepIsNotNotImportant(FixBase):
    """A tidy line's "Keep" holds the line back; it never drops the task from the top items."""

    def put(self, task, source):
        url = f"/api/v2/user/memory/marks/{task.task_id}/?team_id={self.team.team_id}"
        body = {"mark": "not_important"} | ({"source": source} if source else {})
        res = self.client.put(url, body, format="json")
        self.assertEqual(res.status_code, 200, res.data)

    def left_out(self) -> set[int]:
        return importance.excluded(importance.load(self.ctx))

    def test_keep_leaves_the_task_among_the_top_items(self):
        task = self.make_task("Ship the price page")
        self.put(task, "tidy")
        self.assertEqual(self.left_out(), set())
        self.assertIn(task.task_id, importance.load(self.ctx).marks)

    def test_keep_does_not_soften_what_the_member_said(self):
        task = self.make_task("Ship the price page")
        for said in ("settings", "report", None):
            with self.subTest(said=said):
                self.put(task, said)
                self.put(task, "tidy")
                self.assertEqual(self.left_out(), {task.task_id})


class TestMoveADate(FixBase):
    def setUp(self):
        super().setUp()
        self.today = self.local_today()

    def day(self, n):
        return self.today + timedelta(days=n)

    def line(self, task):
        return self.rows_of(self.run_tidy(project_id=self.pid))[task.task_id]["fix"]

    def press(self, task, move, *, day=None, **body):
        body = {
            "code": self.code,
            "seen": self.seen(task),
            "task_id": move["task_id"],
            "field": move["field"],
            "date": day or move["to"],
            "picked": day is not None,
            **body,
        }
        return self.post(f"/api/v2/task/{task.task_id}/tidy-date/", body)

    def dates(self, task):
        task = self.now_is(task)
        return (task.start_date, task.due_date)

    def test_due_before_it_starts_either_date_moves(self):
        self.code = "due_before_start"
        task = self.make_task("Backwards", start_date=self.day(9), due_date=self.day(5))
        start, due = self.line(task)["moves"]
        for move, after in ((start, (self.day(5), self.day(5))), (due, (self.day(9), self.day(9)))):
            with self.subTest(who=move["who"]):
                res = self.press(task, move)
                self.assertEqual((res.status_code, res.data["still"]), (200, False))
                self.assertEqual(self.dates(task), after)
                self.assertEqual(self.undo(res).status_code, 200)
                self.assertEqual(self.dates(task), (self.day(9), self.day(5)))

    def test_after_the_milestone_the_task_or_the_milestone_moves(self):
        self.code = "due_after_milestone"
        stone, backing = self.milestone("Beta", due_date=self.day(10))
        MilestoneMaster.objects.filter(pk=stone.pk).update(due_date=self.day(10))
        task = self.make_task("Too late", milestone=stone, due_date=self.day(18))
        mine, theirs = self.line(task)["moves"]
        self.assertEqual((theirs["who"], theirs["task_id"]), ("milestone", backing.task_id))

        res = self.press(task, theirs)

        self.assertEqual((res.status_code, res.data["still"]), (200, False))
        stone.refresh_from_db()
        self.assertEqual((stone.due_date, self.now_is(backing).due_date), (self.day(18),) * 2)
        self.assertEqual(self.undo(res).status_code, 200)
        stone.refresh_from_db()
        self.assertEqual((stone.due_date, self.now_is(backing).due_date), (self.day(10),) * 2)

        res = self.press(task, mine)
        self.assertEqual((res.status_code, self.now_is(task).due_date), (200, self.day(10)))

    def test_before_its_blocker_this_task_or_the_blocker_moves(self):
        self.code = "due_before_blocker"
        key = self.make_task("Get the key", due_date=self.day(20), assignee=self.user2)
        task = self.make_task("Call the API", status="Blocked", due_date=self.day(15))
        self.blocks(key, task)
        mine, theirs = self.line(task)["moves"]
        self.assertEqual((theirs["who"], theirs["owner"]), ("other", self.user2.username))
        self.assertEqual((theirs["title"], mine["title"]), ("Get the key", "Call the API"))
        self.assertNotIn("owner", mine)

        res = self.press(task, theirs)
        self.assertEqual((res.status_code, self.now_is(key).due_date), (200, self.day(15)))
        self.assertEqual(self.undo(res).status_code, 200)
        self.assertEqual(self.now_is(key).due_date, self.day(20))

    def test_a_due_date_in_the_past_is_not_offered_the_person_picks(self):
        self.code = "due_before_start"
        task = self.make_task("Backwards", start_date=self.day(-3), due_date=self.day(-9))
        start, due = self.line(task)["moves"]
        # A start may be a day that is past; a due date may not.
        self.assertEqual((start["to"], due["to"]), (self.day(-9).isoformat(), ""))

        res = self.press(task, due, day=self.day(-5).isoformat())

        self.assertEqual((res.status_code, res.data["still"]), (200, True))
        self.assertEqual(self.dates(task), (self.day(-3), self.day(-5)))

    def test_a_day_the_button_no_longer_names_is_refused(self):
        self.code = "due_after_milestone"
        stone, _backing = self.milestone("Beta", due_date=self.day(10))
        task = self.make_task("Too late", milestone=stone, due_date=self.day(18))
        mine, _theirs = self.line(task)["moves"]
        seen = self.seen(task)
        TaskMaster.objects.filter(milestone=stone, is_milestone=True).update(due_date=self.day(12))

        res = self.press(task, mine, seen=seen)

        self.assertEqual((res.status_code, res.data["code"]), (409, "changed"))
        self.assertEqual(self.now_is(task).due_date, self.day(18))

    def test_a_picked_day_does_not_write_over_a_date_changed_since(self):
        self.code = "due_after_milestone"
        stone, backing = self.milestone("Beta", due_date=self.day(10))
        task = self.make_task("Too late", milestone=stone, due_date=self.day(18))
        _mine, theirs = self.line(task)["moves"]
        seen = self.seen(task)
        TaskMaster.objects.filter(pk=backing.pk).update(due_date=self.day(12))

        shown = self.day(10).isoformat()
        res = self.press(task, theirs, seen=seen, day=self.day(20).isoformat(), was=shown)

        self.assertEqual((res.status_code, res.data["code"]), (409, "changed"))
        self.assertEqual(self.now_is(backing).due_date, self.day(12))

    def test_a_blocker_the_person_may_not_open_tells_nothing_of_its_date(self):
        self.code = "due_before_blocker"
        secret = self.make_task(
            "Hidden", project=self.other_project(), assignee=self.user2, due_date=self.day(20)
        )
        task = self.make_task("Waits", due_date=self.day(5))
        self.blocks(secret, task)

        move = {"task_id": task.task_id, "field": "due_date", "to": self.day(20).isoformat()}
        for picked in (None, self.day(30).isoformat()):
            with self.subTest(picked=picked):
                res = self.press(task, move, day=picked)
                self.assertEqual((res.status_code, res.data["code"]), (409, "changed"))
        self.assertEqual(self.now_is(task).due_date, self.day(5))

    def test_the_places_search_takes_any_text(self):
        task = self.make_task("Loose")
        for typed in ("\u00b2", "WR-\u00b2", "#\u2460"):
            with self.subTest(typed=typed):
                url = f"/api/v2/task/{task.task_id}/tidy-places/"
                self.assertEqual(self.client.get(url, {"q": typed}).status_code, 200)

    def test_only_the_two_ends_of_the_line_can_be_written(self):
        self.code = "due_before_start"
        task = self.make_task("Backwards", start_date=self.day(9), due_date=self.day(5))
        other = self.make_task("Bystander", due_date=self.day(1))
        start, _due = self.line(task)["moves"]
        res = self.press(task, start, task_id=other.task_id, day=self.day(3).isoformat())
        self.assertEqual((res.status_code, self.now_is(other).due_date), (409, self.day(1)))
        for bad in (
            {"field": "title"},
            {"date": "0202-01-01"},
            {"date": "tomorrow"},
            {"code": "nothing_blocks"},
            {"task_id": "1"},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.press(task, start, **bad).status_code, 400)

    def test_a_milestones_date_is_for_members_of_its_project(self):
        self.code = "due_after_milestone"
        project = self.other_project(code="OPS")
        stone, backing = self.milestone("Beta", project=project, due_date=self.day(10))
        task = self.make_task(
            "Too late", project=project, milestone=stone, due_date=self.day(18), assignee=self.user
        )
        move = {"task_id": backing.task_id, "field": "due_date", "to": self.day(18).isoformat()}
        res = self.press(task, move)
        self.assertIn(res.status_code, (403, 404))
        self.assertEqual(self.now_is(backing).due_date, self.day(10))
